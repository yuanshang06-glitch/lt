from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from test_tasks import TaskRunnerFixture
import lt


_RUN_TASK_QUEUE = lt._runner_task_queue_process


class PackageFixture:
    publisher = "2p2nqsd0c76g0"

    def appx_environment(self):
        self.program_files = self.root / "Program Files"
        self.windows_apps = self.program_files / "WindowsApps"
        self.configured = self.exe(self.windows_apps / ("OpenAI.Codex_26.1120.6357.0_x64__" + self.publisher))
        self.isolate(patch.dict(os.environ, {"ProgramW6432": str(self.program_files)}))

    @staticmethod
    def exe(location):
        return location / "app" / "resources" / "codex.exe"

    def package(self, version, *, publisher=None, name="OpenAI.Codex", root=None, create=True):
        publisher = publisher if publisher is not None else self.publisher
        root = root if root is not None else self.windows_apps
        location = root / ("%s_%s_x64__%s" % (name, version, publisher))
        executable = self.exe(location)
        if create:
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.touch()
        return {"Name": name, "PublisherId": publisher, "Version": version, "InstallLocation": str(location)}, executable

    @staticmethod
    def package_output(*rows):
        return subprocess.CompletedProcess([], 0, json.dumps(rows), "")


class WindowsPackageLookupTest(PackageFixture, unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lt19-appx-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.host = self.root / "host"
        self.host.mkdir()
        self.appx_environment()
        self.isolate(patch.object(lt, "IS_WIN", True))
        self.powershell = self.isolate(patch.object(lt.subprocess, "run"))

    def isolate(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def resolve(self):
        return lt._runner_queue_executable(str(self.host), str(self.configured))

    def test_configured_path_exists_no_query_and_still_overrides_cached_result(self):
        package, _ = self.package("26.1123.9000.0")
        self.powershell.return_value = self.package_output(package)
        self.configured.parent.mkdir(parents=True)
        self.configured.touch()
        self.assertEqual(self.resolve(), str(self.configured))
        self.powershell.assert_not_called()
        self.configured.unlink()
        self.assertNotEqual(self.resolve(), str(self.configured))
        self.configured.touch()
        self.assertEqual(self.resolve(), str(self.configured))
        self.powershell.assert_called_once()

    def test_rejects_wrong_publisher_foreign_location_missing_exe_and_similar_name(self):
        cases = (
            {"publisher": "differentpublisher"}, {"publisher": self.publisher.upper()},
            {"root": self.program_files / "WindowsAppsBackup"}, {"create": False},
            {"name": "OpenAI.CodexPrimaryRuntime"},
        )
        packages = [self.package("26.1123.%d.0" % number, **case)[0] for number, case in enumerate(cases, 9000)]
        for package in packages:
            with self.subTest(package=package):
                self.powershell.return_value = self.package_output(package)
                with self.assertRaisesRegex(lt._QueueNotStarted, "未找到可用"):
                    self.resolve()
        self.assertEqual(list(self.host.iterdir()), [])

    def test_no_lookup_for_missing_standalone_cli_or_on_posix(self):
        standalone = str(self.root / "bin" / "codex.exe")
        self.assertEqual(lt._runner_queue_executable(str(self.host), standalone), standalone)
        with patch.object(lt, "IS_WIN", False):
            self.assertEqual(self.resolve(), str(self.configured))
        self.powershell.assert_not_called()

    def test_lookup_errors_report_prelaunch_without_returning_unverified_path(self):
        cases = (
            subprocess.CompletedProcess([], 1, "", "query failed"),
            subprocess.TimeoutExpired(["powershell.exe"], 10),
            FileNotFoundError("powershell.exe unavailable"),
            subprocess.CompletedProcess([], 0, "not json", ""),
            subprocess.CompletedProcess([], 0, '{"Name":"OpenAI.Codex"}', ""),
        )
        for case in cases:
            with self.subTest(case=case):
                self.powershell.side_effect = [case]
                with self.assertRaisesRegex(lt._QueueNotStarted, "Get-AppxPackage"):
                    self.resolve()


class TaskLT19Test(PackageFixture, TaskRunnerFixture, unittest.TestCase):
    def setup_appx_queue(self):
        self.appx_environment()
        config = self.read(self.config_path)
        config["templates"]["default"]["prefix"][0] = str(self.configured)
        self.write(self.config_path, config)
        resolve = lt._runner_queue_executable

        def simulate_windows_lookup(*args, **kwargs):
            with patch.object(lt, "IS_WIN", True):
                return resolve(*args, **kwargs)

        self.isolate(patch.object(lt, "_runner_queue_executable", side_effect=simulate_windows_lookup))
        return self.isolate(patch.object(lt.subprocess, "run"))

    def events(self, second):
        log = self.tick(second)
        self.assertEqual(log["errors"], [])
        self.assertEqual(log["tasks"]["errors"], [])
        return log["tasks"]["queued"]

    def delivery_rows(self):
        with closing(sqlite3.connect(self.host / "runner-tasks.sqlite3")) as db:
            return db.execute("""SELECT kind, status, queue_attempts FROM task_deliveries ORDER BY rowid""").fetchall()

    def test_missing_windowsapps_path_queues_newest_and_records_both_paths(self):
        powershell = self.setup_appx_queue()
        first, old = self.package("26.1123.9.0")
        second, latest = self.package("26.1123.10.0")
        powershell.return_value = self.package_output(second, first)
        self.submit.side_effect = lambda argv, **_: subprocess.CompletedProcess(argv, 0, b"queued", b"")
        original_config = self.config_path.read_bytes()
        self.start()
        queued, = self.events(610)
        receipt = self.read(Path(queued["receipt"]))
        self.assertEqual((queued["status"], receipt["configured_path"], receipt["actual_path"]),
                         ("queued", str(self.configured), str(latest)))
        self.assertEqual(receipt["argv"], [str(latest), "queue", "--thread", self.worker, "--message=" + self.fixed])
        self.assertIn("排队  %s  退出码 0" % self.task, self.ok("last", "-n", "1"))
        self.assertEqual(self.config_path.read_bytes(), original_config)
        argv, = powershell.call_args.args
        self.assertIn("Get-AppxPackage -Name OpenAI.Codex", argv[-1])
        self.assertEqual(powershell.call_args.kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.consume(self.worker, "first-queued-reply", 620, self.fixed, tool=True)
        queued_again, = self.events(1230)
        self.assertEqual(queued_again["actual_path"], str(latest))
        powershell.assert_called_once()
        self.assertTrue(old.exists())

    def test_retry_same_message_after_cached_executable_disappears(self):
        powershell = self.setup_appx_queue()
        first, exe1 = self.package("26.1123.9000.0")
        second, exe2 = self.package("26.1124.9000.0")
        powershell.side_effect = [self.package_output(first), self.package_output(second)]
        self.submit.side_effect = [lt._QueueNotStarted("executable moved"),
                                   subprocess.CompletedProcess([], 0, b"queued", b"")]
        self.start()
        fail, = self.events(610)
        self.assertEqual((fail["status"], fail["actual_path"]), ("failed", str(exe1)))
        exe1.unlink()
        success, = self.events(611)
        self.assertEqual((success["status"], success["actual_path"], success["attempt"]), ("queued", str(exe2), 2))
        self.assertEqual(fail["receipt"], success["receipt"])
        first_args, second_args = [call.args[0] for call in self.submit.call_args_list]
        self.assertEqual(first_args[1:], second_args[1:])
        self.assertEqual(powershell.call_count, 2)
        self.assertEqual(self.show(611)["nudge_count"], 1)

    def test_malformed_query_is_logged_as_failed_without_starting_queue(self):
        powershell = self.setup_appx_queue()
        powershell.return_value = subprocess.CompletedProcess([], 0, "unexpected", "")
        self.start()
        row, = self.events(610)
        self.assertEqual(row["status"], "failed")
        self.assertIn("未启动：Get-AppxPackage", row["error"])
        self.assertIsNone(row["actual_path"])
        self.submit.assert_not_called()

    def test_status_prints_configured_existence_and_actual_source_to_stderr(self):
        powershell = self.setup_appx_queue()
        package, latest = self.package("26.1123.9000.0")
        powershell.return_value = self.package_output(package)
        for configure_exists in (False, True):
            if configure_exists:
                self.configured.parent.mkdir(parents=True)
                self.configured.touch()
            with self.subTest(configure_exists=configure_exists), patch.object(lt, "IS_WIN", True), \
                    patch.object(lt, "_runner_scheduler_status"):
                code, stdout, stderr = self.call("runner", "status")
                self.assertEqual(code, 0, stderr)
                self.assertIn("暂无 tick 记录", stdout)
                self.assertIn(str(self.configured) + ("（存在）" if configure_exists else "（不存在）"), stderr)
                self.assertIn(str(self.configured) + "（模板）" if configure_exists else str(latest) + "（自动查找）", stderr)
        powershell.assert_called_once()
        self.assertEqual(list(self.host.glob("runner-codex-*.json")), [])

    def test_actual_missing_exe_is_failed_three_times_and_notifies_once(self):
        self.submit.side_effect = _RUN_TASK_QUEUE
        self.start()
        for attempt in range(1, 4):
            with self.subTest(attempt=attempt):
                row, = self.events(609 + attempt)
                receipt = self.read(Path(row["receipt"]))
                self.assertEqual((row["status"], row["attempt"], receipt["status"]), ("failed", attempt, "failed"))
                self.assertTrue(receipt["error"].startswith("未启动："), receipt)
                self.assertEqual(receipt["argv"][-1], "--message=" + self.fixed)
                self.assertEqual(len(self.incidents("连续 3 次")), int(attempt == 3))
        self.assertEqual(self.events(613), [])
        self.assertEqual(self.delivery_rows(), [("worker-auto", "failed", 3)])
        self.assertEqual(self.show(613)["nudge_count"], 1)
        self.assertEqual(self.submit.call_count, 3)
        if lt.IS_WIN:
            self.notify.assert_called_once()

    def test_failed_stall_does_not_block_due_report_or_next_worker_stall(self):
        self.settings(stall_after="4m", owner_quiet="2m", report_every="4m")
        self.start()
        self.register_supervisor()
        self.events(15)

        def simulate(argv, **options):
            if argv[-1].startswith("--message=[监工事件") and len(self.messages) == 0:
                raise lt._QueueNotStarted("fixture: executable unavailable")
            return self.capture_queue(argv, **options)

        self.submit.side_effect = simulate
        first, = self.events(252)
        self.assertEqual((first["kind"], first["status"]), ("monitor-stall", "failed"))
        retry, report = self.events(492)
        self.assertEqual((retry["kind"], retry["status"]), ("monitor-stall", "failed"))
        self.assertEqual((report["kind"], report["status"]), ("monitor-report", "queued"))
        self.submit.side_effect = lt._QueueNotStarted("fixture: still unavailable")
        third, = self.events(493)
        self.assertEqual((third["kind"], third["attempt"], third["status"]), ("monitor-stall", 3, "failed"))
        self.consume(self.supervisor, "periodic-reply", 494, self.messages[0][1])
        self.begin_turn(self.worker, "next-worker-turn", 500)
        self.finish_turn(self.worker, "next-worker-turn", 503)
        self.submit.side_effect = self.capture_queue
        next_stall, = self.events(743)
        self.assertEqual((next_stall["kind"], next_stall["status"], next_stall["attempt"]), ("monitor-stall", "queued", 1))
        self.assertNotEqual(next_stall["receipt"], first["receipt"])

    def test_nonzero_exit_is_never_retried(self):
        self.start()
        self.submit.side_effect = None
        self.submit.return_value = subprocess.CompletedProcess([], 7, b"", b"nonzero")
        row, = self.events(610)
        self.assertEqual((row["status"], row["exit_code"]), ("failed", 7))
        self.assertEqual(self.events(611), [])
        self.assertEqual(self.delivery_rows(), [("worker-auto", "failed", 1)])
        self.submit.assert_called_once()

    def test_oserror_after_process_starts_is_unknown_and_never_retried(self):
        self.start()
        self.submit.side_effect = _RUN_TASK_QUEUE
        process = MagicMock()
        process.communicate.side_effect = OSError("fixture: failure reading pipe after launch")
        with patch.object(lt.subprocess, "Popen", return_value=process) as launch:
            row, = self.events(610)
            self.assertEqual(row["status"], "unknown")
            self.assertIn("failure reading pipe after launch", row["error"])
            self.assertEqual(self.events(611), [])
            launch.assert_called_once()
        self.assertEqual(self.delivery_rows(), [("worker-auto", "unknown", 1)])

    def test_interruption_during_launch_claim_stays_unknown_and_is_never_retried(self):
        self.start()
        self.submit.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.events(610)
        self.assertEqual(self.events(611), [])
        self.assertEqual(self.delivery_rows(), [("worker-auto", "unknown", 1)])
        self.submit.assert_called_once()

    def test_legacy_timeout_never_becomes_a_prelaunch_retry(self):
        self.start()
        self.submit.side_effect = subprocess.TimeoutExpired(["codex", "queue"], 10)
        row, = self.events(610)
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(self.events(611), [])
        self.assertEqual(self.delivery_rows(), [("worker-auto", "unknown", 1)])
        self.submit.assert_called_once()

    def test_done_archives_without_resubmitting_failed_worker_nudge(self):
        self.start()
        self.submit.side_effect = lt._QueueNotStarted("fixture: executable unavailable")
        self.events(610)
        self.done(615)
        self.assertEqual(self.events(620), [])
        self.assertEqual(self.show(620)["status"], "archived")
        self.submit.assert_called_once()

    def test_retry_keeps_single_worker_nudge_claim_per_tick(self):
        self.start()
        self.register_supervisor()
        self.events(15)
        self.nudge("original-nudge", second=20)
        self.submit.side_effect = lt._QueueNotStarted("fixture: executable unavailable")
        first, = self.events(25)
        self.assertEqual((first["kind"], first["attempt"]), ("worker-nudge", 1))
        self.nudge("competing-nudge", second=26)
        retry, = self.events(30)
        self.assertEqual((retry["kind"], retry["attempt"], retry["receipt"]),
                         ("worker-nudge", 2, first["receipt"]))
        superseded, = self.last_tick["tasks"]["superseded"]
        self.assertEqual(superseded["id"], "competing-nudge")
        self.assertEqual(self.show(30)["nudge_count"], 1)

    def test_retry_defers_for_verified_open_wake_and_skips_stale_worker_turn(self):
        self.start()
        self.submit.side_effect = lt._QueueNotStarted("fixture: executable unavailable")
        self.events(610)
        self.begin_turn(self.worker, "worker-resumed", 615)
        self.signed_command("wakes", (
            "wait-until", "--register", "runner", "--id", "next-wake", "--in", "2h",
            "--task", "fixture", "--resume", "合成检查"), self.worker, "worker-resumed", 616)
        self.finish_turn(self.worker, "worker-resumed", 617)
        self.assertEqual(self.events(620), [])
        self.assertEqual(self.events(1230), [])
        self.assertEqual(self.delivery_rows(), [("worker-auto", "failed", 1)])

    def test_automatic_retry_keeps_newly_registered_supervisor_in_control(self):
        self.start()
        self.submit.side_effect = lt._QueueNotStarted("fixture: executable unavailable")
        self.events(610)
        self.register_supervisor(second=612)
        self.submit.side_effect = self.capture_queue
        stall, = self.events(620)
        self.assertEqual((stall["thread_id"], stall["kind"], stall["attempt"]), (self.supervisor, "monitor-stall", 1))
        self.assertEqual(self.delivery_rows(), [("worker-auto", "failed", 1), ("monitor-stall", "queued", 1)])


if __name__ == "__main__":
    unittest.main()
