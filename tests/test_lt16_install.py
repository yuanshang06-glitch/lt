import base64
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_tasks import TaskRunnerFixture
import lt


class WindowsRunnerSchedulerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lt-runner-scheduler-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.host = root / "isolated host"
        self.host.mkdir()
        self.python = root / "python.exe"
        self.python.touch()

    def call(self, action):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = lt.main(["runner", "--runner-home", str(self.host), action])
        return code, stdout.getvalue(), stderr.getvalue()

    @staticmethod
    def scheduler_request(execute):
        argv = execute.call_args.args[0]
        script = base64.b64decode(argv[-1]).decode("utf-16le")
        encoded_data = script.split("FromBase64String('", 1)[1].split("')", 1)[0]
        return script, json.loads(base64.b64decode(encoded_data))

    def test_install_prefers_sibling_pythonw_and_falls_back_to_python(self):
        pythonw = self.python.with_name("pythonw.exe")
        with patch.object(lt, "IS_WIN", True), patch.object(sys, "executable", str(self.python)), \
                patch.object(lt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as execute:
            for executable in (self.python, pythonw):
                with self.subTest(executable=executable.name):
                    if executable == pythonw:
                        pythonw.touch()
                    code, stdout, stderr = self.call("install")
                    self.assertEqual(code, 0, stderr)
                    self.assertIn("已登记任务 lt-runner", stdout)
                    script, data = self.scheduler_request(execute)
                    self.assertEqual(data["operation"], "install")
                    self.assertEqual(Path(data["exe"]), executable)
                    self.assertEqual(Path(data["cwd"]), self.host)
                    self.assertEqual(data["args"], subprocess.list2cmdline(lt._runner_command(str(self.host), "tick")[1:]))
                    self.assertIn("New-ScheduledTaskAction -Execute $data.exe", script)

    def test_status_displays_registered_executable_and_preserves_tick_stdout(self):
        registered_executable = r"C:\调度器 Python\pythonw.exe"
        tick = {"at": "fixture", "scanned": 2}
        (self.host / "runner.log").write_text(json.dumps(tick) + "\n", encoding="utf-8")
        result = subprocess.CompletedProcess([], 0, registered_executable + "\r\n", "")
        with patch.object(lt, "IS_WIN", True), patch.object(sys, "executable", str(self.python)), \
                patch.object(lt.subprocess, "run", return_value=result) as execute:
            code, stdout, stderr = self.call("status")
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout), tick)
        self.assertIn(registered_executable, stderr)
        execute.assert_called_once()
        script, data = self.scheduler_request(execute)
        self.assertEqual(data["operation"], "status")
        self.assertNotIn("exe", data)
        self.assertIn("Get-ScheduledTask -TaskPath '\\' -TaskName 'lt-runner'", script)
        self.assertIn("$task.Actions", script)
        self.assertIn("$action.Execute", script)

    def test_missing_or_unavailable_task_does_not_fail_status(self):
        cases = (
            (subprocess.CompletedProcess([], 0, "", ""), "未登记执行程序"),
            (subprocess.CompletedProcess([], 1, "", "access denied"), "access denied"),
            (subprocess.TimeoutExpired(["powershell.exe"], 25), "timed out"),
        )
        with patch.object(lt, "IS_WIN", True):
            for result, expected in cases:
                with self.subTest(expected=expected), patch.object(lt.subprocess, "run", side_effect=[result]):
                    code, stdout, stderr = self.call("status")
                    self.assertEqual(code, 0, stderr)
                    self.assertIn("暂无 tick 记录", stdout)
                    self.assertIn("lt-runner", stderr)
                    self.assertIn(expected, stderr)

    def test_posix_status_does_not_query_windows_scheduler(self):
        with patch.object(lt, "IS_WIN", False), patch.object(lt.subprocess, "run") as execute:
            code, stdout, stderr = self.call("status")
        execute.assert_not_called()
        self.assertEqual(code, 0, stderr)
        self.assertIn("暂无 tick 记录", stdout)
        self.assertEqual(stderr, "")


class WindowlessRunnerTickTest(TaskRunnerFixture, unittest.TestCase):
    def test_tick_without_stdout_or_stderr_processes_task_and_writes_log(self):
        self.start()
        with patch.object(lt, "now", return_value=self.at(610)), \
                patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
            code = lt.main(["runner", "tick"])
        self.assertEqual(code, 0)
        tick = self.read(self.host / "runner.log")
        self.assertEqual(tick["scanned"], 1)
        self.assertEqual(tick["errors"], [])
        self.assertEqual(tick["tasks"]["errors"], [])
        self.assertEqual([row["id"] for row in tick["tasks"]["registered"]], [self.task])
        self.assertEqual(self.messages, [(self.worker, self.fixed)])
