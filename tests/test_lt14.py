import os
import unittest
from unittest.mock import patch

from test_tasks import TaskRunnerFixture, lt
import lt_task_records as records
import lt_task_runner as runner


class OwnerDecisionTest(unittest.TestCase):
    def test_mentions_and_fenced_examples_do_not_request_a_decision(self):
        examples = (
            "不需要主人决定。",
            "目前没有需要主人决定的事",
            "真需要主人决定时我会写出来",
            "```text\n需要主人决定：这里只是示例。\n```",
            "~~~\n需要主人决定：这里只是示例。\n~~~~",
        )
        for example in examples:
            with self.subTest(example=example):
                self.assertIsNone(runner._decision_line(example))

    def test_standalone_decision_markers_survive_markdown(self):
        for line in ("需要主人决定: 请选择格式。", "> **需要主人决定：**请选择格式。",
                     "  - **需要主人决定：**请选择格式。"):
            with self.subTest(line=line):
                self.assertIn("请选择格式。", runner._decision_line("进度已记录。\n" + line))


class TaskLT14Test(TaskRunnerFixture, unittest.TestCase):
    def append_command(self, path, session, turn, second, argv):
        output = records.SIGNATURE_PREFIX + self.read(path)["signature"]
        self.event(session, turn, second, "CommandExecution", command=argv, output=output)

    def test_negative_decision_reply_permits_automatic_nudge(self):
        self.start(text="不需要主人决定。\n```\n需要主人决定：例子。\n```")
        self.tick(610)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])
        self.assertEqual(self.incidents("主人决定"), [])

    def test_owner_help_in_negative_or_fenced_report_does_not_notify(self):
        self.start(finish=False)
        self.settings(report_every="1m")
        self.register_supervisor()
        self.tick(15)
        self.tick(72)
        self.assertEqual(len(self.messages), 1)
        target, message = self.messages[0]
        self.assertEqual(target, self.supervisor)
        self.assertTrue(message.startswith("[监工检查"), message)
        self.consume(self.supervisor, "no-owner-help", 73, message, reply=(
            "需不需要主人出面：不需要。\n目前没有需要主人出面的事。\n"
            "```text\n需要主人出面：这里是格式示例。\n```"))
        self.tick(76)
        self.assertEqual(self.incidents("主人出面"), [])

    def test_origin_verifies_new_command_forms_for_every_record_kind(self):
        self.settings(stall_after="1h", report_every="1h")
        self.begin_turn(self.worker, "worker-initial", 0)
        task = self.signed_command("tasks", ("task", "start", "--id", self.task, "--goal", self.goal),
                                   self.worker, "worker-initial", 1, proof="absent")
        start_script = ("$env:PYTHONIOENCODING='utf-8'; $env:LT_HOME='fixture'; $env:PYTHONUTF8='1'; "
                        'python -B "$HOME/.lt/lt.py" task start --id %s --goal "%s"') % (self.task, self.goal)
        self.append_command(task, self.worker, "worker-initial", 1, ["pwsh.exe", "-NoProfile", "-Command", start_script])
        self.finish_turn(self.worker, "worker-initial", 3)
        self.begin_turn(self.supervisor, "supervisor-register", 5)
        registration = self.signed_command("supervisors", ("supervise", "--task", self.task),
                                           self.supervisor, "supervisor-register", 6, proof="absent")
        self.append_command(registration, self.supervisor, "supervisor-register", 6, ["powershell.exe", "-Command",
            f'$env:PYTHONUTF8="1"; python "$env:USERPROFILE/.lt/lt.py" supervise --task {self.task}'])
        self.finish_turn(self.supervisor, "supervisor-register", 7)

        self.begin_turn(self.supervisor, "supervisor-nudge", 10)
        nudge = self.signed_command("nudges", ("nudge", "--task", self.task, "--id", "lt14-nudge", "--message", "继续核对"),
                                    self.supervisor, "supervisor-nudge", 11, proof="absent")
        self.append_command(nudge, self.supervisor, "supervisor-nudge", 11, ["bash", "-lc",
            f"PYTHONUTF8=1 LT_HOME='fixture with spaces' PYTHONIOENCODING=utf-8 "
            f"python3 ~/.lt/lt.py nudge --task {self.task} --id lt14-nudge --message '继续核对'"])
        self.finish_turn(self.supervisor, "supervisor-nudge", 12)

        with patch.object(records, "_runner_account_home", return_value=str(self.root)), \
                patch.object(lt, "__file__", str(self.root / ".lt/lt.py")), \
                patch.dict(os.environ, {"USERPROFILE": str(self.root), "HOME": str(self.root)}):
            result = self.tick(15)["tasks"]
            self.assertEqual({row["kind"] for row in result["registered"]}, {"task", "supervise", "nudge"}, result)
            self.assertEqual(result["rejected"], [], result)
            self.assertEqual(self.messages, [(self.worker, "[监工追问 sample-task] 继续核对")])

            self.begin_turn(self.worker, "worker-done", 20)
            done = self.signed_command("task-done", ("task", "done", "--id", self.task, "--summary", "示例已完成"),
                                       self.worker, "worker-done", 21, proof="absent")
            self.append_command(done, self.worker, "worker-done", 21, ["sh", "-c",
                f'PYTHONIOENCODING="utf-8" python "$HOME/.lt/lt.py" task done --id {self.task} --summary "示例已完成"'])
            self.finish_turn(self.worker, "worker-done", 22)
            result = self.tick(25)["tasks"]
        self.assertEqual([row["kind"] for row in result["registered"]], ["done"], result)
        self.assertEqual(result["rejected"], [], result)

    def test_unsafe_or_unrecognized_shell_forms_remain_rejected(self):
        record = {"id": self.task, "goal": self.goal}
        command = f'lt task start --id {self.task} --goal "{self.goal}"'
        powershell = [
            "$env:FOO='literal'; " + command,
            ("$env:LT_HOME='x'; $env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'; $env:LT_HOME='y'; "
             "$env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'; $env:LT_HOME='z'; " + command),
            command + "; Remove-Item fixture-only.txt",
            command + " | Out-File fixture-only.txt",
            command + " > fixture-only.txt",
            command.replace(self.goal, "$(Get-Location)"),
            f'python "$OTHER/.lt/lt.py" task start --id {self.task} --goal "{self.goal}"',
            f'python "subdir/$HOME/.lt/lt.py" task start --id {self.task} --goal "{self.goal}"',
        ]
        posix = [
            "FOO=literal " + command,
            "PYTHONUTF8=1 PYTHONIOENCODING=utf-8 LT_HOME=x LT_HOME=y " + command,
            command + " && true",
            command + "\ntrue",
            command.replace(self.goal, "$(pwd)"),
            f'python "${{OTHER}}/.lt/lt.py" task start --id {self.task} --goal "{self.goal}"',
        ]
        for shell, scripts in (("pwsh.exe", powershell), ("bash", posix)):
            for script in scripts:
                with self.subTest(shell=shell, script=script):
                    self.assertFalse(records._registration_args([shell, "-c", script], "task", record, self.work, lt))

    def assert_show_rejection(self, record, session=None):
        code, out, err = self.call("task", "show", "--id", self.task, session=session, second=30)
        self.assertNotEqual(code, 0, (out, err))
        text = out + err
        self.assertIn("被拒绝：" + self.read(record)["rejection_reason"], text)
        for expected in ("一条命令", "LT_HOME", "PYTHONIOENCODING", "PYTHONUTF8"):
            self.assertIn(expected, text)

    def test_show_explains_rejected_start(self):
        record = self.start(proof="absent", finish=False)
        script = f'$env:FOO="fixture"; lt task start --id {self.task} --goal "{self.goal}"'
        self.append_command(record, self.worker, "worker-initial", 1, ["pwsh.exe", "-Command", script])
        self.finish_turn(self.worker, "worker-initial", 3)
        self.tick(10)
        self.assert_rejected(record)
        self.assert_show_rejection(record)
        self.assertEqual(self.submit.call_count, 1)
        self.assertIn("[lt 登记未生效 %s]" % self.task, self.messages[0][1])

    def test_show_explains_rejected_supervisor_until_corrected(self):
        self.start()
        turn = "rejected-supervisor"
        self.begin_turn(self.supervisor, turn, 10)
        record = self.signed_command("supervisors", ("supervise", "--task", self.task), self.supervisor,
                                     turn, 11, proof="absent")
        script = f'lt supervise --task {self.task} | Out-File fixture-only.txt'
        self.append_command(record, self.supervisor, turn, 11, ["pwsh.exe", "-Command", script])
        self.finish_turn(self.supervisor, turn, 12)
        self.tick(20)
        self.assert_rejected(record)
        self.assert_show_rejection(record, session=self.supervisor)
        self.register_supervisor(second=40)
        self.tick(45)
        self.assertIn(self.task, self.ok("task", "show", "--id", self.task, session=self.supervisor, second=45))
        self.assertEqual(self.show(45)["supervisor_session"], self.supervisor)
        self.assertEqual(self.submit.call_count, 1)
        self.assertEqual(self.messages[0][0], self.supervisor)
        self.assertIn("[lt 登记未生效 %s]" % self.task, self.messages[0][1])

    def limit_notices(self):
        return [reason for kind, reason in self.incidents("上限") if kind == "task_nudge_limit"]

    def test_limit_waits_for_next_stall_after_second_response(self):
        self.settings(stall_after="1m", owner_quiet="1m", nudge_max=2)
        self.start()
        self.tick(63)
        self.consume(self.worker, "first-auto", 65, self.fixed)
        self.tick(127)
        self.assertEqual(self.messages, [(self.worker, self.fixed)] * 2)
        self.assertEqual(self.limit_notices(), [])
        self.tick(128)
        self.assertEqual(self.limit_notices(), [])
        self.begin_turn(self.worker, "second-auto", 130, self.fixed, trigger="queue")
        self.tick(202)
        self.assertEqual(self.limit_notices(), [])
        self.finish_turn(self.worker, "second-auto", 204, "收到")
        self.tick(205)
        self.tick(263)
        self.assertEqual(self.limit_notices(), [])
        self.tick(264)
        self.assertEqual(len(self.limit_notices()), 1)
        self.assertIn("收到", self.limit_notices()[0])
        self.tick(330)
        self.assertEqual(len(self.limit_notices()), 1)
        self.assertEqual(len(self.messages), 2)

    def test_verified_supervisor_request_over_limit_rejects_and_notifies_once(self):
        self.settings(stall_after="5m", nudge_max=1)
        self.start()
        self.register_supervisor()
        self.tick(15)
        self.nudge("first", second=20)
        self.tick(25)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.limit_notices(), [])
        self.consume(self.worker, "first-nudge-worked", 25, self.messages[0][1], tool=True)
        bad_origin = self.nudge("bad-origin", second=26, proof="other-command")
        self.tick(30)
        self.assert_rejected(bad_origin)
        self.assertEqual(self.limit_notices(), [])
        for name, second in (("over-limit", 32), ("still-over-limit", 39)):
            refused = self.nudge(name, second=second)
            decision, = self.tick(second + 4)["tasks"]["rejected"]
            self.assertEqual(decision["id"], refused.stem)
            self.assertEqual(decision["status"], "rejected")
            self.assertIn("上限", decision["reason"])
            self.assertEqual(self.read(refused)["rejection_reason"], decision["reason"])
            self.assertEqual(len(self.messages), 1)
            self.assertEqual(len(self.limit_notices()), 1)
        if lt.IS_WIN:
            banners = [call.args[1] for call in self.notify.call_args_list if "上限" in call.args[1]["reason"]]
            self.assertEqual([row["kind"] for row in banners], ["task_nudge_limit"])

    def test_done_without_supervisor_archives_and_show_uses_stored_summary(self):
        self.start()
        self.tick(15)
        self.done(20)
        self.tick(25)
        with patch.object(lt, "_runner_open_rollout", side_effect=AssertionError("archived rollout opened")):
            self.tick(625)
            preserved = self.show(625)
            text = self.ok("task", "show", "--id", self.task, second=625)
        self.assertEqual(preserved["status"], "archived")
        self.assertEqual(preserved["summary"], "示例已完成")
        self.assertIn("已归档", text)
        self.assertIn("示例已完成", text)
        self.assertEqual(len(self.incidents("示例已完成")), 1)
        self.submit.assert_not_called()

    def test_done_with_supervisor_archives_after_matching_queue_turn_finishes(self):
        self.start()
        self.register_supervisor()
        self.tick(15)
        self.done(20)
        self.tick(25)
        self.assertEqual(self.show(25)["status"], "done")
        target, message = self.messages[0]
        self.assertEqual(target, self.supervisor)
        self.assertIn("最终汇报", message)
        self.consume(self.supervisor, "composer-copies-queue", 26, message, trigger="composer")
        self.tick(30)
        self.assertEqual(self.show(30)["status"], "done")
        self.begin_turn(self.supervisor, "verified-final", 32, message, trigger="queue")
        self.tick(33)
        self.assertEqual(self.show(33)["status"], "done")
        report = "已完成示例。\n没有卡住。\n无需额外时间。\n需不需要主人出面：不需要。"
        self.finish_turn(self.supervisor, "verified-final", 35, report)
        self.tick(36)
        with patch.object(lt, "_runner_open_rollout", side_effect=AssertionError("archived rollout opened")):
            self.tick(1200)
            preserved = self.show(1200)
            text = self.ok("task", "show", "--id", self.task, second=1200)
        self.assertEqual(preserved["status"], "archived")
        self.assertEqual(preserved["final_report"], report)
        self.assertEqual(lt.parse_ts(preserved["final_report_ended_at"]), self.at(35))
        self.assertIn("已归档", text)
        self.assertIn("没有卡住。", text)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(len(self.incidents("示例已完成")), 1)
