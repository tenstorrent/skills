from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr
from types import SimpleNamespace
from unittest import mock


SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "multigoal"
LOADER = importlib.machinery.SourceFileLoader("tt_metal_multigoal", str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
MULTIGOAL = importlib.util.module_from_spec(SPEC)
sys.modules[LOADER.name] = MULTIGOAL
LOADER.exec_module(MULTIGOAL)


class ShellProfileConfigTests(unittest.TestCase):
    def test_parse_args_applies_the_default(self) -> None:
        with mock.patch.object(sys, "argv", ["multigoal", "goal.txt"]):
            args = MULTIGOAL.parse_args()

        self.assertEqual(args.config, ["shell_environment_policy.experimental_use_profile=false"])

    def test_shell_profile_loading_is_disabled_by_default(self) -> None:
        self.assertEqual(
            MULTIGOAL.with_shell_profile_default([]),
            ["shell_environment_policy.experimental_use_profile=false"],
        )

    def test_explicit_shell_profile_setting_is_preserved(self) -> None:
        config = ["model_reasoning_effort=high", "shell_environment_policy.experimental_use_profile=true"]

        self.assertEqual(MULTIGOAL.with_shell_profile_default(config), config)

    def test_unrelated_config_overrides_are_preserved(self) -> None:
        self.assertEqual(
            MULTIGOAL.with_shell_profile_default(["model_reasoning_effort=high"]),
            [
                "shell_environment_policy.experimental_use_profile=false",
                "model_reasoning_effort=high",
            ],
        )


class RunnerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = pathlib.Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "workspace"
        self.repo.mkdir()
        dependency = self.root / "tt-autodebug"
        (dependency / ".codex-plugin").mkdir(parents=True)
        (dependency / ".codex-plugin/plugin.json").write_text('{"name":"tt-autodebug"}')
        for name in MULTIGOAL.DEPENDENCY_SKILLS:
            skill = dependency / "skills" / name / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("fixture")
        self.codex_home = self.root / "codex-home"
        self.tmp_dir = self.root / "volatile-tmp"
        self.tmp_dir.mkdir()
        (self.tmp_dir / "scratch.txt").write_text("temporary data")
        self.prompt = self.root / "goal.txt"
        self.prompt.write_text("/goal Complete this model bringup stage.\n")
        self.run_id = "20260904T120000Z"
        self.log_dir = self.repo / "bringup" / "artifacts" / "multigoal-runs" / self.run_id
        stack.enter_context(
            mock.patch.dict(
                os.environ,
                {"CODEX_HOME": str(self.codex_home), "TMPDIR": str(self.tmp_dir), "TT_AUTODEBUG_ROOT": str(dependency)},
                clear=True,
            )
        )
        stack.enter_context(mock.patch.object(MULTIGOAL, "timestamp", return_value=self.run_id))
        stack.enter_context(redirect_stderr(io.StringIO()))
        stack.enter_context(mock.patch.object(MULTIGOAL, "verify_enabled_installations"))

    def run_main(self, *options: str) -> None:
        argv = ["multigoal", str(self.prompt), "--repo", str(self.repo), "--codex-bin", "unused", "--allow-without-telemetry", *options]
        with mock.patch.object(sys, "argv", argv):
            self.assertEqual(MULTIGOAL.main(), 0)


class PersistentLogTests(RunnerTestCase):
    def test_default_logs_are_written_under_the_selected_repo(self) -> None:
        self.run_main("--dry-run")

        manifest = MULTIGOAL.read_manifest(self.log_dir / "manifest.txt")
        self.assertEqual(manifest["codex_home"], str(self.codex_home))
        self.assertEqual(manifest["stage_1_dry_run"], "true")
        self.assertFalse((self.codex_home / "multigoal-runs").exists())
        self.assertFalse((self.tmp_dir / "codex-multigoal-runs").exists())

    def test_explicit_codex_home_keeps_logs_in_the_workspace(self) -> None:
        explicit_home = self.root / "explicit-codex-home"
        self.run_main("--dry-run", "--codex-home", str(explicit_home))

        manifest = MULTIGOAL.read_manifest(self.log_dir / "manifest.txt")
        self.assertEqual(manifest["codex_home"], str(explicit_home))
        self.assertFalse((explicit_home / "multigoal-runs").exists())

    def test_environment_override_is_a_parent_directory(self) -> None:
        log_root = self.root / "custom-logs"
        with mock.patch.dict(os.environ, {"RUN_MULTIGOAL_LOG_DIR": str(log_root)}):
            self.run_main("--dry-run")

        self.assertTrue((log_root / self.run_id / "manifest.txt").is_file())
        self.assertFalse(self.log_dir.exists())

    def test_log_dir_overrides_environment_and_is_used_exactly(self) -> None:
        log_root = self.root / "custom-logs"
        explicit_dir = self.root / "chosen-run"
        with mock.patch.dict(os.environ, {"RUN_MULTIGOAL_LOG_DIR": str(log_root)}):
            self.run_main("--dry-run", "--log-dir", str(explicit_dir))

        self.assertTrue((explicit_dir / "manifest.txt").is_file())
        self.assertFalse(log_root.exists())
        self.assertFalse(self.log_dir.exists())

    def test_resume_after_temporary_storage_is_cleared(self) -> None:
        def interrupt_goal(*args, on_thread_started):
            on_thread_started("stage-4-thread")
            raise RuntimeError("simulated interruption")

        with mock.patch.object(MULTIGOAL, "AppServerClient"), mock.patch.object(
            MULTIGOAL, "execute_goal", side_effect=interrupt_goal
        ) as start_goal:
            with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                self.run_main("--start-index", "4")

            manifest = self.log_dir / "manifest.txt"
            original_manifest = manifest.read_text()
            self.assertEqual(MULTIGOAL.read_manifest(manifest)["stage_4_thread_id"], "stage-4-thread")
            shutil.rmtree(self.tmp_dir)

            with mock.patch.object(MULTIGOAL, "execute_resumed_goal", return_value=("complete", None)) as resume_goal:
                self.run_main("--start-index", "4", "--resume-stage", "4", "--log-dir", str(self.log_dir))

            start_goal.assert_called_once()
            resume_goal.assert_called_once()
            self.assertEqual(resume_goal.call_args.args[4], "stage-4-thread")
            self.assertTrue(manifest.read_text().startswith(original_manifest))
            self.assertEqual(MULTIGOAL.read_manifest(manifest)["stage_4_resume_1_terminal_status"], "complete")


class SourceRestartTests(RunnerTestCase):
    """A stage that read a forbidden port restarts once from its starting point."""

    def setUp(self) -> None:
        super().setUp()
        self.output = self.repo / "models/new"
        self.output.mkdir(parents=True)
        (self.output / "contract.json").write_text("untracked input\n")
        (self.repo / "user.txt").write_text("committed\n")
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("add", "user.txt")
        self.git("commit", "-qm", "Start")
        (self.repo / "user.txt").write_text("user edit\n")
        self.restrictions = []

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True).stdout

    def run_goals(self, *attempts, options=()) -> int:
        """Run the stage with one callable per attempt. Each returns the command the agent executed."""
        contract = {
            "model": {"category": "vision"},
            "paths": {"reference_root": "/upstream", "write_root": "models/new", "forbidden_read_roots": ["models/old"]},
        }
        pending = list(attempts)

        def execute(_client, args, _repo, _objective, output_log, on_thread_started, **_kwargs):
            on_thread_started("thread")
            inputs = []
            MULTIGOAL.source_access_input(args, inputs)
            self.restrictions.append(inputs[0]["text"])
            item = {"type": "commandExecution", "command": pending.pop(0)()}
            event = {"message": {"method": "item/completed", "params": {"item": item}}}
            output_log.write_text(json.dumps(event) + "\n")
            return "complete", "thread", None

        argv = ["multigoal", str(self.prompt), "--repo", str(self.repo), "--codex-bin", "unused", "--allow-without-telemetry"]
        argv += ["--bringup-contract", "contract.json", *options]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(MULTIGOAL, "AppServerClient"), mock.patch.object(
            MULTIGOAL, "load_contract", return_value=contract
        ), mock.patch.object(MULTIGOAL, "validate_reference_checkout"), mock.patch.object(
            MULTIGOAL, "validate_weight_identity"
        ), mock.patch.object(MULTIGOAL, "execute_goal", side_effect=execute):
            code = MULTIGOAL.main()
        self.assertEqual(pending, [])
        return code

    def write_model(self, text: str, command: str) -> str:
        (self.output / "model.py").write_text(text)
        self.git("add", "models/new/model.py")
        self.git("commit", "-qm", text)
        return command

    def copied(self) -> str:
        return self.write_model("copied", "cat models/old/model.py")

    def test_restart_restores_files_and_keeps_history(self) -> None:
        def clean() -> str:
            self.assertEqual([path.name for path in self.output.iterdir()], ["contract.json"])
            self.assertEqual(self.git("ls-files", "models/new"), "")
            return self.write_model("original", "cat models/new/contract.json")

        self.assertEqual(self.run_goals(self.copied, clean), 0)

        subjects = self.git("log", "--format=%s", "--reverse").splitlines()
        self.assertEqual(
            subjects, ["Start", "copied", "Restore models/new after a rejected bring-up attempt", "original"]
        )
        self.assertEqual((self.output / "contract.json").read_text(), "untracked input\n")
        self.assertEqual((self.repo / "user.txt").read_text(), "user edit\n")
        rejected = self.log_dir / "01-goal.rejected"
        self.assertEqual((rejected / "output/model.py").read_text(), "copied")
        self.assertIn("read\tmodels/old/model.py", (rejected / "01-goal.source-access.log").read_text())
        self.assertFalse((self.log_dir / "01-goal.snapshot").exists())
        self.assertIn("01-goal.rejected", self.restrictions[1])
        self.assertIn(self.git("log", "--format=%H", "--grep=^copied").strip(), self.restrictions[1])

    def test_restart_keeps_staged_changes(self) -> None:
        contract = self.output / "contract.json"
        contract.write_text("staged\n")
        self.git("add", "models/new/contract.json")
        contract.write_text("unstaged\n")
        status = self.git("status", "--porcelain", "models/new")

        def commits_everything() -> str:
            (self.output / "model.py").write_text("copied")
            self.git("add", "models/new")
            self.git("commit", "-qm", "copied")
            return "cat models/old/model.py"

        def clean() -> str:
            self.assertEqual(self.git("show", ":models/new/contract.json"), "staged\n")
            self.assertEqual(contract.read_text(), "unstaged\n")
            self.assertEqual(self.git("status", "--porcelain", "models/new"), status)
            return "ls"

        self.assertEqual(self.run_goals(commits_everything, clean), 0)

    def test_restart_keeps_intent_to_add_entries(self) -> None:
        draft = self.output / "draft [local].py"
        draft.write_text("#!/bin/sh\n")
        draft.chmod(0o755)
        link = self.output / "link.py"
        link.symlink_to(draft.name)
        self.git("add", "-N", "--", "models/new")
        draft.unlink()
        baseline_status = self.git("status", "--porcelain", "--", "models/new")
        baseline_index = self.git("ls-files", "--stage", "--debug", "--", "models/new")

        def clean() -> str:
            self.assertEqual(self.git("status", "--porcelain", "--", "models/new"), baseline_status)
            self.assertEqual(self.git("ls-files", "--stage", "--debug", "--", "models/new"), baseline_index)
            self.assertEqual(self.git("diff", "--cached", "--name-only", "--ita-invisible-in-index"), "")
            self.assertFalse(draft.exists())
            self.assertEqual(link.readlink(), pathlib.Path(draft.name))
            return "ls"

        self.assertEqual(self.run_goals(self.copied, clean), 0)

    def test_older_snapshot_with_ambiguous_index_is_left_intact(self) -> None:
        draft = self.output / "draft.py"
        draft.write_text("local draft\n")
        self.git("add", "-N", "--", "models/new/draft.py")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        recovery = MULTIGOAL.StageRecovery(self.repo, "models/new", self.log_dir, "01-goal")
        recovery.save()
        state_path = recovery.snapshot / "state.json"
        state = json.loads(state_path.read_text())
        del state["intent_to_add"]
        state_path.write_text(json.dumps(state))
        before = self.git("status", "--porcelain", "--", "models/new")

        with self.assertRaisesRegex(MULTIGOAL.RecoveryError, "older snapshot cannot distinguish"):
            recovery.roll_back()

        self.assertFalse(recovery.rejected.exists())
        self.assertEqual(self.git("status", "--porcelain", "--", "models/new"), before)
        self.assertEqual(draft.read_text(), "local draft\n")

    def test_second_forbidden_read_stops_the_run(self) -> None:
        self.assertEqual(self.run_goals(self.copied, lambda: "cat models/old/model.py"), 8)

    def test_reading_the_rejected_attempt_stops_the_run(self) -> None:
        rejected = self.log_dir / "01-goal.rejected/output/model.py"
        self.assertEqual(self.run_goals(self.copied, lambda: f"cat {rejected}"), 8)
        self.assertTrue(rejected.exists())

    def test_reading_a_rejected_commit_stops_the_run(self) -> None:
        def show() -> str:
            return "git show " + self.git("log", "--format=%h", "--grep=^copied").strip()

        self.assertEqual(self.run_goals(self.copied, show), 8)

    def test_changes_outside_the_write_root_prevent_a_restart(self) -> None:
        def edits_user_file() -> str:
            (self.repo / "user.txt").write_text("overwritten by the agent\n")
            return self.copied()

        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.run_goals(edits_user_file), 8)
        self.assertEqual((self.output / "model.py").read_text(), "copied")
        self.assertEqual(self.git("rev-parse", "HEAD~1"), head)

    def test_resume_after_a_rollback_starts_a_fresh_attempt(self) -> None:
        with mock.patch.object(MULTIGOAL, "run_stage", side_effect=[0, RuntimeError("simulated interruption")]):
            with mock.patch.object(MULTIGOAL, "source_access_passes", return_value=False):
                with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                    self.run_goals()
        options = ("--resume-stage", "1", "--log-dir", str(self.log_dir))
        self.assertEqual(self.run_goals(lambda: "ls", options=options), 0)
        self.assertIn("01-goal.rejected", self.restrictions[0])


class StopThreadsTests(unittest.TestCase):
    def setUp(self) -> None:
        paths = {"reference_root": "/upstream", "write_root": "models/new", "forbidden_read_roots": ["models/old"]}
        access = MULTIGOAL.SourceAccess({"paths": paths}, pathlib.Path("/repo"))
        self.state = MULTIGOAL.StageState("main", "goal", monitor=MULTIGOAL.AccessMonitor(access))

    @staticmethod
    def item(kind, thread, name, command):
        details = {"type": "commandExecution", "id": name, "command": command}
        return {"method": f"item/{kind}", "params": {"threadId": thread, "item": details}}

    @staticmethod
    def turn(kind, thread):
        return {"method": f"turn/{kind}", "params": {"threadId": thread, "turn": {"id": f"{thread}-turn"}}}

    def stop(self, events, during=None, late_end=None):
        """Replay the events. `during` maps a request to events in its first response, `late_end` follows them."""
        requests = []
        during = dict(during or {})
        turn = self.turn

        class Client:
            def read_event(self, _log, on_event):
                on_event(events.pop(0))

            def request(self, method, params, _log, on_event):
                requests.append((method, params.get("threadId"), len(events)))
                if method == "turn/interrupt":
                    on_event(turn("completed", params["threadId"]))
                for event in during.pop(method, []):
                    on_event(event)
                    events.append(late_end)
                return {}

        with mock.patch.object(MULTIGOAL.time, "sleep"):
            self.assertEqual(MULTIGOAL.wait_for_stage_terminal(Client(), None, self.state), "forbiddenRead")
        self.assertEqual(events, [])
        return [request for request in requests if request[0] != "thread/goal/get"]

    def started(self):
        read = "cat models/old/model.py"
        return [
            self.turn("started", "main"),
            self.turn("started", "subagent"),
            self.item("started", "subagent", "test", "pytest models/new"),
            self.item("started", "main", "read", read),
            self.item("completed", "main", "read", read),
        ]

    def test_waits_for_running_commands_then_interrupts_every_agent(self) -> None:
        requests = self.stop([*self.started(), self.item("completed", "subagent", "test", "pytest models/new")])
        self.assertEqual(
            requests, [("thread/goal/set", "main", 0), ("turn/interrupt", "main", 0), ("turn/interrupt", "subagent", 0)]
        )

    def test_waits_for_a_subagent_command_after_the_goal_ends(self) -> None:
        goal = {"objective": "goal", "status": "complete"}
        events = [
            *self.started(),
            {"method": "thread/goal/updated", "params": {"threadId": "main", "goal": goal}},
            self.turn("completed", "main"),
            self.item("completed", "subagent", "test", "pytest models/new"),
        ]
        self.assertEqual(self.stop(events), [("turn/interrupt", "subagent", 0)])

    def test_waits_for_a_command_that_starts_while_stopping(self) -> None:
        test = "pytest models/new"
        for method in ("thread/goal/set", "turn/interrupt"):
            with self.subTest(method):
                self.setUp()
                events = [*self.started(), self.item("completed", "subagent", "test", test)]
                during = {method: [self.item("started", "subagent", "late", test)]}
                late_end = self.item("completed", "subagent", "late", test)
                requests = self.stop(events, during, late_end)
                self.assertEqual(requests[-1], ("turn/interrupt", "subagent", 0))
                self.assertEqual([r for r in requests if r[1] == "subagent"], requests[-1:])

    def test_resume_waits_for_commands_from_the_active_turn(self) -> None:
        args = SimpleNamespace(
            _source_access=self.state.monitor.access, approval_policy="never", sandbox="workspace-write",
            model=None, service_tier=None,
        )
        for tool_type in ("commandExecution", "mcpToolCall"):
            for complete_during_resume in (False, True):
                with self.subTest(tool_type=tool_type, complete_during_resume=complete_during_resume):
                    tool = {"type": tool_type, "status": "inProgress", "id": "validation"}
                    finished = self.item("completed", "main", "validation", "pytest models/new")
                    finished["params"]["item"].update(type=tool_type, status="completed")
                    read = self.item("completed", "subagent", "read", "cat models/old/model.py")
                    events = [] if complete_during_resume else [read, finished]
                    interrupts = []
                    test = self

                    class Client:
                        def read_event(self, _log, on_event):
                            on_event(events.pop(0))

                        def request(self, method, params, _log, on_event=None):
                            if method == "thread/resume":
                                if complete_during_resume:
                                    on_event(finished)
                                    on_event(read)
                                turn = {"id": "main-turn", "status": "inProgress", "items": [tool]}
                                return {"thread": {"id": "main", "turns": [turn]}}
                            if method == "thread/goal/set":
                                if complete_during_resume:
                                    test.assertEqual(params["status"], "paused")
                                return {"goal": {"objective": "goal", "status": params["status"]}}
                            if method == "turn/interrupt":
                                interrupts.append((params["turnId"], len(events)))
                                on_event(test.turn("completed", "main"))
                            return {}

                    with tempfile.TemporaryDirectory() as temporary, mock.patch.object(MULTIGOAL.time, "sleep"):
                        root = pathlib.Path(temporary)
                        status, _ = MULTIGOAL.execute_resumed_goal(
                            Client(), args, root, "goal", "main", root / "events.jsonl", root / "prompt.txt",
                        )
                    self.assertEqual(status, "forbiddenRead")
                    self.assertEqual(events, [])
                    self.assertEqual(interrupts, [("main-turn", 0)])


if __name__ == "__main__":
    unittest.main()
