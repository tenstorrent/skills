"""Local progress through the runner, without models, devices or private plugins."""
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "plugins/tt-model-bringup/scripts"
loader = importlib.machinery.SourceFileLoader("progress_runner", str(SCRIPTS / "multigoal"))
runner = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
sys.modules[loader.name] = runner
loader.exec_module(runner)
progress = sys.modules[runner.Progress.__module__]


@pytest.fixture
def launch(tmp_path, monkeypatch):
    prompts = [tmp_path / "first.txt", tmp_path / "second.txt"]
    for prompt in prompts:
        prompt.write_text("/goal Exercise this stage.")
    monkeypatch.setenv("TT_AUTODEBUG_ROOT", str(ROOT / "plugins/tt-autodebug"))
    monkeypatch.delenv("TT_BRINGUP_TELEMETRY_ROOT", raising=False)
    monkeypatch.setattr(runner, "AppServerClient", MagicMock())
    monkeypatch.setattr(runner, "execute_goal", MagicMock(return_value=("complete", "thread", None)))
    monkeypatch.setattr(runner, "verify_enabled_installations", lambda *_: None)

    def run(*extra):
        monkeypatch.setattr(sys, "argv", [
            "multigoal", *map(str, prompts), "--repo", str(tmp_path), "--log-dir", str(tmp_path),
            "--codex-bin", sys.executable, "--replace", "HF_MODEL=example/model",
            "--replace", "MODEL_DIR=models/example", "--check-retries", "0", *extra,
        ])
        return runner.main()

    return run


def update(directory, stage, *options):
    return subprocess.run([
        sys.executable, str(SCRIPTS / "progress.py"), "--log-dir", str(directory),
        "--stage", str(stage), *options,
    ], check=True, capture_output=True, text=True)


def test_preview_then_manual_progress(launch, tmp_path):
    assert launch("--dry-run") == 0
    assert progress._read(tmp_path)["status"] == "dry-run"
    page = tmp_path / "progress.html"
    notice = update(tmp_path, 1, "--status", "running").stderr
    assert str(page) in notice and "Telemetry OFF" in notice
    live = page.read_bytes()
    update(tmp_path, 1, "--status", "complete", "--metric", "PCC=0.999")
    assert page.read_bytes() == live
    for status in ("running", "blocked", "running", "complete"):
        update(tmp_path, 2, "--status", status)
    assert progress._read(tmp_path)["status"] == "complete"
    assert '"PCC": 0.999' in page.read_text()


def test_check_failure_and_resume(launch, tmp_path, monkeypatch):
    def goal(client, args, *values, on_thread_started):
        index = args._progress.active
        on_thread_started(str(index))
        update(tmp_path, index, "--metric", "PCC=0.99")
        return "complete", str(index), None

    check = tmp_path / "second.check.sh"
    check.write_text("exit 2")
    runner.execute_goal.side_effect = goal
    assert launch() == 6
    stopped = progress._read(tmp_path)
    assert stopped["status"] == "stopped"
    assert stopped["stages"]["2"]["check"] == "critical-fail"
    assert stopped["stages"]["2"]["metrics"] == {"PCC": 0.99}
    assert launch("--resume-stage", "2", "--dry-run") == 0
    assert progress._read(tmp_path) == stopped
    check.write_text("exit 0")
    monkeypatch.setattr(runner, "execute_resumed_goal", MagicMock(return_value=("complete", None)))
    assert launch("--resume-stage", "2") == 0
    rows = progress._read(tmp_path)["stages"]
    assert rows["1"] == stopped["stages"]["1"]
    assert rows["2"]["check"] == "pass" and not rows["2"]["metrics"]


def test_interruption(launch, tmp_path):
    runner.execute_goal.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        launch()
    data = progress._read(tmp_path)
    assert data["status"] == data["stages"]["1"]["status"] == "interrupted"
    assert data["stages"]["2"]["status"] == "pending"


@pytest.mark.parametrize("failure", ["no plugin", "missing plugin", "read only"])
def test_reporting_is_optional(launch, tmp_path, monkeypatch, failure):
    if failure == "read only":
        monkeypatch.setattr(progress, "_replace", MagicMock(side_effect=OSError("read only")))
    options = ["--telemetry-plugin", str(tmp_path / "absent")] if failure == "missing plugin" else []
    assert launch("--dry-run", *options) == 0
    runner.AppServerClient.assert_not_called()
    assert launch(*options) == 0
    assert runner.execute_goal.call_count == 2
    if failure != "read only":
        assert "Telemetry OFF" in progress._read(tmp_path)["telemetry"]


@pytest.mark.parametrize("workflow", ["text", "cv", "hybrid"])
def test_selected_plan_and_safe_snapshot(tmp_path, workflow):
    prompts = sorted((SCRIPTS.parent / "prompts" / f"model_bringup_{workflow}").glob("*.txt"))
    report = progress.Progress.plan(tmp_path, "</script><img>", prompts, 3)
    report.publish()
    assert [row["name"] for row in report.state["stages"].values()] == [p.stem for p in prompts]
    assert "3" in report.state["stages"]
    html = report.path.read_text()
    assert "data-server-no-reload" in html and "</script><img>" not in html


def test_open_report_updates_in_place_and_stops(tmp_path):
    browser_api = pytest.importorskip("playwright.sync_api")
    prompts = [Path(f"stage-{n}.txt") for n in range(12)]
    report = progress.Progress.plan(tmp_path, "Sample", prompts, 1)
    report.begin(1)
    with browser_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except browser_api.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("No Chromium installation")
            raise
        page = browser.new_page(viewport={"width": 830, "height": 440})
        requests = []
        page.on("request", lambda req: requests.append(req.url))
        page.clock.install()
        # Simulate the preview client injected after the first <head...> or <body> tag.
        script = "<script>window.previewClientStarted = true</script>"
        report.path.write_text(re.sub(r"(<(?:head|body)[^>]*>)", r"\1" + script, report.path.read_text(), count=1))
        page.goto(report.path.as_uri())
        assert not page.evaluate("window.previewClientStarted")
        page.select_option("select", "open")
        page.click("#stage-1 summary")
        page.evaluate("window.scrollTo(0, 110)")
        report.checking(1, "checking")
        page.clock.fast_forward(10001)
        page.wait_for_selector('#stage-1[data-status="checking"]', timeout=3000)
        assert page.evaluate("window.scrollY") == 110
        assert page.locator("#stage-1").get_attribute("open") is not None
        assert page.locator("select").input_value() == "open"
        report.end(1, "blocked", "not-run")
        report.finish("stopped")
        page.clock.fast_forward(10001)
        page.wait_for_selector("#state:text('stopped')", timeout=3000)
        count = len(requests)
        page.clock.fast_forward(60000)
        assert len(requests) == count and requests.count(report.path.as_uri()) == 1
        (tmp_path / progress.DATA).unlink()
        page.goto(report.path.as_uri())
        assert page.inner_text("#state").lower() == "stopped"


@pytest.mark.parametrize("initial, updates, expected", [
    ("running", (1, 2), ("telemetry", "telemetry")),
    ("missing", (1, 2), ("telemetry", "telemetry")),  # late start
    ("running", (1,), ("telemetry", "local")),       # stalled
    ("running", (2,), ("local", "telemetry")),       # recovered
    ("stale HTML", (1, 2), ("local", "local")),
    ("invalid JSON", (), ("local", "local")),
    ("dry-run", (), ("local", "local")),
    ("inactive", (1, 2), ("local", "local")),
])
def test_report_selection(launch, tmp_path, monkeypatch, capsys, initial, updates, expected):
    directory = tmp_path / "telemetry"
    directory.mkdir()
    pages = {"telemetry": directory / "progress.html", "local": tmp_path / "progress.html"}
    record = directory / "run.json"
    if initial == "stale HTML":
        pages["telemetry"].write_text("Old report")

    def refresh(stage):
        if not pages["telemetry"].exists():
            pages["telemetry"].write_text("Report")
        state = {"run_id": "id", "status": "dry-run" if initial == "dry-run" else "running", "stage": stage}
        if initial == "inactive":
            state["stages"] = []
        record.write_text("{" if initial == "invalid JSON" else json.dumps(state))

    def hook(method, *args):
        if method == "begin_stage" and args[0] in updates:
            refresh(args[0])

    def create(*args, **kwargs):
        if initial != "missing":
            refresh(0)
        return MagicMock(safe_hook=hook)

    factory = MagicMock(side_effect=create)
    monkeypatch.setattr(runner, "load_telemetry", factory)
    assert launch() == 0
    assert runner.execute_goal.call_count == 2
    log = capsys.readouterr().err
    for stage, source in enumerate(expected, 1):
        assert log.count(f"Stage {stage} progress:") == 1
        assert f"Stage {stage} progress: {pages[source]}" in log
    assert launch("--dry-run", "--resume-stage", "2") == 0
    factory.assert_called_once()
    assert f"Stage 2 progress: {pages[expected[-1]]}" in capsys.readouterr().err


@pytest.mark.parametrize("folder", [None, ".", "telemetry"])
def test_legacy_report(tmp_path, folder):
    page = tmp_path / folder / "progress.html" if folder else None
    if page:
        page.parent.mkdir(exist_ok=True)
        page.write_text("Preserved")
    assert runner.saved_report(tmp_path, {}) == page
