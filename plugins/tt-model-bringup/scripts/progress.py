"""Local stage progress for multigoal and hand-run stages. No service or telemetry required."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html
import json
import math
import re
from pathlib import Path
import secrets
import sys
from tempfile import NamedTemporaryFile
import uuid


TEMPLATE = Path(__file__).with_name("progress.html")
DATA = "progress-data.js"
CALLBACK = "showProgress("


def _replace(path: Path, text: str) -> None:
    # Readers see either complete revision, including on a shared filesystem.
    out = NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
    tmp = Path(out.name)
    try:
        with out:
            out.write(text)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _read(directory: Path) -> dict:
    script = (directory / DATA).read_text(encoding="utf-8")
    data = json.loads(script.removeprefix(CALLBACK).removesuffix(");\n"))
    if not isinstance(data, dict) or not isinstance(data.get("stages"), dict) or not data.get("run"):
        raise ValueError("invalid report. Create a stage plan with --dry-run")
    return data


def telemetry_revision(directory: Path) -> dict:
    """Capture each file separately so a partial previous run cannot look fresh."""
    stamps = {}
    for name in ("run.json", "progress.html"):
        path = directory / "telemetry" / name
        try:
            st = path.stat()
            if st.st_size and path.is_file():
                stamps[name] = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            pass
    return stamps


def telemetry_report(directory: Path, previous: dict, dry_run: bool, *, stage=None, attempt=False) -> Path:
    """Verify local collection at the boundary before dispatching work."""
    current = telemetry_revision(directory)
    for name in ("run.json", "progress.html"):
        if name not in current:
            raise ValueError(f"telemetry/{name} is missing, empty or unreadable")
        if (name == "run.json" or stage is None) and current[name] == previous.get(name):
            raise ValueError(f"telemetry/{name} was not updated")
    root = directory.resolve() / "telemetry"
    try:
        state = json.loads((root / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("telemetry/run.json is unreadable or invalid JSON") from exc
    if not isinstance(state, dict) or not state.get("run_id"):
        raise ValueError("telemetry/run.json has no run ID")
    expected = "dry-run" if dry_run else "running"
    if state.get("status") != expected:
        raise ValueError(f"telemetry/run.json status must be {expected}, got {state.get('status')!r}")
    # A heartbeat alone must not satisfy the stage check for integrations with stage records.
    if stage is not None and "stages" in state:
        rows = state["stages"]
        if not isinstance(rows, list):
            raise ValueError("telemetry/run.json has invalid stages")
        row = next((r for r in rows if isinstance(r, dict) and r.get("index") == stage), {})
        if row.get("status") not in ("active", "running"):
            raise ValueError(f"telemetry did not activate stage {stage}")
        if attempt:
            attempts = row.get("attempts")
            if not (isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict)
                    and attempts[-1].get("status") in ("active", "running")):
                raise ValueError(f"telemetry did not record the attempt for stage {stage}")
    return root / "progress.html"


def attention_text(notice):
    lines = [f"Stage {notice['stage']} · {notice['name']} · {notice['status']}"]
    if notice.get("reason"):
        lines.append(notice["reason"])
    for question in notice["questions"]:
        lines.append(question["title"])
        lines.extend(f"• {option}" for option in question["options"])
    return "\n".join(lines)


def publish_attention(directory, notice):
    """Notify the attached coordinator even when progress rendering is disabled."""
    payload = json.dumps(notice, ensure_ascii=False)
    print("BRINGUP_ATTENTION " + payload, file=sys.stderr, flush=True)
    _replace(directory / "attention.json", payload + "\n")


def annotate_snapshot(path, notice):
    """Add local operator context only after the telemetry renderer has closed."""
    if path.is_symlink():
        raise ValueError("unexpected symlink for telemetry report")
    page = path.read_text(encoding="utf-8")
    opening = re.search(r"<body\b[^>]*>", page, re.I)
    if opening:
        message = html.escape(attention_text(notice))
        banner = ('<aside role="alert" style="white-space:pre-wrap;overflow-wrap:anywhere;'
                  'padding:1em;background:#302617;color:#ffdc98;border-left:4px solid #e0ad54">'
                  + message + '</aside>')
        _replace(path, page[:opening.end()] + banner + page[opening.end():])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Progress:
    def __init__(self, directory: Path, state: dict):
        self.directory = directory.resolve()
        self.path = self.directory / "progress.html"
        self.state = state
        self.active = None

    @classmethod
    def plan(cls, directory, model, prompts, start, resume=None, dry_run=False):
        previous = {}
        if resume:
            try:
                previous = _read(directory)
            except (OSError, ValueError):
                pass
        stages = {}
        for number, prompt in enumerate(prompts, start):
            key = str(number)
            row = {"name": prompt.stem, "status": "pending", "check": "", "metrics": {}}
            if resume and number < resume:
                prior = previous.get("stages", {}).get(key)
                if (isinstance(prior, dict) and prior.get("name") == prompt.stem
                        and prior.get("status") in ("complete", "skipped") and isinstance(prior.get("metrics"), dict)):
                    row = prior
                else:
                    # An older runner may have no local report. Don't assume the gate passed.
                    row["status"] = "prior"
            stages[key] = row
        return cls(directory, {
            "run": str(uuid.uuid4()), "model": model, "stages": stages,
            "status": "dry-run" if dry_run else "running",
        })

    def publish(self, snapshot=False):
        self.state["updated"] = _now()
        payload = json.dumps(self.state, allow_nan=False).replace("<", "\\u003c")
        # Local file:// pages cannot fetch JSON. Use a sibling script while running
        # and embed the same snapshot so the final HTML travels on its own.
        _replace(self.directory / DATA, CALLBACK + payload + ");\n")
        if snapshot or self.state["status"] != "running" or not self.path.exists():
            template = TEMPLATE.read_text(encoding="utf-8")
            page = template.replace("__REPORT_NONCE__", secrets.token_urlsafe(24))
            _replace(self.path, page.replace("__PROGRESS_DATA__", payload))

    def announce(self, index):
        print(f"Stage {index} progress: {self.path}", file=sys.stderr, flush=True)

    def begin(self, index, status="running"):
        row = self.state["stages"][str(index)]
        self.state.pop("attention", None)
        row.update(status=status, started=_now(), check="", metrics={})
        row.pop("ended", None)
        self.active = index
        snapshot = self.state["status"] != "running"
        self.state["status"] = "running"
        self.publish(snapshot=snapshot)
        self.announce(index)

    def _collect_metrics(self, index):
        # The stage worker can publish measurements in a separate process.
        try:
            data = _read(self.directory)
            if data["run"] == self.state["run"]:
                row = self.state["stages"][str(index)]
                row["metrics"].update(data["stages"][str(index)]["metrics"])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def attention(self, notice):
        self.state["attention"] = attention_text(notice)
        if notice["status"] == "waiting_for_user":
            self.state["status"] = "waiting_for_user"
        self.checking(notice["stage"], notice["status"])

    def checking(self, index, status):
        self._collect_metrics(index)
        self.state["stages"][str(index)]["status"] = status
        self.publish()

    def end(self, index, status, check, metrics=None):
        row = self.state["stages"][str(index)]
        row.update(status=status, check=check, ended=_now())
        self._collect_metrics(index)
        row["metrics"].update(metrics or {})
        self.publish()

    def result(self, index, code, goal, check):
        # Goal completion precedes enforcement of checks and the source audit.
        if code == 8:
            goal, check = "failed", "source audit or recovery failed"
        elif code and goal == "complete":
            goal = "failed"
        self.end(index, goal, check)

    def finish(self, status):
        for index, row in self.state["stages"].items():
            if row["status"] in {"running", "resuming", "checking", "remediating"}:
                self._collect_metrics(index)
                row.update(status="interrupted", ended=_now())
        self.state["status"] = status
        self.publish()


def metric(value):
    label, _, raw = value.partition("=")
    number = float(raw)
    if not label.strip() or not math.isfinite(number):
        raise argparse.ArgumentTypeError("expected LABEL=finite-number")
    return label.strip(), number


def main():
    parser = argparse.ArgumentParser(description="Report measured values or update a hand-run stage.")
    parser.add_argument("--log-dir", required=True, type=Path)
    parser.add_argument("--stage", required=True, type=int)
    parser.add_argument("--status",
                        choices=("running", "complete", "skipped", "blocked", "failed", "interrupted"))
    parser.add_argument("--allow-without-telemetry", action="store_true",
                        help="Confirm explicit user approval to start a hand-run stage without accounting.")
    parser.add_argument("--check", default="", help="Actual check outcome, if available")
    parser.add_argument("--metric", type=metric, action="append", default=[], metavar="LABEL=VALUE")
    args = parser.parse_args()
    try:
        report = Progress(args.log_dir, _read(args.log_dir))
        rows = report.state["stages"]
        if str(args.stage) not in rows:
            parser.error("stage is outside the selected plan")
        if args.status is None:
            row = rows[str(args.stage)]
            if not args.metric or args.check or row["status"] not in {"running", "resuming", "remediating"}:
                parser.error("provide --status or report --metric on an active stage")
            row["metrics"].update(args.metric)
            report.publish()
            return
        if args.status == "running":
            if args.metric or args.check:
                parser.error("start the stage before reporting measurements or checks")
            reason = ("Telemetry OFF. Hand-run stages bypass multigoal collection. "
                      "Automatic token and cost accounting is unavailable.")
            if not args.allow_without_telemetry:
                parser.error("PAUSED. " + reason + " Ask the user before using --allow-without-telemetry.")
            report.state["telemetry"] = reason
            print(reason, file=sys.stderr)
            report.begin(args.stage)
            return
        if rows[str(args.stage)]["status"] not in {"running", "resuming", "remediating", "checking"} and args.status != "skipped":
            parser.error("start the stage with --status running first")
        report.end(args.stage, args.status, args.check, dict(args.metric))
        if args.status in {"blocked", "failed", "interrupted"}:
            report.finish("interrupted" if args.status == "interrupted" else "stopped")
        elif all(row["status"] in {"complete", "skipped"} for row in rows.values()):
            report.finish("complete")
        print(report.path)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
