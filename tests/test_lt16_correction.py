import json
import os
import subprocess
import unittest
from unittest.mock import patch

from test_tasks import TaskRunnerFixture
import lt
import lt_task_records as records


class RegistrationCorrectionTest(TaskRunnerFixture, unittest.TestCase):
    extra = "$ProgressPreference = 'SilentlyContinue'; "
    message = (
        "[lt 登记未生效 %s] 你刚才那条 lt %s 命令里多了 lt 不认的语句，登记没有生效。"
        "请把 lt 命令单独再运行一次，前面最多加 $env:LT_HOME 这类赋值，不要加别的语句，参数不变。"
    )

    def shell(self, line):
        return ["pwsh.exe", "-NoProfile", "-Command", line]

    def bad_task(self, ident, second, session=None, make_command=None):
        session = session or self.worker
        args = ("task", "start", "--id", ident, "--goal", self.goal)
        out = self.ok(*args, second=second, session=session)
        line = 'python "%s" task start --id "%s" --goal "%s"' % (lt.__file__, ident, self.goal)
        command = self.shell(self.extra + line) if make_command is None else make_command(line, out)
        self.event(session, ident, second, "CommandExecution", command=command, output=out)
        return self.work / ".lt" / "tasks" / (ident + ".json")

    def edit_last_call(self, session, *, payload_fields=None, item_fields=None):
        rollout = self.rollout(session)
        lines = rollout.read_text(encoding="utf-8").splitlines()
        last = json.loads(lines[-1])
        last["payload"].update(payload_fields or {})
        last["payload"]["item"].update(item_fields or {})
        lines[-1] = json.dumps(last, ensure_ascii=False)
        rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_task_correction_is_fixed_once_and_can_reregister_exact_same_id(self):
        old = self.bad_task(self.task, 1)
        self.tick(5)
        self.assert_rejected(old)
        expected = [(self.worker, self.message % (self.task, "task start"))]
        self.assertEqual(self.messages, expected)
        self.assertNotIn(self.goal, self.messages[0][1])
        mirror = old.read_bytes()
        # A repeated scan and a reserialized copy of the same signed request do not resend.
        self.tick(6)
        self.write(old, self.read(old))
        self.tick(7)
        self.assertEqual(self.messages, expected)
        old.write_bytes(mirror)
        for session, goal in ((self.supervisor, self.goal), (self.worker, "改动过的目标")):
            with self.subTest(session=session, goal=goal):
                self.assertNotEqual(self.call("task", "start", "--id", self.task, "--goal", goal,
                                              session=session, second=8)[0], 0)
        args = ("task", "start", "--id", self.task, "--goal", self.goal)
        out = self.ok(*args, second=10)
        self.assertNotEqual(self.call(*args, second=11)[0], 0)
        self.event(self.worker, "corrected", 10, "CommandExecution", command=["lt", *args], output=out)
        result = self.tick(12)["tasks"]
        self.assertEqual([row["id"] for row in result["registered"]], [self.task])
        self.assertEqual(self.show(12)["status"], "active")
        self.assertEqual(old.read_bytes(), mirror)
        self.assertNotEqual(self.call(*args, second=13)[0], 0)
        self.assertEqual(self.messages, expected)

    def test_supervise_correction_goes_to_initiating_supervisor_only(self):
        self.start()
        args = ("supervise", "--task", self.task)
        out = self.ok(*args, session=self.supervisor, second=10)
        self.event(self.supervisor, "bad-supervise", 10, "CommandExecution", output=out,
                   command=self.shell("lt supervise --task=%s; Write-Host 'completed'" % self.task))
        self.tick(14)
        expected = [(self.supervisor, self.message % (self.task, "supervise"))]
        self.assertEqual(self.messages, expected)
        self.register_supervisor(second=15)
        self.tick(19)
        self.assertEqual(self.show(19)["supervisor_session"], self.supervisor)
        self.assertEqual(self.messages, expected)
        out = self.ok(*args, session=self.other, second=20)
        self.event(self.other, "second-supervise", 20, "CommandExecution", output=out,
                   command=self.shell(self.extra + "lt supervise --task=%s" % self.task))
        result = self.tick(24)["tasks"]
        self.assertIn("只能登记一个", result["rejected"][0]["reason"])
        self.assertEqual(self.messages, expected)

    def test_only_three_corrections_in_rolling_day_across_workspaces(self):
        for no in range(2):
            self.bad_task("original-%d" % no, 1)
        self.tick(5)
        self.assertEqual(len(self.messages), 2)
        self.work = self.root / "work-two"
        self.work.mkdir()
        os.chdir(self.work)
        self.codex_home = self.root / "codex-two"
        self.logs = self.codex_home / "sessions/2026/01/02"
        self.logs.mkdir(parents=True)
        config = self.read(self.config_path)
        config["templates"]["two"] = dict(config["templates"]["default"], codex_home=str(self.codex_home))
        self.write(self.config_path, config)
        self.ok("runner", "add", str(self.work), "--deliver", "queue", "--tasks", "--resume-cmd", "two")
        self.reset_rollout(self.worker)
        self.reset_rollout(self.other)
        self.bad_task("third", 10)
        self.bad_task("fourth", 11)
        self.bad_task("other-session", 12, session=self.other)
        result = json.loads(self.ok("runner", "tick", second=16))
        self.assertEqual(result["scanned"], 2)
        self.assertEqual(result["tasks"]["errors"], [])
        self.assertEqual(self.messages[2:], [
            (self.worker, self.message % ("third", "task start")),
            (self.other, self.message % ("other-session", "task start")),
        ])
        self.bad_task("after-boundary", 86402)
        result = json.loads(self.ok("runner", "tick", second=86405))
        self.assertEqual(result["tasks"]["errors"], [])
        self.assertEqual(self.messages[-1], (self.worker, self.message % ("after-boundary", "task start")))

    def test_signature_and_invocation_need_to_be_in_same_completed_call(self):
        old = self.bad_task(self.task, 1, make_command=lambda _, __: self.shell("Write-Host 'other command'"))
        self.event(self.worker, "different-call", 1, "CommandExecution", output="different output",
                   command=self.shell(self.extra + 'lt task start --id %s --goal "%s"' % (self.task, self.goal)))
        self.tick(5)
        self.assert_rejected(old)
        self.assertEqual(self.submit.call_count, 0)

    def test_posix_multistatement_registration_stays_rejected_and_gets_correction(self):
        def make_command(line, _):
            return ["bash", "-lc", 'export FOO=fixture\nlt task start --id %s --goal "%s"' %
                    (self.task, self.goal)]

        old = self.bad_task(self.task, 1, make_command=make_command)
        self.tick(5)
        self.assert_rejected(old)
        self.assertEqual(self.messages, [(self.worker, self.message % (self.task, "task start"))])

    def test_simple_goal_variable_can_trigger_correction_but_cannot_register(self):
        examples = (
            ("ps-plain", self.worker, ["pwsh", "-Command",
                                       'lt task start --id ps-plain --goal $goal']),
            ("ps-quoted", self.worker, ["pwsh", "-Command",
                                        'lt task start --id ps-quoted --goal="$env:GOAL"']),
            ("sh-plain", self.other, ["sh", "-c", "lt task start --id sh-plain --goal=${goal}"]),
            ("sh-quoted", self.other, ["bash", "-lc",
                                       'lt task start --id sh-quoted --goal "$goal"']),
        )
        paths = [self.bad_task(ident, second, session=session, make_command=lambda _, __, argv=command: argv)
                 for second, (ident, session, command) in enumerate(examples, 1)]
        result = self.tick(10)["tasks"]
        self.assertEqual(result["registered"], [])
        for path in paths:
            self.assert_rejected(path)
        self.assertEqual(self.messages, [(session, self.message % (ident, "task start"))
                                         for ident, session, _ in examples])

    def test_variable_id_quoted_decoys_and_complex_goal_expressions_never_get_correction(self):
        scripts = {
            "variable-id": self.shell('$id="variable-id"; lt task start --id "$id" --goal "$goal"'),
            "goal-decoy": self.shell("""Write-Host 'prefix; lt task start --id goal-decoy --goal "$goal"; suffix'"""),
            "ps-expression": self.shell('lt task start --id ps-expression --goal "$(Write-Output sample)"'),
            "sh-expression": ["sh", "-c", 'lt task start --id sh-expression --goal "$(printf sample)"'],
            "shell-doc": ["bash", "-lc", "cat <<'END'\nlt task start --id shell-doc --goal $goal\nEND"],
        }
        paths = [self.bad_task(ident, second, make_command=lambda _, __, argv=command: argv)
                 for second, (ident, command) in enumerate(scripts.items(), 1)]
        result = self.tick(10)["tasks"]
        self.assertEqual(result["registered"], [])
        for path in paths:
            self.assert_rejected(path)
        self.assertEqual(self.submit.call_count, 0)

    def test_quoted_comments_wrong_command_id_or_signature_are_not_attribution(self):
        scripts = {
            "quoted": lambda line, out: self.shell("Write-Host 'prefix; " + line + "; suffix'"),
            "commented": lambda line, out: self.shell("# " + line + "\nWrite-Host 'ignored'"),
            "command-string": lambda line, out: self.extra + line,
            "wrong-id": lambda line, out: self.shell(self.extra + line.replace('"wrong-id"', '"different-id"')),
            "printed-signature": lambda line, out: self.shell("Write-Host '%s'; %s" % (out.splitlines()[-1], line)),
            "nested": lambda line, out: self.shell("Write-Host { 'a'; " + line + "; 'b' }"),
            "other-location": lambda line, out: self.shell('Set-Location "%s"; %s' % (self.root, line)),
        }
        paths = [self.bad_task(ident, second, make_command=command)
                 for second, (ident, command) in enumerate(scripts.items(), 1)]
        self.tick(15)
        for path in paths:
            self.assert_rejected(path)
        self.assertEqual(self.submit.call_count, 0)

    def test_wrong_exit_time_directory_thread_or_identity_prevents_correction(self):
        changes = {
            "exit-code": ({}, {"exit_code": 1}),
            "directory": ({}, {"cwd": self.root.as_uri()}),
            "timestamp": ({"started_at_ms": 0, "completed_at_ms": 1}, {}),
            "thread": ({"thread_id": self.other}, {}),
            "identity": ({"turn_id": ""}, {}),
        }
        paths = []
        for second, (ident, (payload_fields, item_fields)) in enumerate(changes.items(), 1):
            paths.append(self.bad_task(ident, second))
            self.edit_last_call(self.worker, payload_fields=payload_fields, item_fields=item_fields)
        paths.append(self.bad_task("invalid-signature", 6))
        self.write(paths[-1], dict(self.read(paths[-1]), goal="修改已签名目标"))
        self.tick(15)
        for path in paths:
            self.assert_rejected(path)
        self.assertEqual(self.submit.call_count, 0)

    def test_task_done_nudge_and_completed_supervise_never_get_correction(self):
        self.start()
        self.register_supervisor()
        records = (
            (self.worker, "bad-done", 20, ("task", "done", "--id", self.task, "--summary", "私有完成摘要")),
            (self.supervisor, "bad-nudge", 21, ("nudge", "--task", self.task, "--id", "bad-nudge",
                                                "--message", "私有追问文本")),
        )
        for session, turn, second, args in records:
            out = self.ok(*args, session=session, second=second)
            line = "lt " + " ".join('"%s"' % arg if "私有" in arg else arg for arg in args)
            self.event(session, turn, second, "CommandExecution", output=out,
                       command=self.shell(self.extra + line))
        result = self.tick(25)["tasks"]
        self.assertEqual({row["kind"] for row in result["rejected"]}, {"done", "nudge"})
        self.assertEqual(self.submit.call_count, 0)
        self.done(30)
        self.tick(35)
        self.messages.clear()
        out = self.ok("supervise", "--task", self.task, second=40, session=self.other)
        self.event(self.other, "after-done", 40, "CommandExecution", output=out,
                   command=self.shell(self.extra + "lt supervise --task " + self.task))
        result = self.tick(45)["tasks"]
        self.assertEqual(result["rejected"][0]["reason"], "任务已完成")
        self.assertEqual(self.messages, [])

    def test_unknown_queue_result_never_retries_same_correction(self):
        self.bad_task(self.task, 1)
        self.submit.side_effect = subprocess.TimeoutExpired(["codex", "queue"], 10)
        result = self.tick(5)["tasks"]
        self.assertEqual(result["queued"][0]["status"], "unknown")
        self.submit.side_effect = self.capture_queue
        self.tick(6)
        self.assertEqual(self.submit.call_count, 1)

    def test_existing_rejected_record_is_not_replayed_after_runner_upgrade(self):
        old = self.bad_task(self.task, 1)
        with patch.object(records, "_attributable_registration", return_value=False):
            self.tick(5)
        self.assert_rejected(old)
        self.assertEqual(self.tick(6)["tasks"]["queued"], [])
        self.assertEqual(self.submit.call_count, 0)


if __name__ == "__main__":
    unittest.main()
