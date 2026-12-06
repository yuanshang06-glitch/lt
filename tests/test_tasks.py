import copy
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
import datetime as dt
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
import lt  # noqa: E402


# Shape taken from the LT-12 S7 pilot. All values in the fixture and tests are synthetic.
ROLLOUT = {
    row["payload"].get("item", row["payload"]).get("type", row["type"]): row
    for row in (json.loads(line) for line in
                (TESTS / "fixtures/task-rollout.jsonl").read_text(encoding="utf-8").splitlines())
}


class TaskRunnerFixture:
    worker = "10000000-0000-4000-8000-000000000001"
    supervisor = "10000000-0000-4000-8000-000000000002"
    other = "10000000-0000-4000-8000-000000000003"
    task = "sample-task"
    goal = "整理测试用笔记"
    origin = dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc)
    fixed = (
        "[自动追问 sample-task] 上一轮结束时没有登记唤醒，也没有写完成。按 AGENTS.md 规则继续："
        "能做的直接做；要等外部的事就登记唤醒；真需要主人决定，就写\"需要主人决定：<问题>\""
        "再结束本轮。全部做完就运行 lt task done。"
    )

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lt-task-tests-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.work = self.root / "work"
        self.host = self.root / "host"
        self.codex_home = self.root / "codex"
        self.logs = self.codex_home / "sessions/2026/01/02"
        self.work.mkdir()
        self.host.mkdir()
        self.logs.mkdir(parents=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.work)
        self.queue = self.root / ("codex.exe" if lt.IS_WIN else "codex")
        self.messages = []
        self.notify = Mock(side_effect=self.capture_notification)
        self.isolate(patch.dict(os.environ, {
            "LT_HOME": str(self.host), "LT_HOME_REQUIRED": "1", "CODEX_HOME": str(self.codex_home),
            "CODEX_THREAD_ID": self.worker, "LT_RECEIPTS": str(self.work / ".lt/receipts"),
            "HOME": str(self.root), "USERPROFILE": str(self.root),
        }, clear=True))
        self.isolate(patch.object(lt, "_runner_launch", self.notify))
        self.isolate(patch.object(lt, "_runner_install", side_effect=AssertionError("scheduler forbidden")))
        self.isolate(patch.object(lt, "_windows_wake_task", side_effect=AssertionError("scheduler forbidden")))
        self.submit = self.isolate(patch.object(lt, "_runner_task_queue_process", side_effect=self.capture_queue))
        self.config_path = self.host / "runner.json"
        self.write(self.config_path, {
            "templates": {"default": {
                "mode": "queue", "prefix": [str(self.queue), "queue"], "codex_home": str(self.codex_home),
            }},
            "workspaces": {},
        })
        out = self.ok("runner", "add", str(self.work), "--deliver", "queue", "--tasks")
        self.assertIs(json.loads(out)[str(self.work)]["tasks"], True)
        for session in (self.worker, self.supervisor, self.other):
            self.reset_rollout(session)

    def isolate(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def capture_queue(self, argv, **options):
        self.assertEqual(argv[:2], [str(self.queue), "queue"], argv)
        self.assertEqual(argv[2], "--thread", argv)
        self.assertIn(argv[3], (self.worker, self.supervisor, self.other))
        self.assertEqual(len(argv), 5, argv)
        self.assertTrue(argv[4].startswith("--message="), argv)
        self.assertEqual(Path(options["cwd"]), self.work)
        self.assertEqual(Path(options["env"]["CODEX_HOME"]), self.codex_home)
        self.assertIs(options["shell"], False)
        self.messages.append((argv[3], argv[4].split("=", 1)[1]))
        return subprocess.CompletedProcess(argv, 0, b"Queued synthetic message", b"")

    def capture_notification(self, home, packet, action="_deliver"):
        self.assertEqual(Path(home), self.host)
        self.assertEqual(action, "_notify")

    @staticmethod
    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def at(cls, second):
        return cls.origin + dt.timedelta(seconds=second)

    def call(self, *args, session=None, second=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err, \
                patch.dict(os.environ, {"CODEX_THREAD_ID": session or self.worker}), \
                patch.object(lt, "now", return_value=self.at(second)):
            try:
                code = lt.main(list(args))
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args, **options):
        code, out, err = self.call(*args, **options)
        self.assertEqual(code, 0, (args, code, out, err))
        return out

    def settings(self, **options):
        config = self.read(self.config_path)
        config["workspaces"][str(self.work)].update(options)
        self.write(self.config_path, config)

    def tick(self, second):
        summary = json.loads(self.ok("runner", "tick", second=second))
        self.assertEqual(summary["scanned"], 1)
        self.last_tick = summary
        return summary

    def show(self, second):
        return json.loads(self.ok("task", "show", "--id", self.task, "--json", second=second))

    def rollout(self, session):
        return self.logs / ("rollout-fixture-%s.jsonl" % session)

    def reset_rollout(self, session, **meta):
        header = copy.deepcopy(ROLLOUT["session_meta"])
        header["payload"].update(id=session, cwd=str(self.work))
        header["payload"].update(meta)
        self.rollout(session).write_text(json.dumps(header) + "\n", encoding="utf-8")

    def event(self, session, turn, second, kind, text="", trigger="composer", command=None, output=""):
        row = copy.deepcopy(ROLLOUT[kind])
        row["timestamp"] = lt.iso(self.at(second))
        stamp = int(self.at(second).timestamp())
        stamp_ms = int(self.at(second).timestamp() * 1000)
        payload = row["payload"]
        payload["turn_id"] = turn
        if kind == "task_started":
            payload.update(root_turn_id=turn, started_at=stamp)
            payload["turn_attribution"]["turn_trigger"] = trigger
        elif kind == "task_complete":
            payload.update(root_turn_id=turn, last_agent_message=text, started_at=stamp - 1, completed_at=stamp)
        else:
            payload.update(thread_id=session, started_at_ms=stamp_ms, completed_at_ms=stamp_ms)
            item = payload["item"]
            item["id"] = "%s-%s-%s" % (turn, kind, second)
            if kind == "CommandExecution":
                item.update(cwd=self.work.as_uri(), aggregated_output=output)
                if command is not None:
                    item["command"] = command
            else:
                item["content"][0]["text"] = text
        with self.rollout(session).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def begin_turn(self, session, turn, second, text="合成消息", trigger="composer"):
        self.event(session, turn, second, "task_started", trigger=trigger)
        self.event(session, turn, second, "UserMessage", text=text)

    def finish_turn(self, session, turn, second, text="合成进度"):
        self.event(session, turn, second, "AgentMessage", text=text)
        self.event(session, turn, second, "task_complete", text=text)

    def signed_command(self, folder, args, session, turn, second, proof="direct"):
        directory = self.work / ".lt" / folder
        before = set(directory.glob("*.json"))
        out = self.ok(*args, session=session, second=second)
        created = set(directory.glob("*.json")) - before
        self.assertEqual(len(created), 1, (folder, out))
        path = created.pop()
        if folder == "wakes":
            self.assertIn("lt-wake-sig/2", out)
        else:
            self.assertEqual(self.read(path)["signature_version"], "lt-task-sig/1")
            self.assertIn("lt-task-sig/1", out)
        if proof == "other-command":
            argv = ["lt", "--version"]
        elif proof == "desktop":
            script = '$env:LT_HOME="fixture-host"\npython -B "%s" %s' % (
                lt.__file__, " ".join('"%s"' % part if " " in part else part for part in args))
            argv = ["pwsh.exe", "-NoProfile", "-Command", script]
        elif proof == "elsewhere":
            session = self.other
            argv = ["lt", *args]
        else:
            argv = ["lt", *args]
        if proof == "agent-message":
            self.event(session, turn, second, "AgentMessage", text=out)
        elif proof != "absent":
            self.event(session, turn, second, "CommandExecution", command=argv, output=out)
        return path

    def start(self, proof="direct", finish=True, text="第一步已记录"):
        self.begin_turn(self.worker, "worker-initial", 0)
        record = self.signed_command("tasks", ("task", "start", "--id", self.task, "--goal", self.goal),
                                     self.worker, "worker-initial", 1, proof)
        if finish:
            self.finish_turn(self.worker, "worker-initial", 3, text)
        return record

    def register_supervisor(self, session=None, second=10, turn="supervisor-registration"):
        session = session or self.supervisor
        self.begin_turn(session, turn, second)
        path = self.signed_command("supervisors", ("supervise", "--task", self.task), session, turn, second + 1)
        self.finish_turn(session, turn, second + 2)
        return path

    def nudge(self, ident, session=None, second=20, proof="direct", message="请核对示例笔记。"):
        session = session or self.supervisor
        self.begin_turn(session, ident, second)
        path = self.signed_command("nudges", (
            "nudge", "--task", self.task, "--id", ident, "--message", message),
            session, ident, second + 1, proof)
        self.finish_turn(session, ident, second + 2)
        return path

    def done(self, second):
        self.begin_turn(self.worker, "worker-done", second)
        path = self.signed_command("task-done", ("task", "done", "--id", self.task, "--summary", "示例已完成"),
                                   self.worker, "worker-done", second + 1)
        self.finish_turn(self.worker, "worker-done", second + 2)
        return path

    def consume(self, session, turn, second, text, tool=False, reply="合成回复", trigger="queue"):
        self.begin_turn(session, turn, second, text, trigger)
        if tool:
            self.event(session, turn, second + 1, "CommandExecution", output="合成工具输出")
        self.finish_turn(session, turn, second + 2, reply)

    def incidents(self, reason):
        path = self.host / "runner-incidents.sqlite3"
        if not path.exists():
            return []
        with closing(sqlite3.connect(path)) as db:
            return db.execute("SELECT kind,reason FROM incidents WHERE instr(reason, ?) > 0", (reason,)).fetchall()

    def assert_rejected(self, record, mirrored=True, notified=True):
        rejected = self.last_tick["tasks"]["rejected"]
        decisions = [row for row in rejected if row["id"] == record.stem]
        self.assertEqual(len(decisions), 1, self.last_tick)
        decision = decisions[0]
        self.assertEqual(decision["status"], "rejected", decision)
        self.assertTrue(decision["reason"], decision)
        if mirrored:
            local = self.read(record)
            self.assertEqual(local.get("status"), "rejected")
            self.assertEqual(local.get("rejection_reason"), decision["reason"])
        if notified:
            self.assertIn(("rejected", decision["reason"]), self.incidents(decision["reason"]))
        with closing(sqlite3.connect(self.host / "runner-tasks.sqlite3")) as db:
            self.assertIn(("rejected", decision["reason"]), db.execute(
                "SELECT status, reason FROM task_records WHERE id=?", (record.stem,)).fetchall())
        if lt.IS_WIN and notified:
            launches = [call.args[1] for call in self.notify.call_args_list]
            self.assertTrue(any(row["id"] == record.stem and row["kind"] == "rejected" for row in launches))


class TaskRunnerTest(TaskRunnerFixture, unittest.TestCase):
    def test_tasks_require_owner_opt_in(self):
        self.ok("runner", "remove", str(self.work))
        self.ok("runner", "add", str(self.work), "--deliver", "queue")
        code, out, err = self.call("task", "start", "--id", self.task, "--goal", self.goal)
        self.assertNotEqual(code, 0, out)
        self.assertIn("runner add", err)
        self.assertIn("--tasks", err)
        self.assertFalse((self.work / ".lt/tasks").exists())
        self.submit.assert_not_called()

    def test_task_record_with_no_rollout_output_is_rejected(self):
        record = self.start(proof="absent")
        self.tick(610)
        self.assert_rejected(record)
        self.submit.assert_not_called()

    def test_task_record_with_edited_goal_is_rejected(self):
        record = self.start()
        self.write(record, dict(self.read(record), goal="一个不同的合成目标"))
        self.tick(610)
        self.assert_rejected(record)
        self.submit.assert_not_called()

    def test_task_signature_from_another_command_is_rejected(self):
        record = self.start(proof="other-command")
        self.tick(610)
        self.assert_rejected(record)
        self.submit.assert_not_called()

    def test_task_signature_from_assistant_message_is_rejected(self):
        record = self.start(proof="agent-message")
        self.tick(610)
        self.assert_rejected(record)
        self.submit.assert_not_called()

    def test_task_origin_rejects_duplicate_rollouts(self):
        record = self.start()
        alias = self.logs / ("rollout-duplicate-fixture-%s.jsonl" % self.worker)
        alias.write_bytes(self.rollout(self.worker).read_bytes())
        self.tick(610)
        self.assert_rejected(record)
        self.submit.assert_not_called()

    def test_task_origin_requires_matching_rollout_header(self):
        record = self.start()
        path = self.rollout(self.worker)
        header, remaining = path.read_text(encoding="utf-8").split("\n", 1)
        original = record.read_bytes()
        for field, wrong in (("id", self.other), ("cwd", str(self.root))):
            with self.subTest(field=field):
                row = json.loads(header)
                row["payload"][field] = wrong
                path.write_text(json.dumps(row) + "\n" + remaining, encoding="utf-8")
                record.write_bytes(original)
                self.tick(610)
                self.assert_rejected(record)
        self.submit.assert_not_called()

    def test_hardlinked_task_record_is_rejected_without_touching_target(self):
        source = self.start()
        target = self.root / "synthetic-protected.json"
        source.replace(target)
        original = target.read_bytes()
        os.link(target, source)
        self.tick(610)
        self.assert_rejected(source, mirrored=False)
        self.assertEqual(target.read_bytes(), original)
        self.submit.assert_not_called()

    def test_declared_task_can_stall_through_desktop_command(self):
        self.start(proof="desktop")
        self.tick(610)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])

    def test_no_nudge_until_latest_turn_ends(self):
        self.start(finish=False)
        self.tick(610)
        self.submit.assert_not_called()
        self.finish_turn(self.worker, "worker-initial", 611)
        self.begin_turn(self.worker, "worker-active", 612, trigger="queue")
        self.tick(1220)
        self.submit.assert_not_called()

    def test_no_nudge_before_stall_after_boundary(self):
        self.start()
        self.tick(602)
        self.submit.assert_not_called()
        self.tick(603)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])
        self.tick(604)
        self.assertEqual(len(self.messages), 1)

    def test_active_wake_states_each_prevent_nudge(self):
        self.start(finish=False)
        wake = self.signed_command("wakes", (
            "wait-until", "--register", "runner", "--id", "sample-wake", "--in", "2h",
            "--task", "fixture", "--resume", "合成检查"), self.worker, "worker-initial", 2)
        self.finish_turn(self.worker, "worker-initial", 3)
        original = self.read(wake)
        for second, status in enumerate(("pending", "queued", "queuing"), 610):
            with self.subTest(status=status):
                self.write(wake, dict(original, status=status, queued_at=lt.iso(self.at(600)),
                                      queue_started_at=lt.iso(self.at(600))))
                self.tick(second)
                self.submit.assert_not_called()
        wake.unlink()
        self.tick(620)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])

    def test_recent_owner_message_suppresses_nudge_but_queue_message_does_not(self):
        self.settings(owner_quiet="20m")
        self.start()
        self.consume(self.worker, "worker-owner", 20, "主人发的合成消息", trigger="composer")
        self.tick(630)
        self.submit.assert_not_called()
        self.consume(self.worker, "worker-queue", 1000, "queue 投递的合成消息")
        self.tick(1603)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])

    def test_decision_request_notifies_once_per_turn(self):
        question = "需要主人决定：示例使用哪种格式？"
        self.start(text=question)
        self.tick(610)
        self.tick(611)
        self.assertEqual(len(self.incidents(question)), 1)
        self.submit.assert_not_called()
        self.consume(self.worker, "second-decision", 620, "合成提醒", reply=question)
        self.tick(1230)
        self.tick(1231)
        self.assertEqual(len(self.incidents(question)), 2)
        self.submit.assert_not_called()

    def test_nudge_budget_combines_automatic_and_supervisor_and_ignores_workspace_count(self):
        self.settings(nudge_max=2)
        task = self.start()
        self.tick(610)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])
        self.consume(self.worker, "first-nudge-worked", 611, self.fixed, tool=True)
        self.register_supervisor(second=620)
        self.tick(625)
        approved = self.nudge("allowed-nudge", second=630)
        self.tick(635)
        self.assertEqual(self.messages, [(self.worker, self.fixed),
                                        (self.worker, "[监工追问 sample-task] 请核对示例笔记。")])
        self.assertNotEqual(self.read(approved).get("status"), "rejected")
        self.consume(self.worker, "second-nudge-worked", 640, self.messages[-1][1], tool=True)
        self.assertEqual(self.show(650)["nudge_count"], 2)
        self.write(task, dict(self.read(task), nudge_count=0))
        refused = self.nudge("extra-nudge", second=660)
        self.tick(665)
        self.assert_rejected(refused, notified=False)
        self.assertEqual(self.show(666)["nudge_count"], 2)
        self.assertEqual(len(self.messages), 2)
        notices = self.incidents("上限")
        self.assertTrue(any(self.task in why and self.goal in why for _, why in notices), notices)

    def test_queue_timeout_does_not_resend_the_same_automatic_nudge(self):
        self.start()
        self.submit.side_effect = subprocess.TimeoutExpired([str(self.queue), "queue"], 10)
        action, = self.tick(610)["tasks"]["queued"]
        self.assertEqual(action["status"], "unknown", action)
        self.assertTrue(self.incidents("timed out"))
        self.submit.side_effect = self.capture_queue
        self.tick(611)
        self.tick(2400)
        self.submit.assert_called_once()
        self.assertEqual(self.show(2400)["nudge_count"], 1)

    def test_two_completed_nudges_without_tool_calls_hit_limit(self):
        self.start()
        self.tick(610)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])
        self.consume(self.worker, "no-tools-one", 620, self.fixed)
        self.tick(640)
        self.assertEqual(len(self.messages), 1)
        self.tick(1230)
        self.assertEqual(self.messages, [(self.worker, self.fixed)] * 2)
        self.consume(self.worker, "no-tools-two", 1240, self.fixed)
        self.tick(1250)
        self.tick(1850)
        self.tick(2500)
        self.assertEqual(self.messages, [(self.worker, self.fixed)] * 2)
        self.assertEqual(self.show(2500)["nudge_count"], 2)
        notices = self.incidents("上限")
        self.assertEqual(len(notices), 1)
        self.assertIn(self.goal, notices[0][1])

    def test_worker_tool_call_resets_consecutive_no_progress(self):
        self.settings(stall_after="1m", owner_quiet="1m")
        self.start()
        self.tick(65)
        self.consume(self.worker, "no-tools-first", 70, self.fixed)
        self.tick(133)
        self.consume(self.worker, "with-tool", 140, self.fixed, tool=True)
        self.tick(203)
        self.consume(self.worker, "no-tools-after-tool", 210, self.fixed)
        self.tick(273)
        self.assertEqual(self.messages, [(self.worker, self.fixed)] * 4)
        self.assertEqual(self.incidents("上限"), [])

    def test_second_supervisor_is_rejected(self):
        self.start()
        self.register_supervisor()
        self.tick(15)
        self.assertEqual(self.show(15)["supervisor_session"], self.supervisor)
        later = self.register_supervisor(session=self.other, second=20, turn="second-supervisor")
        self.tick(25)
        self.assert_rejected(later)
        self.assertEqual(self.show(25)["supervisor_session"], self.supervisor)
        self.submit.assert_not_called()

    def test_same_tick_supervisor_registration_uses_verified_time_before_filename(self):
        self.start()
        ids = [lt.uuid.UUID("ffffffff-0000-4000-8000-000000000001"),
               lt.uuid.UUID("00000000-0000-4000-8000-000000000002")]
        with patch.object(lt.uuid, "uuid4", side_effect=ids):
            first = self.register_supervisor(second=10)
            later = self.register_supervisor(session=self.other, second=20, turn="later-supervisor")
        self.assertGreater(first.name, later.name)
        decisions = self.tick(25)["tasks"]
        self.assertEqual([row["id"] for row in decisions["registered"] if row["kind"] == "supervise"],
                         [first.stem], decisions)
        self.assert_rejected(later)
        self.assertEqual(self.show(25)["supervisor_session"], self.supervisor)
        self.submit.assert_not_called()

    def test_supervisor_nudge_without_own_rollout_output_is_rejected(self):
        self.start()
        self.register_supervisor()
        self.tick(15)
        refused = self.nudge("missing-proof", proof="elsewhere")
        self.tick(25)
        self.assert_rejected(refused)
        self.submit.assert_not_called()

    def test_nudge_from_unregistered_session_is_rejected(self):
        self.start()
        self.register_supervisor()
        self.tick(15)
        refused = self.nudge("wrong-supervisor", session=self.other)
        self.tick(25)
        self.assert_rejected(refused)
        self.submit.assert_not_called()

    def test_nudge_with_edited_message_is_rejected(self):
        self.start()
        self.register_supervisor()
        self.tick(15)
        refused = self.nudge("changed-message")
        self.write(refused, dict(self.read(refused), message="不同的合成消息"))
        self.tick(25)
        self.assert_rejected(refused)
        self.submit.assert_not_called()

    def test_supervisor_nudge_id_is_persistent_after_repeated_submission(self):
        self.start()
        self.register_supervisor()
        self.tick(15)
        approved = self.nudge("repeat-nudge")
        initial = self.read(approved)
        self.tick(25)
        self.assertEqual(self.messages, [(self.worker, "[监工追问 sample-task] 请核对示例笔记。")])
        self.write(approved, initial)
        self.tick(26)
        self.assert_rejected(approved)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.show(26)["nudge_count"], 1)

    def test_nudge_length_boundary_and_oversize_record(self):
        self.start()
        self.register_supervisor()
        self.tick(15)
        accepted = "字" * 2000
        self.nudge("maximum-length", message=accepted)
        self.tick(25)
        self.assertEqual(self.messages, [(self.worker, "[监工追问 sample-task] " + accepted)])
        code, out, err = self.call("nudge", "--task", self.task, "--id", "overlong-cli",
                                   "--message", accepted + "字", session=self.supervisor, second=26)
        self.assertNotEqual(code, 0, out)
        self.assertIn("2000", err)
        self.assertFalse((self.work / ".lt/nudges/overlong-cli.json").exists())
        refused = self.nudge("overlong-record", second=30)
        self.write(refused, dict(self.read(refused), message=accepted + "字"))
        self.tick(35)
        self.assert_rejected(refused)
        self.assertEqual(len(self.messages), 1)

    def test_stalled_worker_only_enqueues_supervisor_event(self):
        self.start()
        self.register_supervisor()
        self.tick(15)
        self.tick(610)
        self.tick(611)
        self.assertEqual(len(self.messages), 1)
        target, message = self.messages[0]
        self.assertEqual(target, self.supervisor)
        self.assertTrue(message.startswith("[监工事件 sample-task]"), message)
        self.assertIn("停下", message)
        self.assertEqual(self.show(611)["nudge_count"], 0)

    def test_periodic_reports_follow_workspace_interval_without_notification(self):
        self.settings(report_every="5m")
        self.start(finish=False)
        self.register_supervisor()
        self.tick(15)
        self.tick(299)
        self.submit.assert_not_called()
        self.tick(321)
        self.assertEqual(len(self.messages), 1)
        target, message = self.messages[0]
        self.assertEqual(target, self.supervisor)
        self.assertTrue(message.startswith("[监工检查 sample-task]"), message)
        for token in ("lt task show --id sample-task", "四行", "lt nudge"):
            self.assertIn(token, message)
        self.consume(self.supervisor, "periodic-first", 325, message)
        self.tick(620)
        self.assertEqual(len(self.messages), 1)
        self.tick(621)
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(self.messages[1], self.messages[0])
        self.assertEqual(self.incidents(""), [])
        self.notify.assert_not_called()

    def test_failed_and_timeout_receipts_enqueue_immediate_events(self):
        self.start(finish=False)
        self.register_supervisor()
        self.tick(15)
        for count, (second, status) in enumerate(((20, "failed"), (30, "timeout")), 1):
            with self.subTest(status=status):
                receipts = self.work / ".lt/receipts"
                path = receipts / ("%s.json" % status)
                self.write(path, {"schema": "lt-receipt/1", "id": status, "name": "receipt-" + status,
                                  "status": status, "cwd": str(self.work),
                                  "started_at": lt.iso(self.at(second - 1)), "ended_at": lt.iso(self.at(second))})
                self.tick(second)
                self.tick(second + 1)
                self.assertEqual(len(self.messages), count)
                target, message = self.messages[-1]
                self.assertEqual(target, self.supervisor)
                self.assertTrue(message.startswith("[监工事件 sample-task]"), message)
                self.assertIn(status, message)
                self.consume(self.supervisor, "receipt-" + status, second + 2, message)

    def test_task_done_queues_one_final_supervisor_event_and_stops_checks_and_nudges(self):
        self.settings(report_every="5m")
        self.start()
        self.register_supervisor()
        self.tick(15)
        self.done(20)
        self.tick(25)
        self.assertEqual(self.show(25)["status"], "done")
        self.assertEqual(len(self.messages), 1)
        target, message = self.messages[0]
        self.assertEqual(target, self.supervisor)
        self.assertTrue(message.startswith("[监工事件 sample-task]"), message)
        self.assertTrue("完成" in message or "done" in message, message)
        self.consume(self.supervisor, "final-report", 26, message)
        refused = self.nudge("after-done", second=30)
        self.tick(35)
        self.assert_rejected(refused)
        self.tick(2400)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(len(self.incidents("示例已完成")), 1)

    def test_supervisor_request_for_owner_notifies_once(self):
        self.start(finish=False)
        self.settings(report_every="5m")
        self.register_supervisor()
        self.tick(15)
        self.tick(321)
        self.assertEqual(len(self.messages), 1)
        question = "需要主人出面：请选择示例格式。"
        self.consume(self.supervisor, "owner-request-report", 325, self.messages[0][1], reply=question)
        self.tick(330)
        self.tick(331)
        self.assertEqual(len(self.incidents(question)), 1)

    def test_supervisor_not_executing_periodic_report_notifies_after_15_minutes(self):
        self.start(finish=False)
        self.settings(report_every="5m")
        self.register_supervisor()
        self.tick(15)
        self.tick(321)
        self.assertEqual(len(self.messages), 1)
        self.consume(self.supervisor, "report-text-from-composer", 330, self.messages[0][1], trigger="composer")
        self.tick(1220)
        self.assertEqual(self.incidents(""), [])
        self.tick(1221)
        self.tick(1222)
        notices = self.incidents("15")
        self.assertEqual(len(notices), 1, self.incidents(""))
        self.assertIn("监工", notices[0][1])

    def test_task_show_returns_recent_replies_receipts_wakes_and_elapsed_time(self):
        self.start(finish=False)
        self.signed_command("wakes", (
            "wait-until", "--register", "runner", "--id", "visible-wake", "--in", "2h",
            "--task", "fixture", "--resume", "合成检查"), self.worker, "worker-initial", 2)
        self.finish_turn(self.worker, "worker-initial", 3)
        self.register_supervisor()
        self.tick(15)
        for index in range(7):
            text = ("reply-%d-" % index) + "字" * 306 + "end"
            self.consume(self.worker, "worker-reply-%d" % index, 20 + 3 * index, "合成输入", reply=text)
        for index in range(12):
            path = self.work / ".lt/receipts" / ("receipt-%02d.json" % index)
            self.write(path, {"schema": "lt-receipt/1", "id": "receipt-%02d" % index, "status": "ok",
                              "name": "receipt-%02d" % index, "cwd": str(self.work),
                              "started_at": lt.iso(self.at(index))})
            mtime = self.at(index).timestamp()
            os.utime(path, (mtime, mtime))
        result = self.show(100)
        self.assertEqual(result["goal"], self.goal)
        self.assertEqual(lt.parse_ts(result["started_at"]), self.at(1))
        self.assertEqual(result["worker_session"], self.worker)
        self.assertEqual(result["supervisor_session"], self.supervisor)
        self.assertEqual(result["nudge_count"], 0)
        self.assertEqual(result["nudge_max"], 5)
        self.assertEqual(lt.parse_ts(result["last_turn_end"]), self.at(40))
        self.assertEqual(result["seconds_since_last_turn_end"], 60)
        self.assertEqual(len(result["recent_replies"]), 5)
        entries = [reply["text"] if isinstance(reply, dict) else reply for reply in result["recent_replies"]]
        expected = [("reply-%d-" % index) + "字" * 306 for index in range(2, 7)]
        self.assertEqual(sorted(entries), sorted(text[:300] for text in expected))
        self.assertEqual(len(result["receipts"]), 10)
        listed = {row["id"]: row["status"] for row in result["receipts"]}
        self.assertEqual(listed, {"receipt-%02d" % index: "ok" for index in range(2, 12)})
        self.assertEqual([(row["id"], row["status"]) for row in result["wakes"]], [("visible-wake", "pending")])
        text = self.ok("task", "show", "--id", self.task, second=100)
        for term in (self.goal, "reply-6", "receipt-11", "visible-wake"):
            self.assertIn(term, text)
        self.submit.assert_not_called()

    def test_task_show_reads_a_bounded_fresh_rollout_tail(self):
        self.start()
        self.tick(15)
        padding = json.dumps({"type": "fixture_padding", "payload": {"value": "x" * 4096}}) + "\n"
        path = self.rollout(self.worker)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(padding * 640)
        self.consume(self.worker, "large-log-tail", 60, "合成输入", reply="尾部回复")
        offsets = []
        open_rollout = lt._runner_open_rollout

        class TrackedRollout:
            def __init__(self, stream):
                self.stream = stream

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def __iter__(self):
                offsets.append(self.stream.tell())
                return iter(self.stream)

        @contextmanager
        def track(*args, **options):
            with open_rollout(*args, **options) as stream:
                yield TrackedRollout(stream)

        with patch.object(lt, "_runner_open_rollout", side_effect=track):
            result = self.show(100)
        self.assertIn("尾部回复", result["recent_replies"])
        self.assertEqual(lt.parse_ts(result["last_turn_end"]), self.at(62))
        self.assertEqual(result["seconds_since_last_turn_end"], 38)
        self.assertTrue(offsets and min(offsets) >= path.stat().st_size - 2 * 1024 * 1024, offsets)
        self.submit.assert_not_called()


class LastReceiptTest(unittest.TestCase):
    def test_last_handles_mixed_queue_normal_and_corrupt_receipts(self):
        with tempfile.TemporaryDirectory(prefix="lt-last-tests-") as temp:
            receipts = Path(temp)
            records = {
                "normal.json": {"schema": "lt-receipt/1", "id": "normal", "status": "ok",
                                "name": "normal-receipt", "started_at": "2026-01-02T00:00:00Z", "duration_s": 1},
                "queue-sample-wake-1.json": {"argv": ["codex", "queue", "--thread", TaskRunnerTest.worker,
                                                    "--message=[定时唤醒 sample-wake] 仅用于测试"],
                                             "verified_origin": True, "exit_code": 0},
                "unrecognized.json": {"sample": 1},
                "invalid-shape.json": ["sample"],
            }
            for name, record in records.items():
                (receipts / name).write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            (receipts / "corrupt.json").write_text("{invalid JSON", encoding="utf-8")

            for extra in ((), ("--json",)):
                with self.subTest(mode=extra):
                    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                        code = lt.main(["last", "-n", "5", "--receipts", str(receipts), *extra])
                    self.assertEqual(code, 0)
                    for filename in ("corrupt.json", "unrecognized.json", "invalid-shape.json"):
                        self.assertEqual(sum(filename in line for line in err.getvalue().splitlines()), 1)
                    if extra:
                        rows = json.loads(out.getvalue())
                        self.assertEqual({Path(row["_path"]).name for row in rows},
                                         {"normal.json", "queue-sample-wake-1.json"})
                        queue = next(row for row in rows if "argv" in row)
                        self.assertEqual(queue["exit_code"], 0)
                    else:
                        self.assertIn("normal-receipt", out.getvalue())
                        self.assertIn("排队  sample-wake  退出码 0", out.getvalue())
