#!/usr/bin/env python3
"""Per-model bring-up log: append-only events, usage ingest, rendered report, consistency check.

Files (under MODEL_DIR/doc/bringup_log/):
  events.jsonl     one JSON object per line, append-only (the source of truth)
  BRINGUP_LOG.md   rendered, human readable (generated; do not edit)
  summary.json     rendered, machine readable (generated; one row per stage plus totals)

Standard library only. Never write secrets, credentials, e-mail addresses or private
paths into events; keep entries to text and numbers.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

LOG_SUBDIR = Path('doc') / 'bringup_log'
EVENTS = 'events.jsonl'
TYPES = ('session_start', 'stage_start', 'stage_end', 'gate', 'decision', 'problem',
         'resolution', 'device_run', 'usage', 'note')
GATE_STATUS = ('pass', 'fail', 'advisory')
TOKEN_KEYS = ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def parse_ts(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace('Z', '+00:00'))


def log_dir(model_dir: str | Path) -> Path:
    return Path(model_dir) / LOG_SUBDIR


def read_events(model_dir: str | Path) -> list[dict]:
    path = log_dir(model_dir) / EVENTS
    if not path.is_file():
        return []
    events = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if line.strip():
            try:
                events.append(json.loads(line))
            except ValueError as error:
                raise SystemExit(f'{path}:{number}: invalid JSON line: {error}')
    return events


def append_event(model_dir: str | Path, event: dict) -> dict:
    """Append one event under an exclusive lock; assign id and timestamp when missing."""
    if event.get('type') not in TYPES:
        raise SystemExit(f"unknown event type {event.get('type')!r}; use one of {', '.join(TYPES)}")
    directory = log_dir(model_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / EVENTS
    with open(path, 'a+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        count = sum(1 for line in handle if line.strip())
        event = {'id': f'e{count + 1:04d}', 'ts': now(), 'source': 'live', **event}
        event = {key: value for key, value in event.items() if value not in (None, [], {}, '')}
        handle.seek(0, os.SEEK_END)
        handle.write(json.dumps(event, sort_keys=False) + '\n')
        fcntl.flock(handle, fcntl.LOCK_UN)
    return event


def next_problem_id(model_dir: str | Path) -> str:
    return f"P{sum(1 for e in read_events(model_dir) if e['type'] == 'problem') + 1}"


def kv_pairs(items: list[str] | None, numeric: bool = False) -> dict:
    out = {}
    for item in items or []:
        if '=' not in item:
            raise SystemExit(f'expected key=value, got {item!r}')
        key, value = item.split('=', 1)
        if numeric:
            try:
                out[key] = float(value) if ('.' in value or 'e' in value.lower()) else int(value)
            except ValueError:
                raise SystemExit(f'--num {item!r}: value must be a number')
        else:
            out[key] = value
    return out


# --------------------------------------------------------------------------- usage ingest

def iter_usage(transcript: Path):
    """Yield (timestamp, usage dict, message id) for assistant messages, deduplicated by
    message id (streamed messages are logged several times; the last copy wins)."""
    seen: dict[str, tuple[str, dict]] = {}
    anonymous = []
    for line in transcript.read_text(errors='replace').splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('type') != 'assistant':
            continue
        message = row.get('message') or {}
        usage = message.get('usage')
        if not isinstance(usage, dict) or not row.get('timestamp'):
            continue
        if message.get('id'):
            seen[message['id']] = (row['timestamp'], usage)
        else:
            anonymous.append((row['timestamp'], usage, None))
    for mid, (ts, usage) in seen.items():
        yield ts, usage, mid
    yield from anonymous


def sum_usage(transcripts: list[Path], since: str | None, until: str | None) -> dict:
    lo = parse_ts(since) if since else None
    hi = parse_ts(until) if until else None
    totals = collections.Counter()
    for transcript in transcripts:
        for ts, usage, _ in iter_usage(transcript):
            moment = parse_ts(ts)
            if (lo and moment < lo) or (hi and moment >= hi):
                continue
            totals['messages'] += 1
            for key in TOKEN_KEYS:
                totals[key] += int(usage.get(key) or 0)
    return dict(totals)


def stage_windows(events: list[dict]) -> list[tuple[str, str, str | None]]:
    """(stage, start, end) from stage_start/stage_end events; an open stage runs to now."""
    starts: dict[str, str] = {}
    windows = []
    for event in events:
        if event['type'] == 'stage_start' and event.get('stage'):
            starts[event['stage']] = event['ts']
        elif event['type'] == 'stage_end' and event.get('stage') in starts:
            windows.append((event['stage'], starts.pop(event['stage']), event['ts']))
    windows += [(stage, ts, None) for stage, ts in starts.items()]
    return windows


# --------------------------------------------------------------------------- summary / render

def seconds_between(a: str, b: str) -> float:
    return (parse_ts(b) - parse_ts(a)).total_seconds()


def summarize(events: list[dict]) -> dict:
    stages: dict[str, dict] = collections.OrderedDict()

    def row(name):
        return stages.setdefault(name or '(no stage)', {
            'status': None, 'start': None, 'end': None, 'wall_seconds': None, 'device_seconds': 0.0,
            'device_runs': 0, 'gates': {'pass': 0, 'fail': 0, 'advisory': 0}, 'decisions': 0,
            'problems': 0, 'unresolved_problems': 0, 'tokens': collections.Counter(), 'commits': []})

    open_problems = {}
    for event in events:
        stage = row(event.get('stage'))
        kind = event['type']
        if kind == 'stage_start':
            # A stage can be started again when a run resumes it: keep the first start, drop the old end,
            # and count only the time between each start and the end that follows it.
            stage['start'] = stage['start'] or event['ts']
            stage['_open'] = event['ts']
            stage['end'] = None
            stage['status'] = None
        elif kind == 'stage_end':
            stage['end'] = event['ts']
            if stage.get('_open'):
                stage['_wall'] = stage.get('_wall', 0.0) + seconds_between(stage.pop('_open'), event['ts'])
            stage['status'] = (event.get('num') or {}).get('status_code') and None or event.get('status')
        elif kind == 'gate':
            stage['gates'][event.get('status', 'advisory')] += 1
        elif kind == 'decision':
            stage['decisions'] += 1
        elif kind == 'problem':
            stage['problems'] += 1
            open_problems[event.get('problem_id') or event['id']] = event.get('stage') or '(no stage)'
        elif kind == 'resolution':
            open_problems.pop(event.get('problem_id'), None)
        elif kind == 'device_run':
            stage['device_runs'] += 1
            stage['device_seconds'] += float((event.get('num') or {}).get('hold_seconds', 0))
        elif kind == 'usage':
            for key in TOKEN_KEYS + ('messages',):
                stage['tokens'][key] += int((event.get('num') or {}).get(key, 0))
        commit = (event.get('refs') or {}).get('commit')
        if commit and commit not in stage['commits']:
            stage['commits'].append(commit)
    for name in open_problems.values():
        stages[name]['unresolved_problems'] += 1
    totals = collections.Counter()
    for stage in stages.values():
        if stage['start'] and stage['end']:
            stage['wall_seconds'] = round(stage.get('_wall', seconds_between(stage['start'], stage['end'])), 1)
        stage.pop('_open', None)
        stage.pop('_wall', None)
        stage['device_seconds'] = round(stage['device_seconds'], 1)
        stage['tokens'] = dict(stage['tokens'])
        for key, value in stage['tokens'].items():
            totals[key] += value
    first = events[0]['ts'] if events else None
    last = events[-1]['ts'] if events else None
    return {
        'events': len(events), 'first_event': first, 'last_event': last,
        'elapsed_seconds': round(seconds_between(first, last), 1) if first else None,
        'device_seconds': round(sum(s['device_seconds'] for s in stages.values()), 1),
        'tokens': dict(totals), 'stages': stages,
        'open_problems': sorted(open_problems),
    }


def human(seconds) -> str:
    if seconds is None:
        return '-'
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    return ' '.join(part for part in (f'{days}d' if days else '', f'{hours}h' if hours else '', f'{minutes}m') if part)


def render(model_dir: str | Path) -> None:
    events = read_events(model_dir)
    summary = summarize(events)
    directory = log_dir(model_dir)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    tokens = summary['tokens']
    lines = [
        '# Bring-up log (generated by scripts/bringup_log.py from events.jsonl; do not edit)', '',
        f"{summary['events']} events, {summary['first_event']} to {summary['last_event']}, elapsed {human(summary['elapsed_seconds'])}, "
        f"device time {human(summary['device_seconds'])}.",
        f"Tokens (assistant output / cache read / cache write / uncached input): "
        f"{tokens.get('output_tokens', 0):,} / {tokens.get('cache_read_input_tokens', 0):,} / "
        f"{tokens.get('cache_creation_input_tokens', 0):,} / {tokens.get('input_tokens', 0):,}.",
        '', '## Stages', '',
        '| stage | status | wall | device | tokens out | gates pass/fail | decisions | problems (open) | commits |',
        '|---|---|---|---|---|---|---|---|---|',
    ]
    for name, stage in summary['stages'].items():
        lines.append(
            f"| {name} | {stage['status'] or ('open' if stage['start'] and not stage['end'] else '-')} | {human(stage['wall_seconds'])} | "
            f"{human(stage['device_seconds'])} | {stage['tokens'].get('output_tokens', 0):,} | "
            f"{stage['gates']['pass']}/{stage['gates']['fail']} | {stage['decisions']} | "
            f"{stage['problems']} ({stage['unresolved_problems']}) | {', '.join(c[:10] for c in stage['commits'][:4])} |")
    lines += ['', '## Decisions, problems and gates', '']
    for event in events:
        if event['type'] not in ('decision', 'problem', 'resolution', 'gate', 'stage_start', 'stage_end', 'note'):
            continue
        tag = event['type'].replace('_', ' ')
        head = f"- `{event['ts'][:16]}` **{tag}**"
        if event.get('stage'):
            head += f" [{event['stage']}]"
        if event.get('problem_id'):
            head += f" {event['problem_id']}"
        if event.get('status'):
            head += f" ({event['status']})"
        if event.get('decided_by'):
            head += f" by {event['decided_by']}"
        lines.append(f"{head}: {event.get('text', '')}")
        if event.get('why'):
            lines.append(f"  - why: {event['why']}")
        if event.get('alternatives'):
            lines.append(f"  - alternatives: {'; '.join(event['alternatives'])}")
        if event.get('refs'):
            lines.append('  - refs: ' + ', '.join(f'{k}={v}' for k, v in event['refs'].items()))
        if event.get('num') and event['type'] == 'gate':
            lines.append('  - ' + ', '.join(f'{k}={v}' for k, v in event['num'].items()))
        if event.get('source') == 'backfill':
            lines.append('  - (backfilled from commits/notes after the fact)')
    (directory / 'BRINGUP_LOG.md').write_text('\n'.join(lines) + '\n')


# --------------------------------------------------------------------------- check

def check(model_dir: str | Path) -> int:
    """Exit 0 clean, 1 advisory findings, 2 critical (no log at all)."""
    events = read_events(model_dir)
    if not events:
        print('CRITICAL: no events in', log_dir(model_dir) / EVENTS)
        return 2
    findings = []
    started, ended = set(), set()
    problems = {}
    last_fail: dict[str, dict] = {}
    for event in events:
        kind, stage = event['type'], event.get('stage')
        if kind == 'stage_start':
            started.add(stage)
        elif kind == 'stage_end':
            ended.add(stage)
            if stage not in started and event.get('source') != 'backfill':
                findings.append(f"stage_end for {stage!r} without a stage_start ({event['id']})")
        elif kind == 'problem':
            problems[event.get('problem_id') or event['id']] = event
        elif kind == 'resolution':
            problems.pop(event.get('problem_id'), None)
            last_fail.pop(stage, None)
        elif kind == 'decision':
            last_fail.pop(stage, None)
        elif kind == 'gate' and event.get('status') == 'fail':
            last_fail[stage] = event
        elif kind == 'gate' and event.get('status') == 'pass':
            last_fail.pop(stage, None)
    for pid, event in problems.items():
        findings.append(f"problem {pid} has no resolution ({event['id']}: {event.get('text', '')[:70]})")
    for stage, event in last_fail.items():
        findings.append(f"failed gate in stage {stage!r} has no later decision, resolution or passing gate ({event['id']}: {event.get('text', '')[:70]})")
    for finding in findings:
        print('ADVISORY:', finding)
    if not findings:
        print('bring-up log consistent:', len(events), 'events')
    return 1 if findings else 0


# --------------------------------------------------------------------------- commands

def cmd_init(args):
    existing = read_events(args.model_dir)
    if existing and not args.force:
        print(f'already initialised ({len(existing)} events)')
        return 0
    event = append_event(args.model_dir, {'type': 'session_start', 'text': args.text or 'bring-up log opened',
                                           'refs': kv_pairs(args.ref), 'decided_by': args.by})
    render(args.model_dir)
    print(event['id'])
    return 0


def cmd_event(args):
    event = {'type': args.type, 'stage': args.stage, 'text': args.text, 'why': args.why,
             'alternatives': args.alternative, 'decided_by': args.by, 'status': args.status,
             'refs': kv_pairs(args.ref), 'num': kv_pairs(args.num, numeric=True), 'problem_id': args.problem}
    if args.type == 'gate' and args.status not in GATE_STATUS:
        raise SystemExit(f'gate needs --status {"/".join(GATE_STATUS)}')
    if args.type == 'problem' and not event['problem_id']:
        event['problem_id'] = next_problem_id(args.model_dir)
    if args.type == 'resolution' and not event['problem_id']:
        raise SystemExit('resolution needs --problem Pn')
    if args.at:
        event['ts'] = args.at
    if args.source:
        event['source'] = args.source
    written = append_event(args.model_dir, event)
    if not args.no_render:
        render(args.model_dir)
    print(written.get('problem_id') or written['id'])
    return 0


def cmd_ingest(args):
    events = read_events(args.model_dir)
    transcripts = [Path(t) for t in args.transcript]
    for directory in args.subagents or []:
        transcripts += sorted(Path(directory).glob('*.jsonl'))
    missing = [str(t) for t in transcripts if not t.is_file()]
    if missing:
        raise SystemExit('missing transcript(s): ' + ', '.join(missing))
    windows = stage_windows(events) if args.by_stage else [(args.stage, args.since, args.until)]
    for stage, since, until in windows:
        totals = sum_usage(transcripts, since, until)
        if not totals:
            continue
        append_event(args.model_dir, {'type': 'usage', 'stage': stage, 'text': args.label or 'token usage',
                                      'num': totals, 'refs': {'window': f'{since or "-"}..{until or "-"}',
                                                              'transcripts': str(len(transcripts))}})
        print(stage, totals)
    render(args.model_dir)
    return 0


def cmd_devrun(args):
    command = args.command[1:] if args.command and args.command[0] == '--' else args.command
    if not command:
        raise SystemExit('devrun needs a command after --')
    user = os.environ.get('USER', 'user')
    lock_dir = Path(args.lock_dir or f'/localdev/{user}')
    lock_dir.mkdir(parents=True, exist_ok=True)
    try:
        devices = sorted({int(d) for d in str(args.device).split(',') if d.strip() != ''})
    except ValueError:
        raise SystemExit('--device takes an id or a comma-separated list of ids')
    if not devices:
        raise SystemExit('--device needs at least one id')
    env = dict(os.environ, TT_VISIBLE_DEVICES=','.join(str(d) for d in devices))
    asked = time.time()
    # Locks are taken in ascending id order so two multi-device jobs cannot deadlock.
    with contextlib.ExitStack() as stack:
        for dev in devices:
            lock = stack.enter_context(open(lock_dir / f'ttdev{dev}.lock', 'w'))
            fcntl.flock(lock, fcntl.LOCK_EX)
        acquired = time.time()
        proc = subprocess.Popen(command, env=env, start_new_session=True)
        timed_out = False
        try:
            code = proc.wait(timeout=args.timeout)
        except subprocess.TimeoutExpired:
            # A run that does not return holds the board; kill its whole process group so the lock is released.
            timed_out = True
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    proc.wait(timeout=20)
                    break
                except subprocess.TimeoutExpired:
                    continue
            code = 124
            print(f'devrun: command exceeded --timeout {args.timeout}s and was killed (exit 124)', file=sys.stderr)
        released = time.time()
    if args.model_dir:
        append_event(args.model_dir, {'type': 'device_run', 'stage': args.stage, 'text': ' '.join(command)[:200],
                                      'num': {'device': devices[0], 'n_devices': len(devices), 'timed_out': int(timed_out), 'wait_seconds': round(acquired - asked, 1),
                                              'hold_seconds': round(released - acquired, 1), 'exit_code': code}})
        render(args.model_dir)
    return code


def cmd_render(args):
    render(args.model_dir)
    return 0


def cmd_check(args):
    return check(args.model_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command_name', required=True)

    def common(p, model_dir=True):
        if model_dir:
            p.add_argument('--model-dir', required=True, help='MODEL_DIR (the autoport directory)')

    p = sub.add_parser('init', help='open the log (idempotent)')
    common(p)
    p.add_argument('--text')
    p.add_argument('--by', default='agent')
    p.add_argument('--ref', action='append', metavar='KEY=VALUE')
    p.add_argument('--force', action='store_true')
    p.set_defaults(func=cmd_init)

    p = sub.add_parser('event', help='append one event')
    common(p)
    p.add_argument('type', choices=TYPES)
    p.add_argument('text')
    p.add_argument('--stage')
    p.add_argument('--why')
    p.add_argument('--alternative', action='append')
    p.add_argument('--by', choices=('agent', 'user', 'runner'), default='agent', help='who decided')
    p.add_argument('--status', help='gate: pass|fail|advisory; stage_end: complete|stopped|failed|skipped')
    p.add_argument('--ref', action='append', metavar='KEY=VALUE', help='commit=SHA, file=PATH, evidence=PATH')
    p.add_argument('--num', action='append', metavar='KEY=NUMBER', help='metric, e.g. pcc_min=0.9912')
    p.add_argument('--problem', help='problem id (resolution; optional for problem)')
    p.add_argument('--at', help='explicit UTC timestamp (backfill)')
    p.add_argument('--source', choices=('live', 'backfill'))
    p.add_argument('--no-render', action='store_true')
    p.set_defaults(func=cmd_event)

    p = sub.add_parser('ingest-usage', help='sum assistant token usage from Claude Code transcripts')
    common(p)
    p.add_argument('--transcript', action='append', default=[], required=True)
    p.add_argument('--subagents', action='append', help='directory of subagent transcripts (*.jsonl)')
    p.add_argument('--by-stage', action='store_true', help='one usage event per stage window')
    p.add_argument('--stage'); p.add_argument('--since'); p.add_argument('--until'); p.add_argument('--label')
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser('devrun', help='run a command on one or more devices under their per-device locks and log it')
    p.add_argument('--device', required=True, help='device id, or comma-separated ids for a multi-chip run (all locks held)')
    p.add_argument('--model-dir')
    p.add_argument('--stage')
    p.add_argument('--timeout', type=float, help='kill the command (and release the locks) after this many seconds; exit 124')
    p.add_argument('--lock-dir', help='default /localdev/$USER')
    p.add_argument('command', nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_devrun)

    p = sub.add_parser('render', help='regenerate BRINGUP_LOG.md and summary.json')
    common(p)
    p.set_defaults(func=cmd_render)

    p = sub.add_parser('check', help='consistency check: exit 0 clean, 1 advisory, 2 no log')
    common(p)
    p.set_defaults(func=cmd_check)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
