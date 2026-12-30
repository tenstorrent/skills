"""Local progress through the runner, without models, devices or private plugins."""
import importlib.machinery
import importlib.util
import json
from pathlib import Path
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
    prompts = [tmp_path / "03-functional-model.txt", tmp_path / "05-task-eval.txt"]
    for prompt in prompts:
        prompt.write_text("/goal Exercise this stage.")
    monkeypatch.setenv("TT_AUTODEBUG_ROOT", str(ROOT / "plugins/tt-autodebug"))
    monkeypatch.delenv("TT_BRINGUP_TELEMETRY_ROOT", raising=False)
    monkeypatch.setattr(runner, "AppServerClient", MagicMock())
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


def test_preview_then_live_run_without_telemetry(launch, tmp_path, capsys, monkeypatch):
    goal = MagicMock(return_value=("complete", "thread", None))
    monkeypatch.setattr(runner, "execute_goal", goal)

    assert launch("--dry-run") == 0
    runner.AppServerClient.assert_not_called()
    goal.assert_not_called()
    preview = capsys.readouterr().err
    assert "check telemetry" in preview and "without --dry-run" in preview
    assert "runner failed and cannot resume" in preview

    assert launch("--allow-without-telemetry") == 0
    assert goal.call_count == 2
    assert progress._read(tmp_path)["status"] == "complete"
    live = capsys.readouterr().err
    assert "Telemetry OFF" in live and "No stages executed" not in live


def test_hand_run(launch, tmp_path):
    assert launch("--dry-run") == 0
    page = tmp_path / "progress.html"
    assert progress._read(tmp_path)["status"] == "dry-run"
    with pytest.raises(subprocess.CalledProcessError) as error:
        update(tmp_path, 1, "--status", "running")
    assert "PAUSED" in error.value.stderr
    assert progress._read(tmp_path)["status"] == "dry-run"
    notice = update(tmp_path, 1, "--status", "running", "--allow-without-telemetry").stderr
    assert str(page) in notice and "Telemetry OFF" in notice
    live = page.read_bytes()
    update(tmp_path, 1, "--status", "complete", "--check", "pass", "--metric", "PCC=0.999")
    assert page.read_bytes() == live
    assert str(page) in update(tmp_path, 2, "--status", "running", "--allow-without-telemetry").stderr
    update(tmp_path, 2, "--status", "blocked")
    assert progress._read(tmp_path)["status"] == "stopped"
    update(tmp_path, 2, "--status", "running", "--allow-without-telemetry")
    update(tmp_path, 2, "--status", "complete", "--metric", "bbox AP=0.35")
    assert progress._read(tmp_path)["status"] == "complete"
    assert '"bbox AP": 0.35' in page.read_text()
    assert '"PCC": 0.999' in page.read_text()


def test_checks_resume_and_stage_links(launch, tmp_path, capsys, monkeypatch):
    page = tmp_path / "progress.html"
    (tmp_path / "05-task-eval.check.sh").write_text("exit 2")
    check = MagicMock(return_value=runner.CHECK_CRITICAL)
    monkeypatch.setattr(runner, "run_check_script", check)

    def goal(client, args, repo, objective, output_log, on_thread_started):
        index = args._progress.active
        items = []
        runner.progress_input(args, items)
        assert page.as_uri() in items[0]["text"]
        assert "Telemetry OFF" in items[0]["text"]
        assert f"--stage {index}" in items[0]["text"]
        assert progress._read(tmp_path)["stages"][str(index)]["status"] == "running"
        on_thread_started(str(index))
        update(tmp_path, index, "--metric", "PCC=0.99")
        return "complete", str(index), None

    monkeypatch.setattr(runner, "execute_goal", goal)
    assert launch("--allow-without-telemetry") == 6
    data = progress._read(tmp_path)
    assert data["status"] == "stopped"
    assert data["stages"]["2"]["check"] == "critical-fail"
    assert data["stages"]["2"]["metrics"] == {"PCC": 0.99}
    log = capsys.readouterr().err
    for n in (1, 2):
        assert f"Stage {n} progress: {page}" in log
    assert launch("--resume-stage", "2", "--dry-run") == 0
    assert progress._read(tmp_path) == data
    preview = capsys.readouterr().err
    assert "Resume preview only" in preview
    assert "Stage 1 progress:" not in preview
    assert preview.count(f"Stage 2 progress: {page}") == 1

    def resume(*args):
        state = progress._read(tmp_path)["stages"]
        assert state["1"] == data["stages"]["1"]
        assert state["2"]["status"] == "resuming"
        assert state["2"]["metrics"] == {}
        return "complete", None

    monkeypatch.setattr(runner, "execute_resumed_goal", resume)
    check.return_value = runner.CHECK_PASS
    assert launch("--resume-stage", "2", "--allow-without-telemetry") == 0
    assert f"Stage 2 progress: {page}" in capsys.readouterr().err
    assert progress._read(tmp_path)["status"] == "complete"
    assert progress._read(tmp_path)["stages"]["2"]["check"] == "pass"


def test_interruption(launch, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "execute_goal", MagicMock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        launch("--allow-without-telemetry")
    data = progress._read(tmp_path)
    assert data["status"] == data["stages"]["1"]["status"] == "interrupted"
    assert data["stages"]["2"]["status"] == "pending"


@pytest.mark.parametrize("workflow", ["text", "cv", "hybrid"])
def test_selected_plan_and_safe_snapshot(tmp_path, workflow):
    prompts = sorted((SCRIPTS.parent / "prompts" / f"model_bringup_{workflow}").glob("*.txt"))
    assert prompts
    report = progress.Progress.plan(tmp_path, "</script><img>", prompts, 3)
    report.publish()
    assert report.state["stages"]["3"]["name"] == prompts[0].stem
    assert len(report.state["stages"]) == len(prompts)
    html = report.path.read_text()
    assert "data-server-no-reload" in html
    assert "__REPORT_NONCE__" not in html
    assert "Content-Security-Policy" in html
    assert "location.reload" not in html and 'http-equiv="refresh"' not in html
    assert "</script><img>" not in html


def test_report_failure_does_not_stop_goals(launch, monkeypatch, capsys):
    monkeypatch.setattr(progress, "_replace", MagicMock(side_effect=OSError("read only")))
    goal = MagicMock(return_value=("complete", "thread", None))
    monkeypatch.setattr(runner, "execute_goal", goal)
    assert launch("--allow-without-telemetry") == 0
    assert goal.call_count == 2
    assert "Progress report unavailable" in capsys.readouterr().err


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
        requests, navigations = [], []
        page.on("request", lambda req: requests.append(req.url))
        page.on("framenavigated", lambda frame: navigations.append(frame.url))
        page.clock.install()
        # The embedded preview injects its client after the first <head...>
        # match (including <header>), or the body if there is no such match.
        html = report.path.read_text()
        insertion = html.find("<head")
        if insertion < 0:
            insertion = html.index("<body")
        start = html.index(">", insertion) + 1
        (tmp_path / "preview.js").write_text("window.previewClientStarted = true")
        preview = tmp_path / "preview.html"
        preview.write_text(html[:start] + '<script src="preview.js"></script>' + html[start:])
        page.goto(preview.as_uri())
        assert not page.evaluate("window.previewClientStarted")
        page.evaluate("window.print = () => { window.printCalled = true }")
        page.locator("#print").click()
        assert page.evaluate("window.printCalled")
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
        assert len(requests) == count and len(navigations) == 1
        (tmp_path / progress.DATA).unlink()
        page.goto(report.path.as_uri())
        assert page.inner_text("#state").lower() == "stopped"
        assert len(requests) == count + 1
        browser.close()


@pytest.mark.parametrize("mode", ["dry-run", "running"])
def test_verified_telemetry_is_the_only_report(launch, tmp_path, monkeypatch, capsys, mode):
    directory = tmp_path / "telemetry"
    page = directory / "progress.html"

    def create(*args, **kwargs):
        directory.mkdir()
        (directory / "run.json").write_text(json.dumps({"run_id": "sample", "status": mode}))
        page.write_text("<html>Report</html>")
        extension = MagicMock()

        def hook(method, *values):
            if method == "begin_stage":
                (directory / "run.json").write_text(json.dumps({
                    "run_id": "sample", "status": mode, "stage": values[0],
                }))

        extension.safe_hook.side_effect = hook
        return extension

    def goal(client, args, *values, **kwargs):
        items = []
        runner.progress_input(args, items)
        assert page.as_uri() in items[0]["text"]
        assert "Telemetry ON locally" in items[0]["text"]
        assert "--metric" not in items[0]["text"]
        return "complete", "thread", None

    monkeypatch.setattr(runner, "load_telemetry", create)
    monkeypatch.setattr(runner, "execute_goal", goal)
    assert (launch("--dry-run") if mode == "dry-run" else launch()) == 0
    log = capsys.readouterr().err
    assert ("preview only" if mode == "dry-run" else "Telemetry ON locally") in log
    assert all(f"Stage {n} progress: {page}" in log for n in (1, 2))
    assert not (tmp_path / "progress.html").exists()
    assert not (tmp_path / "progress-data.js").exists()


@pytest.mark.parametrize("mode", ["missing", "stale", "broken", "preview"])
def test_telemetry_unavailable_or_unverified(launch, tmp_path, monkeypatch, capsys, mode):
    directory = tmp_path / "telemetry"
    directory.mkdir()
    page = directory / "progress.html"
    page.write_text("<html>Old report</html>")
    state = directory / "run.json"
    state.write_text(json.dumps({"run_id": "older", "status": "running"}))

    def create(*args, **kwargs):
        if mode == "missing":
            return None
        if mode != "stale":
            page.write_text("<html>Changed</html>")
            state.write_text("{" if mode == "broken" else json.dumps({"run_id": "new", "status": "dry-run"}))
        return MagicMock()

    monkeypatch.setattr(runner, "load_telemetry", create)
    monkeypatch.setattr(runner, "execute_goal", MagicMock(return_value=("complete", "thread", None)))
    assert launch() == 9
    runner.AppServerClient.assert_not_called()
    runner.execute_goal.assert_not_called()
    assert progress._read(tmp_path)["status"] == "paused"
    log = capsys.readouterr().err
    assert "PAUSED" in log and "--allow-without-telemetry" in log
    assert ("Telemetry OFF" if mode == "missing" else "Telemetry report unverified") in log
    assert str(page) not in log and str(tmp_path / "progress.html") in log
    assert "WARNING:" in progress._read(tmp_path)["telemetry"]


def test_stalled_telemetry_downgrades_at_stage_start(launch, tmp_path, monkeypatch, capsys):
    def create(*args, **kwargs):
        directory = tmp_path / "telemetry"
        directory.mkdir()
        (directory / "run.json").write_text(json.dumps({"run_id": "sample", "status": "running"}))
        (directory / "progress.html").write_text("<html>Startup</html>")
        return MagicMock()  # No new run record at stage entry.

    monkeypatch.setattr(runner, "load_telemetry", create)
    monkeypatch.setattr(runner, "execute_goal", MagicMock(return_value=("complete", "thread", None)))
    assert launch() == 9
    runner.execute_goal.assert_not_called()
    log = capsys.readouterr().err
    assert "telemetry/run.json was not updated" in log
    assert "Telemetry report unverified" in log
    assert "PAUSED at stage 1" in log
    assert progress._read(tmp_path)["status"] == "paused"


@pytest.mark.parametrize("scenario", ["late", "recovered", "stalled"])
def test_stage_entry_selects_one_report_and_resume_preserves_it(launch, tmp_path, monkeypatch, capsys, scenario):
    local = tmp_path / "progress.html"
    directory = tmp_path / "telemetry"
    page = directory / "progress.html"
    record = directory / "run.json"
    selected = {"late": [page, page], "recovered": [local, page], "stalled": [page, local]}[scenario]

    def refresh(stage):
        if not page.exists():
            directory.mkdir()
            page.write_text("<html>Report</html>")
        record.write_text(json.dumps({"run_id": "sample", "status": "running", "stage": stage}))

    def hook(method, *values):
        if method == "begin_stage" and selected[values[0] - 1] == page:
            refresh(values[0])

    def create(*args, **kwargs):
        if scenario != "late":
            refresh(0)
        extension = MagicMock()
        extension.safe_hook.side_effect = hook
        return extension

    def goal(client, args, *values, **kwargs):
        items = []
        runner.progress_input(args, items)
        report = next(expected)
        assert report.as_uri() in items[0]["text"]
        assert ("Telemetry ON locally" in items[0]["text"]) == (report == page)
        return "complete", "thread", None

    expected = iter(selected)
    factory = MagicMock(side_effect=create)
    monkeypatch.setattr(runner, "load_telemetry", factory)
    monkeypatch.setattr(runner, "execute_goal", goal)
    assert launch("--allow-without-telemetry") == 0
    log = capsys.readouterr().err
    for index, report in enumerate(selected, 1):
        assert log.count(f"Stage {index} progress:") == 1
        assert f"Stage {index} progress: {report}" in log
    if selected[-1] == page:
        assert progress._read(tmp_path)["status"] == "replaced"
    else:
        assert progress._read(tmp_path)["status"] == "complete"

    saved = {p: p.read_bytes() for p in (local, tmp_path / progress.DATA, page, record)}
    assert launch("--dry-run", "--resume-stage", "2") == 0
    factory.assert_called_once()
    assert all(p.read_bytes() == data for p, data in saved.items())
    preview = capsys.readouterr().err
    assert "Resume preview only" in preview and "Telemetry ON" not in preview
    assert "Stage 1 progress:" not in preview
    assert preview.count("Stage 2 progress:") == 1
    assert f"Stage 2 progress: {selected[-1]}" in preview


def test_resume_preview_without_saved_report(launch, tmp_path, capsys):
    assert launch("--dry-run") == 0
    capsys.readouterr()
    (tmp_path / "progress.html").unlink()
    assert launch("--dry-run", "--resume-stage", "1") == 0
    log = capsys.readouterr().err
    assert "No saved progress report" in log
    assert "Stage 1 progress:" not in log
    assert not (tmp_path / "progress.html").exists()


@pytest.mark.parametrize("folder", [".", "telemetry"])
def test_resume_preview_with_legacy_manifest(launch, tmp_path, capsys, folder):
    (tmp_path / "manifest.txt").write_text("stage_1_thread_id=previous\n")
    page = tmp_path / folder / "progress.html"
    page.parent.mkdir(exist_ok=True)
    page.write_text("<html>Preserved</html>")
    assert launch("--dry-run", "--resume-stage", "1") == 0
    log = capsys.readouterr().err
    assert "Resume preview only" in log and "Telemetry ON" not in log
    assert all(f"Stage {n} progress: {page}" in log for n in (1, 2))
    assert page.read_text() == "<html>Preserved</html>"

@pytest.mark.parametrize("configured", [True, False])
def test_missing_collection_stops_before_app_server(launch, tmp_path, capsys, configured):
    options = ["--telemetry-plugin", str(tmp_path / "missing")] if configured else []
    assert launch(*options) == 9
    runner.AppServerClient.assert_not_called()
    warning = capsys.readouterr().err
    reason = "Telemetry plugin could not load" if configured else "No plugin selected"
    assert reason in warning and reason in (tmp_path / "progress.html").read_text()
    assert "PAUSED" in warning
    manifest = (tmp_path / "manifest.txt").read_text()
    assert "allow_without_telemetry=False" in manifest
    assert f"telemetry_reason={reason}" in manifest


def test_lost_collection_before_second_stage(launch, tmp_path, monkeypatch, capsys):
    directory = tmp_path / "telemetry"
    directory.mkdir()

    def refresh(index):
        (directory / "run.json").write_text(json.dumps({
            "run_id": "test", "status": "running", "stages": [{"index": index, "status": "active"}]
        }))

    def create(*args, **kwargs):
        (directory / "progress.html").write_text("report")
        refresh(0)
        collector = MagicMock()
        # A live heartbeat with a stale stage must not dispatch another goal.
        collector.safe_hook.side_effect = lambda method, *args: refresh(1) if method == "begin_stage" else None
        return collector

    monkeypatch.setattr(runner, "load_telemetry", create)
    goal = MagicMock(return_value=("complete", "thread", None))
    monkeypatch.setattr(runner, "execute_goal", goal)
    assert launch() == 9
    assert goal.call_count == 1
    assert "did not activate stage 2" in capsys.readouterr().err
    assert progress._read(tmp_path)["status"] == "paused"
    assert "stage_2_thread_id=" in (tmp_path / "manifest.txt").read_text()


def test_attempt_requires_new_telemetry_record(launch, tmp_path, monkeypatch, capsys):
    directory = tmp_path / "telemetry"
    directory.mkdir()

    def create(*args, **kwargs):
        page = directory / "progress.html"
        page.write_text("startup")
        record = directory / "run.json"
        record.write_text(json.dumps({"run_id": "sample", "status": "running"}))
        def hook(method, *args):
            if method == "begin_stage":
                record.write_text(json.dumps({"run_id": "sample", "status": "running", "stage": args[0]}))
        extension = MagicMock()
        extension.safe_hook.side_effect = hook
        return extension

    monkeypatch.setattr(runner, "load_telemetry", create)
    assert launch() == 9
    assert "was not updated" in capsys.readouterr().err
    assert "thread/start" not in str(runner.AppServerClient.mock_calls)
