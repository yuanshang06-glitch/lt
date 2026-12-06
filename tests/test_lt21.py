"""LT-21: synthetic multi-rollout fixtures only; real chats are never accessed."""
from contextlib import closing
import copy
import json
import os
from pathlib import Path
import sqlite3
import unittest

from test_tasks import TaskRunnerFixture, ROLLOUT, TESTS, lt
import lt_task_records as records
import lt_task_runner as runner


class SegmentedRolloutTests(TaskRunnerFixture, unittest.TestCase):
    def setUp(self):
        self.active = {}
        super().setUp()
        for session in (self.worker, self.supervisor, self.other):
            self.header(self.rollout(session), session, -100)

    def rollout(self, session):
        return self.active.get(session, super().rollout(session))

    def header(self, path, session, second, **fields):
        row = copy.deepcopy(ROLLOUT["session_meta"])
        row.update(timestamp=lt.iso(self.at(second)), ordinal=0 if second == -100 else 120)
        row["payload"].update(id=session, session_id=session, cwd=str(self.work))
        row["payload"].update(fields)
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        return path

    def segment(self, session=None, second=0, ident=1, activate=True, **fields):
        session = session or self.worker
        path = self.logs / ("rollout-000-segment-%s_abcdef01-0000-4000-8000-%012x.jsonl" % (session, ident))
        self.header(path, session, second, **fields)
        if activate:
            self.active[session] = path
        return path

    def append_row(self, path, row, newline=True):
        with path.open("ab") as stream:
            stream.write(json.dumps(row, ensure_ascii=False).encode("utf-8") + (b"\n" if newline else b""))

    def read_events(self, tail_bytes=None):
        with lt._runner_open_rollout(str(self.codex_home), str(self.work), self.worker, tail_bytes=tail_bytes) as f:
            return [json.loads(line) for line in f]

    def test_all_task_and_wake_registrations_in_segments(self):
        self.segment(self.worker, -1)
        self.segment(self.supervisor, -1)
        task = self.start()
        sup = self.register_supervisor()
        self.tick(15)
        nudge = self.nudge("segment-nudge")
        self.tick(25)
        self.assertEqual(self.show(25)["supervisor_session"], self.supervisor)
        self.assertEqual(self.messages, [(self.worker, "[监工追问 sample-task] 请核对示例笔记。")])
        for path in (task, sup, nudge):
            self.assertNotEqual(self.read(path).get("status"), "rejected")
        self.consume(self.worker, "delivered", 26, self.messages[0][1], tool=True)
        wake = self.signed_command("wakes", (
            "wait-until", "--register", "runner", "--id", "seg-wake", "--in", "2h",
            "--task", "fixture", "--resume", "synthetic"), self.worker, "wake-turn", 30)
        lt._runner_verify_origin(str(self.codex_home), str(self.work), self.worker, self.read(wake))
        self.assertIn("seg-wake", [r["id"] for r in self.show(31)["wakes"]])
        done = self.done(40)
        self.tick(45)
        self.assertNotEqual(self.read(done).get("status"), "rejected")
        self.assertEqual(self.show(45)["status"], "done")

    def test_registration_in_original_before_segment(self):
        task = self.start()
        self.segment(second=4)
        self.begin_turn(self.worker, "fresh", 5, trigger="edit_user_message")
        self.tick(15)
        self.assertNotEqual(self.read(task).get("status"), "rejected")
        self.assertEqual(self.show(15)["status"], "active")

    def test_desktop_percent_encoded_cwd_and_real_shape(self):
        old = self.work
        self.ok("runner", "remove", str(old))
        self.work = self.root / "合成 工作区"
        self.work.mkdir()
        os.chdir(self.work)
        os.environ["LT_RECEIPTS"] = str(self.work / ".lt/receipts")
        self.ok("runner", "add", str(self.work), "--deliver", "queue", "--tasks")
        self.header(self.rollout(self.worker), self.worker, -100)
        target = self.segment(second=-1)
        self.begin_turn(self.worker, "synthetic-turn", 0, trigger="edit_user_message")
        args = ["task", "start", "--id", self.task, "--goal", self.goal]
        output = self.ok(*args, second=1)
        path = self.work / ".lt/tasks" / (self.task + ".json")
        call, completed = [json.loads(line) for line in
                           (TESTS / "fixtures/segmented-desktop.jsonl").read_text(encoding="utf-8").splitlines()]
        self.append_row(target, call)
        data = completed["payload"]
        data.update(thread_id=self.worker, turn_id="synthetic-turn",
                    started_at_ms=int(self.at(1).timestamp() * 1000),
                    completed_at_ms=int(self.at(1).timestamp() * 1000))
        uri = self.work.as_uri()
        self.assertIn("%", uri)
        data["item"].update(command=["pwsh.exe", "-Command",
                                    "python '%s' task start --id %s --goal '%s'" %
                                    (lt.__file__, self.task, self.goal)],
                            cwd=uri, aggregated_output=output)
        self.append_row(target, completed)
        self.finish_turn(self.worker, "synthetic-turn", 3)
        self.tick(15)
        self.assertNotEqual(self.read(path).get("status"), "rejected")
        self.assertEqual(self.show(15)["status"], "active")

    def test_segment_active_then_stalled_once_and_delivery(self):
        self.start()
        self.tick(10)
        self.segment(second=20)
        self.begin_turn(self.worker, "working-in-segment", 21, trigger="edit_user_message")
        self.event(self.worker, "working-in-segment", 610, "CommandExecution", output="work")
        self.tick(615)
        self.submit.assert_not_called()
        self.finish_turn(self.worker, "working-in-segment", 620)
        self.tick(1219)
        self.submit.assert_not_called()
        self.tick(1220)
        self.tick(1221)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])
        # A queue turn in a still newer segment must count as delivery.
        self.segment(second=1222, ident=2)
        self.consume(self.worker, "queue-segment", 1223, self.fixed, tool=True)
        self.tick(1350)
        self.assertEqual(len(self.messages), 1)
        with closing(sqlite3.connect(self.host / "runner-tasks.sqlite3")) as db:
            self.assertEqual(db.execute("select status from task_deliveries where kind='worker-auto'").fetchall(),
                             [("delivered",)])
        self.assertFalse(self.incidents("排队后仍未执行"))

    def test_owner_activity_in_segment_suppresses_nudge(self):
        self.settings(owner_quiet="20m")
        self.start()
        self.segment(second=19)
        self.consume(self.worker, "owner-segment", 20, "合成主人消息", trigger="composer")
        self.tick(630)
        self.submit.assert_not_called()
        self.tick(1220)
        self.assertEqual(self.messages, [(self.worker, self.fixed)])

    def test_show_replies_across_files_and_tail_range(self):
        self.start(text="旧段回复")
        self.tick(15)
        self.segment(second=20)
        self.consume(self.worker, "new", 21, "input", reply="新段回复")
        self.assertEqual(self.show(100)["recent_replies"], ["旧段回复", "新段回复"])
        old = super().rollout(self.worker)
        new = self.rollout(self.worker)
        old_body = old.read_bytes().split(b"\n", 1)[1]
        new_body = new.read_bytes().split(b"\n", 1)[1]
        # Exact boundary: not a byte of old body is yielded.
        self.assertEqual(self.read_events(len(new_body)), [json.loads(line) for line in new_body.splitlines()])
        self.assertEqual(self.read_events(len(new_body) + len(old_body)),
                         [json.loads(line) for line in (old_body + new_body).splitlines()])

    def test_order_by_header_time_and_filename_tie(self):
        old = super().rollout(self.worker)
        first = self.segment(second=10, ident=2)
        tie = self.segment(second=10, ident=3)
        last = self.segment(second=20, ident=1)
        for path, name in ((old, "original"), (first, "first"), (tie, "tie"), (last, "last")):
            self.append_row(path, {"label": name})
        self.assertEqual([r["label"] for r in self.read_events()], ["original", "first", "tie", "last"])

    def test_incomplete_earlier_segment_skipped_final_keeps_legacy_behavior(self):
        old = super().rollout(self.worker)
        new = self.segment(second=10)
        self.append_row(old, {"label": "discard"}, newline=False)
        self.append_row(new, {"label": "complete"})
        self.append_row(new, {"label": "partial"}, newline=False)
        self.assertEqual([r["label"] for r in self.read_events()], ["complete", "partial"])
        self.assertTrue(runner._activity(lt, str(self.codex_home), str(self.work), self.worker, 0).partial)

    def test_wrong_id_in_segment_rejects_even_when_original_has_signature(self):
        record = self.start()
        self.segment(second=10, id=self.other)
        self.tick(20)
        self.assert_rejected(record)
        self.assertIn("会话 ID 不符", self.read(record)["rejection_reason"])

    def test_wrong_cwd_in_segment_rejects_even_when_original_has_signature(self):
        record = self.start()
        self.segment(second=10, cwd=str(self.root))
        self.tick(20)
        self.assert_rejected(record)
        self.assertIn("工作区不符", self.read(record)["rejection_reason"])

    def test_ignored_nonmatching_names_and_subagent(self):
        self.start()
        original = super().rollout(self.worker)
        stem = "rollout-invalid-" + self.worker
        for suffix in ("_ABCDEF01-0000-4000-8000-000000000001.jsonl", "_abc.jsonl",
                       "_abcdef01-0000-4000-8000-000000000001.jsonl.bak",
                       "_abcdef01-0000-4000-8000-000000000001.jsonl.zst",
                       ".jsonl.bak", ".jsonl.zst"):
            (self.logs / (stem + suffix)).write_bytes(b"not json")
        self.header(super().rollout(self.other), self.other, 10, session_id=self.worker)
        self.assertEqual(list(lt._runner_rollouts(self.codex_home / "sessions", 0, self.worker)), [str(original)])
        self.tick(15)
        self.assertEqual(self.show(15)["status"], "active")

    def test_33_segments_are_rejected(self):
        self.start()
        for ident in range(1, 34):
            self.segment(second=10 + ident, ident=ident)
        with self.assertRaisesRegex(ValueError, "会话分段过多"):
            self.read_events()

    def test_hardlinked_segment_is_rejected(self):
        record = self.start()
        segment = self.segment(second=10)
        target = self.root / "protected.jsonl"
        segment.replace(target)
        os.link(target, segment)
        self.tick(20)
        self.assert_rejected(record)

    def test_symlinked_segment_is_rejected(self):
        record = self.start()
        segment = self.segment(second=10)
        target = self.root / "protected.jsonl"
        segment.replace(target)
        try:
            segment.symlink_to(target)
        except OSError as exc:
            self.skipTest("symlink creation not permitted: " + str(exc))
        self.tick(20)
        self.assert_rejected(record)

    def test_timed_wake_delivery_in_segment(self):
        self.start()
        self.segment(second=20)
        self.consume(self.worker, "wake-queue", 21, "[定时唤醒 seg-wake] synthetic", trigger="queue")
        delivered = lt._runner_queue_delivery(str(self.codex_home), str(self.work), self.worker,
                                             {"queue_started_at": lt.iso(self.at(19)), "id": "seg-wake"})
        self.assertEqual(delivered, self.at(21))


if __name__ == "__main__":
    unittest.main()
