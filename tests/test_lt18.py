from contextlib import closing
import os
import sqlite3
import subprocess
import unittest

from test_tasks import TaskRunnerFixture


class TaskLT18Test(TaskRunnerFixture, unittest.TestCase):
    reason = "同一次停顿已有追问在送达或处理中"

    def supervise_task(self, **settings):
        self.settings(**settings)
        self.start()
        self.register_supervisor()
        self.tick(15)

    def delivery_kinds(self, second):
        return [row["kind"] for row in self.tick(second)["tasks"]["queued"]]

    def assert_superseded(self, second, record_id):
        log = self.tick(second)["tasks"]
        self.assertEqual(log["rejected"], [])
        decision, = log["superseded"]
        self.assertEqual((decision["id"], decision["status"], decision["reason"]),
                         (record_id, "superseded", self.reason))
        return log

    def test_collision_sends_only_stall_and_resets_report_clock(self):
        self.settings(stall_after="4m", report_every="4m", owner_quiet="2m")
        self.start()
        self.register_supervisor(second=2)
        self.tick(15)
        # At 05:31 in the pilot both timers became due in the same scan.
        self.assertEqual(self.delivery_kinds(242), [])
        self.assertEqual(self.delivery_kinds(243), ["monitor-stall"])
        self.consume(self.supervisor, "stall-response", 245, self.messages[0][1])
        self.assertEqual(self.delivery_kinds(482), [])
        self.assertEqual(self.delivery_kinds(483), ["monitor-report"])
        self.consume(self.supervisor, "periodic-response", 485, self.messages[1][1])
        self.assertEqual(self.delivery_kinds(722), [])
        self.assertEqual(self.delivery_kinds(723), ["monitor-report"])

    def test_pending_stall_blocks_report_until_supervisor_turn_ends(self):
        self.supervise_task(stall_after="4m", report_every="4m", owner_quiet="2m")
        self.assertEqual(self.delivery_kinds(252), ["monitor-stall"])
        self.assertEqual(self.delivery_kinds(492), [])
        self.begin_turn(self.supervisor, "stall-response", 493, self.messages[0][1], trigger="queue")
        self.assertEqual(self.delivery_kinds(494), [])
        self.finish_turn(self.supervisor, "stall-response", 495)
        self.assertEqual(self.delivery_kinds(496), ["monitor-report"])

    def test_simultaneous_nudges_use_creation_time_and_skip_duplicate_limit_notice(self):
        self.supervise_task(nudge_max=1)
        self.nudge("z-earliest", second=20, message="请写第一节。")
        self.nudge("a-later", second=21, message="请写第二节。")
        log = self.assert_superseded(25, "a-later")
        self.assertEqual([row["kind"] for row in log["queued"]], ["worker-nudge"])
        self.assertEqual(self.messages, [(self.worker, "[监工追问 sample-task] 请写第一节。")])
        self.tick(26)
        report = self.show(26)
        self.assertEqual(report["nudge_count"], 1)
        self.assertEqual(report["superseded_nudges"], [
            {"id": "a-later", "status": "superseded", "reason": self.reason},
        ])
        self.assertEqual(self.incidents(""), [])
        self.notify.assert_not_called()

    def test_running_nudge_suppresses_replay_and_new_id_can_deliver_after_end(self):
        self.supervise_task(nudge_max=2)
        self.nudge("initial", second=20)
        self.assertEqual(self.delivery_kinds(25), ["worker-nudge"])
        self.begin_turn(self.worker, "first-response", 30, self.messages[-1][1], trigger="queue")
        self.event(self.worker, "first-response", 31, "CommandExecution", output="已写第一节")
        duplicate = self.nudge("replayable", second=32)
        self.assert_superseded(36, "replayable")
        self.finish_turn(self.worker, "first-response", 38)
        self.tick(39)
        # Simulate a new file instance of the already verified request after the worker is free.
        info = duplicate.stat()
        os.utime(duplicate, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        self.assertEqual(self.assert_superseded(40, "replayable")["queued"], [])
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.show(40)["nudge_count"], 1)
        self.assertEqual(self.incidents(""), [])
        self.notify.assert_not_called()
        self.nudge("next-nudge", second=41)
        self.assertEqual(self.delivery_kinds(45), ["worker-nudge"])
        self.assertEqual(self.show(45)["nudge_count"], 2)
        self.consume(self.worker, "second-response", 46, self.messages[-1][1], tool=True)
        self.done(50)
        self.assertEqual(self.delivery_kinds(55), ["monitor-done"])
        self.consume(self.supervisor, "final-report", 56, self.messages[-1][1])
        self.tick(60)
        report = self.show(60)
        self.assertEqual(report["status"], "archived")
        self.assertEqual(report["superseded_nudges"], [
            {"id": "replayable", "status": "superseded", "reason": self.reason},
        ])
        output = self.ok("task", "show", "--id", self.task, second=60)
        self.assertIn("replayable  superseded  " + self.reason, output)

    def test_queued_and_unknown_automatic_nudge_also_block_supervisor_nudge(self):
        self.start()
        self.assertEqual(self.delivery_kinds(610), ["worker-auto"])
        self.register_supervisor(second=620)
        self.tick(625)
        self.nudge("auto-queued", second=630)
        self.assertEqual(self.assert_superseded(635, "auto-queued")["queued"], [])
        with closing(sqlite3.connect(self.host / "runner-tasks.sqlite3")) as db, db:
            db.execute("UPDATE task_deliveries SET status='sending' WHERE kind='worker-auto'")
        self.nudge("auto-unknown", second=640)
        self.assertEqual(self.assert_superseded(645, "auto-unknown")["queued"], [])
        with closing(sqlite3.connect(self.host / "runner-tasks.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT status FROM task_deliveries").fetchall(), [("unknown",)])
        self.assertEqual([kind for kind, _ in self.incidents("")], ["task_queue_failed"])
        self.assertEqual(self.show(645)["nudge_count"], 1)
        self.consume(self.worker, "automatic-response", 650, self.fixed, tool=True)
        self.nudge("after-auto", second=660)
        self.assertEqual(self.delivery_kinds(665), ["worker-nudge"])

    def test_same_scan_second_nudge_is_superseded_even_when_first_send_fails(self):
        self.supervise_task()

        def fail_queue(argv, **options):
            self.capture_queue(argv, **options)
            return subprocess.CompletedProcess(argv, 1, b"", b"Synthetic queue failure")

        self.submit.side_effect = fail_queue
        self.nudge("fails", second=20)
        self.nudge("duplicate-after-fail", second=21)
        log = self.assert_superseded(25, "duplicate-after-fail")
        delivery, = log["queued"]
        self.assertEqual((delivery["kind"], delivery["status"]), ("worker-nudge", "failed"))
        self.assertEqual(self.submit.call_count, 1)
        self.assertEqual(self.show(25)["nudge_count"], 1)
        self.assertEqual([kind for kind, _ in self.incidents("")], ["task_queue_failed"])
        self.submit.side_effect = self.capture_queue
        self.nudge("later-scan", second=26)
        self.assertEqual(self.delivery_kinds(30), ["worker-nudge"])

    def test_unverified_record_is_still_rejected_while_worker_nudge_is_queued(self):
        self.supervise_task()
        self.nudge("initial", second=20)
        self.assertEqual(self.delivery_kinds(25), ["worker-nudge"])
        forged = self.nudge("fake", second=26, proof="other-command")
        log = self.tick(30)["tasks"]
        self.assertEqual(log["superseded"], [])
        self.assert_rejected(forged)
