import base64
from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LT = os.path.join(ROOT, "lt.py")
EVIDENCE = os.path.join(os.path.dirname(ROOT), "evidence")
sys.path.insert(0, ROOT)
import lt  # noqa: E402

PY = sys.executable


def run_lt(args, cwd, timeout=60):
    p = subprocess.run([PY, LT] + args, cwd=cwd, capture_output=True, timeout=timeout)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def last_receipt(d):
    rd = os.path.join(d, ".lt", "receipts")
    files = sorted((f for f in os.listdir(rd) if f.endswith(".json")),
                   key=lambda f: os.path.getmtime(os.path.join(rd, f)))
    with open(os.path.join(rd, files[-1]), encoding="utf-8") as f:
        return json.load(f)


def alive(pid):
    return lt.pid_alive(pid)


class DurationTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(lt.parse_duration("90"), 90)
        self.assertEqual(lt.parse_duration("10m"), 600)
        self.assertEqual(lt.parse_duration("1h30m"), 5400)
        self.assertAlmostEqual(lt.parse_duration("500ms"), 0.5)
        with self.assertRaises(ValueError):
            lt.parse_duration("十分钟")


class RunTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lt-test-")

    def test_ok(self):
        rc, out, err = run_lt(["run", "--timeout", "20s", "--", PY, "-c", "print('你好 hello')"], self.d)
        self.assertEqual(rc, 0, err)
        r = last_receipt(self.d)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["exit_code"], 0)
        self.assertIs(r["terminated_by_lt"], False)
        self.assertIn("你好 hello", r["log_tail"])
        self.assertIn("你好 hello", out)  # 默认回显
        self.assertIn("[lt] 回执：", err)

    def test_failed(self):
        rc, _, err = run_lt(["run", "--quiet", "--", PY, "-c", "import sys; print('boom'); sys.exit(3)"], self.d)
        self.assertEqual(rc, 3)
        r = last_receipt(self.d)
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["exit_code"], 3)
        self.assertIs(r["terminated_by_lt"], False)
        self.assertIn("退出码 3", err)
        self.assertIn("退出码 3", r["next_step"])

    def test_spawn_error(self):
        rc, _, _ = run_lt(["run", "--", "no-such-command-xyz"], self.d)
        self.assertEqual(rc, lt.EXIT_SPAWN_ERROR)
        self.assertEqual(last_receipt(self.d)["status"], "spawn_error")

    def test_timeout_kills_whole_tree(self):
        pidfile = os.path.join(self.d, "grandchild.pid")
        script = textwrap.dedent("""
            import subprocess, sys, time
            g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
            with open(%r, 'w') as f:
                f.write(str(g.pid))
            print('started', flush=True)
            g.wait()
        """ % pidfile)
        t0 = time.time()
        rc, _, err = run_lt(["run", "--timeout", "3s", "--grace", "1", "--quiet", "--", PY, "-c", script], self.d)
        self.assertLess(time.time() - t0, 20)
        self.assertEqual(rc, lt.EXIT_TIMEOUT, err)
        r = last_receipt(self.d)
        self.assertEqual(r["status"], "timeout")
        self.assertEqual(r["tree"]["kill_reason"], "timeout")
        self.assertIs(r["terminated_by_lt"], True)
        self.assertIn("被 lt 结束（原始退出码 %s）" % r["exit_code"], err)
        if os.name != "nt":
            self.assertEqual(r["signal"], "SIGTERM")
        self.assertFalse(r["tree"]["leftover_after_kill"])
        gpid = int(Path(pidfile).read_text(encoding="ascii").strip() or 0)
        time.sleep(0.3)
        self.assertFalse(alive(gpid), "孙进程应该被一起结束")

    def test_orphan_is_reaped(self):
        pidfile = os.path.join(self.d, "orphan.pid")
        script = textwrap.dedent("""
            import subprocess, sys
            g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(%r, 'w') as f:
                f.write(str(g.pid))
            print('parent done')
        """ % pidfile)
        rc, _, err = run_lt(["run", "--timeout", "20s", "--grace", "1", "--", PY, "-c", script], self.d)
        self.assertEqual(rc, 0, err)
        r = last_receipt(self.d)
        self.assertEqual(r["status"], "ok")
        self.assertIs(r["terminated_by_lt"], False)
        self.assertTrue(r["tree"]["orphans_after_exit"])
        self.assertTrue(r["tree"]["orphans_killed"])
        time.sleep(0.3)
        self.assertFalse(alive(int(Path(pidfile).read_text(encoding="ascii").strip() or 0)), "遗留的后台进程应被收回")

    def test_idle_timeout_and_evidence(self):
        script = "import time; from pathlib import Path; Path('shot1.png').write_text('x'); print('step1', flush=True); time.sleep(60)"
        rc, _, _ = run_lt(["run", "--timeout", "30s", "--idle-timeout", "2s", "--grace", "1", "--quiet",
                           "--evidence", "*.png", "--", PY, "-c", script], self.d)
        self.assertEqual(rc, lt.EXIT_TIMEOUT)
        r = last_receipt(self.d)
        self.assertEqual(r["status"], "idle_timeout")
        self.assertEqual(r["log_tail"][-1], "step1")
        self.assertTrue(r["last_evidence"].endswith("shot1.png"))

    def test_hang_demo(self):
        demo = os.path.join(ROOT, "examples", "hang_demo.py")
        rc, _, err = run_lt(["run", "--timeout", "15s", "--idle-timeout", "4s", "--grace", "1", "--quiet",
                             "--name", "hang-demo", "--", PY, demo], self.d)
        self.assertEqual(rc, lt.EXIT_TIMEOUT, err)
        r = last_receipt(self.d)
        self.assertEqual(r["status"], "idle_timeout")
        self.assertTrue(any("AttributeError" in ln for ln in r["log_tail"]))
        self.assertFalse(r["tree"]["leftover_after_kill"])

    def test_last(self):
        run_lt(["run", "--", PY, "-c", "print(1)"], self.d)
        rc, out, _ = run_lt(["last", "--json"], self.d)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["status"], "ok")

    def test_last_reports_unconfirmed_for_an_invisible_sandbox_process(self):
        with tempfile.TemporaryDirectory() as receipts:
            path = Path(receipts) / "running.json"
            original = {"status": "running", "name": "host", "lt_pid": 731, "last_heartbeat": "2026-12-01T00:00:00Z"}
            path.write_text(json.dumps(original), encoding="utf-8")
            for found in (False, None):
                with patch.object(lt, "pid_alive", return_value=found), \
                        patch.dict(os.environ, {"CODEX_PERMISSION_PROFILE": ":workspace"}, clear=True), \
                        redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(lt.main(["last", "--receipts", receipts]), 0)
                self.assertIn("无法确认（可能在沙箱外运行）", output.getvalue())
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)


@unittest.skipUnless(os.name == "nt", "需要 Windows Job Object")
class WindowsJobTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lt-win-test-")
        self.pidfile = Path(self.d) / "tree-pids.json"

    def tree_script(self, wait=True):
        script = textwrap.dedent("""\
            import json, os, subprocess, sys
            from pathlib import Path
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            Path('tree-pids.json').write_text(json.dumps([os.getpid(), child.pid]), encoding='ascii')
            print('tree-ready', flush=True)
        """)
        return script + ("child.wait()\n" if wait else "")

    def pids(self):
        return json.loads(self.pidfile.read_text(encoding="ascii"))

    def test_windows_powershell_three_layers_timeout(self):
        encoded = base64.b64encode(self.tree_script().encode("ascii")).decode("ascii")
        command = '''& $env:LT_TEST_PY -c "exec(__import__('base64').b64decode('$env:LT_TEST_TREE'))"'''
        with patch.dict(os.environ, {"LT_TEST_PY": PY, "LT_TEST_TREE": encoded}):
            rc, _, err = run_lt(["run", "--timeout", "5s", "--name", "w1-powershell-tree", "--",
                                 "powershell", "-NoProfile", "-Command", command], self.d)
        self.assertEqual(rc, 124, err)
        receipt = last_receipt(self.d)
        parent, child = self.pids()
        self.assertEqual(receipt["status"], "timeout")
        self.assertEqual(receipt["tree"]["method"], "job_object")
        self.assertIs(receipt["tree"]["leftover_after_kill"], False)
        for pid in (receipt["pid"], parent, child):
            self.assertIs(alive(pid), False, "PID %d 仍能在 tasklist 找到" % pid)
        print("W1.2a receipt=%s rc=%d chain=%s tasklist=absent" %
              (receipt["id"], rc, [receipt["pid"], parent, child]), flush=True)

    def test_windows_job_closes_when_lt_is_force_killed(self):
        import _winapi

        args = [PY, LT, "run", "--timeout", "30s", "--name", "w1-kill-owner", "--",
                PY, "-c", self.tree_script()]
        with subprocess.Popen(args, cwd=self.d, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as owner:
            try:
                self.assertEqual(owner.stdout.readline().strip(), b"tree-ready")
                parent, child = self.pids()
                running = last_receipt(self.d)
                self.assertEqual(running["lt_pid"], owner.pid)
                self.assertEqual(running["pid"], parent)
                self.assertEqual(running["status"], "running")
                self.assertEqual(running["tree"]["method"], "job_object")
                handles = []
                for pid in (parent, child):
                    handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
                    self.addCleanup(_winapi.CloseHandle, handle)
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_TIMEOUT)
                    handles.append(handle)

                kill = subprocess.run(["taskkill", "/F", "/PID", str(owner.pid)],
                                      capture_output=True, timeout=10)
                self.assertEqual(kill.returncode, 0, kill.stdout + kill.stderr)
                owner.wait(timeout=5)
                for handle in handles:
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 5000), _winapi.WAIT_OBJECT_0)
            finally:
                if owner.poll() is None:
                    owner.kill()
                    owner.wait(timeout=5)

        self.assertEqual(last_receipt(self.d)["status"], "running")
        rc, output, err = run_lt(["last"], self.d, timeout=10)
        self.assertEqual(rc, 0, err)
        self.assertIn("已失联", output)
        self.assertEqual(last_receipt(self.d)["status"], "running")
        print("W1.2b receipt=%s taskkill=/F /PID %d rc=%d; descendants=%s signaled; disk=running" %
              (running["id"], owner.pid, kill.returncode, [parent, child]), flush=True)
        print(output.rstrip(), flush=True)

    def test_windows_reaps_background_child_after_parent_exits(self):
        rc, _, err = run_lt(["run", "--timeout", "15s", "--name", "w1-reap-orphan", "--",
                             PY, "-c", self.tree_script(wait=False)], self.d)
        self.assertEqual(rc, 0, err)
        parent, child = self.pids()
        receipt = last_receipt(self.d)
        self.assertEqual(receipt["pid"], parent)
        self.assertEqual(receipt["tree"]["method"], "job_object")
        self.assertTrue(receipt["tree"]["orphans_after_exit"])
        self.assertTrue(receipt["tree"]["orphans_killed"])
        self.assertIs(receipt["tree"]["leftover_after_kill"], False)
        self.assertIs(alive(child), False)
        print("W1.2c receipt=%s parent=%d child=%d tasklist=absent orphans=%s" %
              (receipt["id"], parent, child, receipt["tree"]["orphans_after_exit"]), flush=True)

    def test_windows_utf8_and_gbk_log_tail(self):
        utf8, gbk = "编辑器：编码 UTF-8", "挂起：编码 GBK"
        expected = [utf8, gbk]
        raw = (utf8 + "\r\n").encode("utf-8") + (gbk + "\r\n").encode("gbk")
        script = "import sys; sys.stdout.buffer.write(%r)" % raw
        rc, _, err = run_lt(["run", "--timeout", "10s", "--quiet", "--name", "w1-chinese-output", "--",
                             PY, "-c", script], self.d)
        self.assertEqual(rc, 0, err)
        receipt = last_receipt(self.d)
        self.assertEqual(Path(receipt["log"]).read_bytes(), raw)
        self.assertEqual(receipt["log_tail"], expected)
        print("W1.2d receipt=%s log_tail=%s" % (receipt["id"], receipt["log_tail"]), flush=True)


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="lt-watch-"))
        self.receipts = self.d / ".lt" / "receipts"

    def watch(self, args, rc=0, max_time="5s", after_start=None):
        argv = ["watch", "--max", max_time, "--interval", "1s",
                "--name", self._testMethodName, "--receipts", str(self.receipts)] + args
        if after_start is None:
            code, output, summary = run_lt(argv, self.d, timeout=10)
        else:
            write_json = lt.atomic_write_json

            def write_and_signal(path, receipt):
                write_json(path, receipt)
                if receipt["status"] == "running":
                    after_start()

            with patch.object(lt, "atomic_write_json", write_and_signal), \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                code = lt.main(argv)
            output, summary = out.getvalue(), err.getvalue()
        self.assertEqual(code, rc, summary)
        self.assertEqual(output, "")
        self.assertEqual(len(summary.splitlines()), 1, summary)
        self.assertTrue(summary.startswith("[lt] "), summary)
        receipt = last_receipt(self.d)
        self.assertEqual(receipt["kind"], "watch")
        self.assertEqual(receipt["lt_exit_code"], code)
        self.assertEqual(bool(receipt["first_matched_at"]), rc == 0)
        self.assertLessEqual(len(receipt["last_result"] or ""), 200)
        print("watch receipt=%s status=%s checks=%d result=%s" %
              (receipt["id"], receipt["status"], receipt["check_count"], receipt["last_result"]), flush=True)
        return receipt

    def probe_command(self, code):
        argv = [PY, "-c", code]
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)

    def test_watch_file(self):
        path = self.d / "ready"
        r = self.watch(["--file", str(path), "--note", "file test"], after_start=path.touch)
        self.assertEqual(r["condition"]["type"], "file")
        self.assertEqual(os.path.realpath(r["condition"]["value"]), os.path.realpath(path))
        self.assertEqual(r["note"], "file test")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["check_count"], 1)

    def test_watch_changed(self):
        path = self.d / "state"
        path.write_bytes(b"a")
        stamp = path.stat()

        def change_size():
            path.write_bytes(b"abc")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        r = self.watch(["--changed", str(path)], after_start=change_size)
        self.assertEqual(r["condition"]["type"], "changed")
        self.assertTrue(r["last_result"].endswith("size=3"))

    def test_watch_log_appends_gbk_and_ignores_old_line(self):
        path = self.d / "game.log"
        path.write_bytes("完成旧记录\r\n".encode("utf-8"))
        match = "完成" + "写" * 250

        def append():
            with path.open("ab") as stream:
                stream.write("新记录\r\n".encode("utf-8"))
                stream.write((match + "\r\n").encode("gbk"))

        r = self.watch(["--log", str(path), "--match", "完成"], after_start=append)
        self.assertEqual(r["condition"]["type"], "log")
        self.assertEqual(r["last_result"], match[:200])

    def test_watch_log_preexisting_match_times_out(self):
        path = self.d / "game.log"
        path.write_bytes(b"READY before watch\n")
        receipt = self.watch(["--log", str(path), "--match", "READY"], rc=124, max_time="1s")
        self.assertEqual(receipt["status"], "timeout")
        self.assertEqual(receipt["last_result"], "新增日志未匹配")

    def test_watch_log_retains_split_line_and_handles_rotation(self):
        path = self.d / "game.log"
        path.write_bytes(b"old\n")
        watcher = lt._WatchLog(str(path), lt.re.compile("数据READY"))
        new = "数据READY".encode("utf-8")
        deadline = time.monotonic() + 5
        with path.open("ab") as stream:
            stream.write(new[:2])
        self.assertFalse(watcher.check(deadline)[0])
        with path.open("ab") as stream:
            stream.write(new[2:])
        self.assertEqual(watcher.check(deadline), (True, "数据READY"))

        watcher = lt._WatchLog(str(path), lt.re.compile("NEW"))
        path.rename(self.d / "game.log.1")
        path.write_bytes(b"NEW after rotation\n")
        self.assertEqual(watcher.check(deadline), (True, "NEW after rotation"))

        watcher = lt._WatchLog(str(path), lt.re.compile("NEW"))
        path.write_bytes(b"NEW after first file was truncated and rewritten\n")
        self.assertEqual(watcher.check(deadline), (True, "NEW after first file was truncated and rewritten"))

    def test_watch_pid(self):
        with subprocess.Popen([PY, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
            self.assertIsNone(child.poll())
            reaper = threading.Thread(target=child.wait, daemon=True)
            reaper.start()
            r = self.watch(["--pid", str(child.pid)], after_start=child.stdin.close)
            reaper.join(timeout=5)
            self.assertEqual(child.returncode, 0)
        self.assertEqual(r["condition"], {"type": "pid", "value": child.pid})
        self.assertEqual(r["last_result"], "进程已退出")

    def test_watch_probe_is_silent_and_retries(self):
        command = self.probe_command(
            "import sys; from pathlib import Path; p = Path('polled'); "
            "seen = p.exists(); p.touch(); print('probe stdout'); "
            "print('probe stderr', file=sys.stderr); sys.exit(0 if seen else 7)")
        r = self.watch(["--probe", command])
        self.assertEqual(r["condition"], {"type": "probe", "value": command, "probe_timeout_s": 30})
        self.assertEqual(r["check_count"], 2)
        self.assertEqual(r["last_result"], "探测退出码 0")

    def test_watch_probe_timeout_respects_total_and_reaps(self):
        command = self.probe_command(
            "import os, threading; from pathlib import Path; "
            "Path('probe.pid').write_text(str(os.getpid()), encoding='ascii'); threading.Event().wait(30)")
        r = self.watch(["--probe", command, "--probe-timeout", "30s"], rc=124, max_time="2s")
        self.assertEqual(r["last_result"], "探测超时")
        self.assertLess(r["duration_s"], 5)
        pid = int((self.d / "probe.pid").read_text(encoding="ascii"))
        if os.name == "nt":
            self.assertIs(lt._watch_pid(pid), False)
        else:
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, timeout=5)
            self.assertTrue(not state.stdout.strip() or state.stdout.strip().startswith(b"Z"))

    def test_watch_interrupted_writes_receipt(self):
        def interrupt():
            raise KeyboardInterrupt

        r = self.watch(["--file", str(self.d / "absent")], rc=130, after_start=interrupt)
        self.assertEqual(r["status"], "interrupted")

    def test_watch_rejects_invalid_conditions_and_limits(self):
        checks = [
            (["--max", "31m", "--file", "ready"], "lt wait-until"),
            (["--max", "1m", "--interval", "500ms", "--file", "ready"], "--interval"),
            (["--max", "1m", "--file", "ready", "--pid", "2"], "--file"),
            (["--max", "1m", "--file", "a", "--file", "b"], "只能指定一个等待条件"),
            (["--max", "1m", "--log", "game.log"], "--match"),
        ]
        for argv, message in checks:
            with self.subTest(argv=argv):
                rc, out, err = run_lt(["watch"] + argv, self.d, timeout=5)
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertIn(message, err)
        self.assertFalse(self.receipts.exists())


class AuditTest(unittest.TestCase):
    class Opt:
        sleep_max = 300
        poll_ms = 1000
        poll_count = 10
        poll_window = 600
        call_max = 1800
        tz = lt.parse_audit_tz("+08:00")

    def rules(self, findings, rule):
        return [f for f in findings if f["rule"] == rule]

    def write_raw(self, rows):
        fd, p = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return p

    @unittest.skipUnless(os.path.exists(os.path.join(EVIDENCE, "01-gpt-idle")), "缺少研究资料包")
    def test_case01_sleep_loop(self):
        ev = lt.load_codex_events(os.path.join(EVIDENCE, "01-gpt-idle", "codex-events.jsonl"))
        findings, stats = lt.audit_events(ev, self.Opt)
        self.assertEqual(len(self.rules(findings, "LONG_SLEEP")), 4)
        chain = self.rules(findings, "SLEEP_CHAIN")
        self.assertEqual(len(chain), 1)
        self.assertEqual(chain[0]["count"], 4)
        self.assertEqual(chain[0]["wake_to_next_sleep_s"], [9.973, 12.454, 12.938])
        interrupts = self.rules(findings, "USER_INTERRUPT")
        self.assertEqual(len(interrupts), 1)
        self.assertTrue(interrupts[0]["interrupted"])
        self.assertTrue(all(f["time"].endswith("+08:00") for f in findings))
        self.assertTrue(stats["first_event"].endswith("+08:00"))
        self.assertTrue(stats["last_event"].endswith("+08:00"))
        self.assertEqual(stats["user_interrupts"], 1)
        self.assertEqual(stats["user_nudges"], 0)
        self.assertEqual(stats["sleep_requested_s"], 172800)

    def _raw_call(self, ts, name, args, call_id):
        return {"timestamp": ts, "type": "response_item",
                "payload": {"type": "function_call", "name": name,
                            "arguments": json.dumps(args), "call_id": call_id}}

    @unittest.skipUnless(os.path.exists(os.path.join(EVIDENCE, "02-gpt-followups")), "缺少研究资料包")
    def test_case_t27_polling_from_csv(self):
        rows = []
        with open(os.path.join(EVIDENCE, "02-gpt-followups", "wait-calls.csv"), encoding="utf-8-sig") as f:
            for i, r in enumerate(csv.DictReader(f)):
                if r["case"] == "T27":
                    rows.append(self._raw_call(r["timestamp"], "wait",
                                               {"yield_time_ms": int(r["yield_time_ms"])}, "c%d" % i))
        p = self.write_raw(rows)
        findings, stats = lt.audit_events(lt.load_codex_events(p), self.Opt)
        self.assertEqual(stats["wait_calls"], 89)
        self.assertEqual(stats["short_wait_calls"], 89)
        self.assertEqual(len(self.rules(findings, "POLL_BURST")), 1)

    @unittest.skipUnless(os.path.exists(os.path.join(EVIDENCE, "02-gpt-followups")), "缺少研究资料包")
    def test_case_v25_spawn_effort_from_csv(self):
        rows = []
        with open(os.path.join(EVIDENCE, "02-gpt-followups", "spawn-arguments.csv"), encoding="utf-8-sig") as f:
            for i, r in enumerate(csv.DictReader(f)):
                if r["case"] != "V25-H0":
                    continue
                args = {"task_name": r["task_name"]}
                if r["model_argument"]:
                    args["model"] = r["model_argument"]
                if r["reasoning_effort_argument"]:
                    args["reasoning_effort"] = r["reasoning_effort_argument"]
                rows.append(self._raw_call(r["timestamp"], "spawn_agent", args, "s%d" % i))
        findings, stats = lt.audit_events(lt.load_codex_events(self.write_raw(rows)), self.Opt)
        miss = self.rules(findings, "SPAWN_NO_EFFORT")
        self.assertEqual(stats["spawn_calls"], 10)
        self.assertEqual(sorted(f["task"] for f in miss), ["model_build", "npc_evidence", "ue_runner"])

    def test_shell_sleep_and_hung_call(self):
        rows = [
            self._raw_call("2026-11-30T02:00:00.000Z", "shell", {"command": ["bash", "-lc", "sleep 2h"]}, "a"),
            {"timestamp": "2026-11-30T04:00:00Z", "type": "response_item",
             "payload": {"type": "function_call_output", "call_id": "a", "output": "ok"}},
            self._raw_call("2026-11-30T04:01:00Z", "shell",
                           {"command": "powershell -c Start-Sleep -Seconds 900"}, "b"),
            {"timestamp": "2026-11-30T04:16:00Z", "type": "response_item",
             "payload": {"type": "function_call_output", "call_id": "b", "output": "ok"}},
            self._raw_call("2026-11-30T04:20:00Z", "shell", {"command": "python run_ue.py"}, "c"),
            {"timestamp": "2026-11-30T04:51:03Z", "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "什么情况"}]}},
            {"timestamp": "2026-11-30T04:51:03Z", "type": "event_msg",
             "payload": {"type": "user_message", "message": "什么情况"}},
        ]
        findings, stats = lt.audit_events(lt.load_codex_events(self.write_raw(rows)), self.Opt)
        sl = self.rules(findings, "LONG_SLEEP")
        self.assertEqual(sorted(f["requested_s"] for f in sl), [900, 7200])
        hung = self.rules(findings, "LONG_CALL")
        self.assertEqual(len(hung), 1)
        self.assertFalse(hung[0]["returned"])
        self.assertEqual(stats["user_interrupts"], 1)  # 两种记录只算一次
        self.assertEqual(stats["user_nudges"], 0)

    def test_cli_audit_json(self):
        ts = "2026-11-30T02:00:00Z"
        p = self.write_raw([self._raw_call(ts, "clock.sleep", {"duration_ms": 3600000}, "x")])
        out = subprocess.run([PY, LT, "audit", "--json", "--strict", p], capture_output=True)
        self.assertEqual(out.returncode, 1)
        report = json.loads(out.stdout)
        self.assertEqual(report["findings"][0]["rule"], "LONG_SLEEP")
        local_time = lt.iso(lt.parse_ts(ts).astimezone())
        self.assertEqual(report["findings"][0]["time"], local_time)
        self.assertEqual(report["stats"]["first_event"], local_time)
        self.assertEqual(report["stats"]["last_event"], local_time)

    def test_cli_audit_redacts_both_formats(self):
        rows = [
            self._raw_call("2026-11-30T02:00:00Z", "spawn_agent",
                           {"task_name": "private-task", "model": "private-model"}, "a"),
            self._raw_call("2026-11-30T02:00:01Z", "private-tool-label", {}, "b"),
            {"timestamp": "2026-11-30T02:00:02Z", "type": "response_item", "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "Any update on private-message?"}],
            }},
        ]
        path = self.write_raw(rows)
        for flags in (["--json"], []):
            with self.subTest(flags=flags):
                output = subprocess.run([PY, "-X", "utf8", LT, "audit", "--tz", "+08:00", "--redact", path] + flags,
                                        capture_output=True, encoding="utf-8", check=True).stdout
                self.assertNotIn("private-", output)
                self.assertNotIn(os.path.basename(path), output)
                self.assertIn("2026-11-30T10:00:00.000+08:00", output)
                self.assertIn("…", output)
                if flags:
                    report = json.loads(output)
                    self.assertEqual(report["file"], "…")
                    self.assertEqual(report["stats"]["tool_calls_by_name"], {"spawn_agent": 1, "…": 1})
                    first, second = report["findings"]
                    self.assertEqual((first["message"], first["task"], first["model"]), ("…", "…", "…"))
                    self.assertEqual((second["rule"], second["line"], second["message"], second["interrupted"]),
                                     ("USER_NUDGE", 3, "…", False))

    def test_rollout_user_provenance_and_named_sleep(self):
        def user_message(ts, *parts):
            return {"timestamp": ts, "ordinal": 1, "type": "response_item", "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text} for _, text in parts],
                "internal_chat_message_metadata_passthrough": {
                    "content_item_metadata": [{"provenance": {"type": kind}} for kind, _ in parts],
                },
            }}

        reply = "<send_user_message_question_reply>\n%s\n</send_user_message_question_reply>" % json.dumps([
            {"questionItemId": "q", "question": "Report progress or continue?", "answer": "Continue"},
        ])
        call = self._raw_call("2026-11-30T02:00:00Z", "sleep", {"duration_ms": 43200000}, "a")
        call["payload"]["namespace"] = "clock"
        rows = [
            user_message("2026-11-30T01:59:57Z",
                         ("agents_md", "# AGENTS.md instructions\nCheck status"),
                         ("harness", "<environment_context>…</environment_context>")),
            user_message("2026-11-30T01:59:58Z", ("harness", "Check status"), ("user", reply)),
            {"timestamp": "2026-11-30T01:59:58Z", "type": "event_msg", "payload": {
                "type": "item_completed",
                "item": {"type": "UserMessage", "content": [{"type": "Text", "text": reply}]},
            }},
            user_message("2026-11-30T01:59:59Z", ("user", "<b>Confirmed</b>")),
            call,
            {"timestamp": "2026-11-30T10:00:00Z", "type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "a", "output": "Sleep interrupted by new input.",
            }},
            user_message("2026-11-30T10:00:00.04Z", ("user", "Any update?")),
            user_message("2026-11-30T10:00:04Z", ("user", "Any update on the example?")),
        ]
        events = lt.load_codex_events(self.write_raw(rows))
        self.assertEqual([e.text for e in events if e.kind == "user"],
                         ["Continue", "<b>Confirmed</b>", "Any update?", "Any update on the example?"])
        findings, stats = lt.audit_events(events, self.Opt)
        self.assertEqual(stats["tool_calls_by_name"]["clock.sleep"], 1)
        self.assertEqual(self.rules(findings, "LONG_SLEEP")[0]["requested_s"], 43200)
        self.assertEqual([(f["line"], f["severity"], f["interrupted"])
                          for f in self.rules(findings, "USER_INTERRUPT")], [(7, "中", True)])
        self.assertEqual([(f["line"], f["severity"], f["interrupted"])
                          for f in self.rules(findings, "USER_NUDGE")], [(8, "中", False)])
        self.assertIs(self.rules(findings, "USER_NUDGE")[0]["after_silence"], True)
        self.assertEqual(stats["user_interrupts"], 1)
        self.assertEqual(stats["user_nudges"], 1)

    def test_agy_paired_running_observation(self):
        def row(step, stamp, typ, status="DONE", **fields):
            source = {"USER_INPUT": "USER_EXPLICIT", "SYSTEM_MESSAGE": "SYSTEM"}.get(typ, "MODEL")
            return dict(fields, step_index=step, created_at="2026-11-30T%sZ" % stamp,
                        source=source, type=typ, status=status)

        path = self.write_raw([
            row(20, "02:19:19", "PLANNER_RESPONSE", tool_calls=[
                {"name": "read_file", "args": {"Path": "example.txt"}},
                {"name": "run_command", "args": {"CommandLine": "python example.py", "WaitMsBeforeAsync": 10000}},
            ]),
            row(21, "02:19:28", "GENERIC", content="example contents"),
            row(22, "02:19:28", "GENERIC", "RUNNING",
                content="Command is running as a background task with task id: example/task-1\npython example.py"),
            row(23, "02:19:39", "PLANNER_RESPONSE", content="Started the example"),
            row(24, "02:51:03", "USER_INPUT", content=(
                "<USER_REQUEST>Any update?</USER_REQUEST><ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>")),
            row(25, "02:51:03", "PLANNER_RESPONSE", tool_calls=[]),
            row(26, "02:51:38", "SYSTEM_MESSAGE",
                content='[Message] Task id "example/task-1" was canceled with result: example'),
        ])
        events = lt.load_events(path)
        calls = [e for e in events if e.kind == "tool_call"]
        self.assertEqual([(e.line, e.tool, e.category) for e in calls],
                         [(20, "read_file", "other"), (22, "run_command", "shell")])
        self.assertEqual([(e.line, e.status) for e in events if e.kind == "tool_output"],
                         [(21, "done"), (26, "cancelled")])
        self.assertEqual([e.text for e in events if e.kind == "user"], ["Any update?"])
        findings, stats = lt.audit_events(events, self.Opt)
        hung, nudge = findings
        self.assertEqual((hung["rule"], hung["line"], hung["duration_s"], hung["observation_end_line"]),
                         ("LONG_CALL", 22, 1895.0, 24))
        self.assertFalse(hung["returned"])
        self.assertEqual((nudge["rule"], nudge["line"], nudge["gap_s"]), ("USER_NUDGE", 24, 1884.0))
        self.assertEqual(nudge["severity"], "中")
        self.assertIs(nudge["after_silence"], True)
        self.assertEqual(stats["spawn_calls"], 0)
        self.assertEqual(stats["user_interrupts"], 0)

    def test_mapping_normalizes_tool_categories_and_spawn_args(self):
        example = os.path.join(ROOT, "formats", "example-mapping.json")
        path = self.write_raw([
            {"record": {"at": "2026-11-30T02:00:00Z", "number": 4}, "event": "invoke",
             "detail": {"tool": "Pause", "parameters": {"duration_ms": 3600000}, "id": "a"}},
            {"record": {"at": "2026-11-30T02:00:01Z", "number": 5}, "event": "invoke",
             "detail": {"tool": "Delegate", "parameters": {"engine": "example", "label": "agent"}, "id": "b"}},
            {"record": {"at": "2026-11-30T02:00:02Z", "number": 6}, "event": "invoke",
             "detail": {"tool": "Delegate", "parameters": {"engine": "example", "effort_level": "high"}, "id": "c"}},
        ])
        cmd = [PY, "-X", "utf8", LT, "audit", "--json", "--redact", "--format", "mapping:" + example, path]
        report = json.loads(subprocess.run(cmd, capture_output=True, check=True).stdout)
        self.assertEqual([(f["rule"], f["line"]) for f in report["findings"]],
                         [("LONG_SLEEP", 4), ("SPAWN_NO_EFFORT", 5)])
        self.assertEqual(report["stats"]["spawn_calls"], 2)
        findings, _ = lt.audit_events(lt.load_events(path, "mapping:" + example), self.Opt)
        missing, = self.rules(findings, "SPAWN_NO_EFFORT")
        self.assertIn("effort_level", missing["message"])
        self.assertNotIn("reasoning_effort", missing["message"])
        with open(example, encoding="utf-8") as src:
            mapping = json.load(src)
        mapping["spawn"]["effort_supported"] = False
        findings, stats = lt.audit_events(lt.load_events(path, "mapping:" + self.write_raw([mapping])), self.Opt)
        self.assertEqual([f["rule"] for f in findings], ["LONG_SLEEP"])
        self.assertEqual(stats["spawn_calls"], 2)

    def test_events_cli_and_format_diagnostics(self):
        p = self.write_raw([
            self._raw_call("2026-11-30T02:00:00Z", "clock.sleep", {"example": "private-argument"}, "private-id"),
        ])
        cmd = [PY, "-X", "utf8", LT]
        output = subprocess.run(cmd + ["events", p, "--redact"], capture_output=True, check=True).stdout
        event = json.loads(output)
        self.assertEqual((event["schema"], event["kind"], event["tool"], event["category"], event["line"]),
                         ("lt-event/1", "tool_call", "clock.sleep", "sleep", 1))
        self.assertEqual(event["args"], {"redacted": "…"})
        self.assertEqual(event["call_id"], "…")
        unknown = self.write_raw([{"unrecognized": "private-content"}])
        result = subprocess.run(cmd + ["audit", unknown, "--redact"], capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--format", result.stderr)
        self.assertNotIn(os.path.basename(unknown), result.stderr)
        formats = subprocess.run(cmd + ["audit", "--list-formats"], capture_output=True,
                                 encoding="utf-8", check=True).stdout.splitlines()
        self.assertTrue({"auto", "codex", "agy", "deepseek", "mapping:<文件>"} <= set(formats))

    def test_user_nudge_after_silence_or_pending_long_call(self):
        start = lt.parse_ts("2026-11-30T02:00:00Z")

        def event(seconds, line, kind, **fields):
            return lt.Event(start + lt.dt.timedelta(seconds=seconds), line, kind, **fields)

        events = [
            event(0, 1, "assistant"),
            event(1800, 2, "user", text="Any update?"),
            event(1900, 3, "tool_call", tool="shell", category="shell", call_id="x", status="running"),
            event(3799, 4, "assistant"),
            event(3800, 5, "user", text="Any update?"),
            event(4000, 6, "tool_output", call_id="x", output="ok"),
            event(4001, 7, "assistant"),
            event(4002, 8, "user", text="Any update?"),
        ]
        findings, _ = lt.audit_events(events, self.Opt)
        self.assertEqual([(f["line"], f["severity"], f.get("after_silence"), f["gap_s"])
                          for f in self.rules(findings, "USER_NUDGE")],
                         [(2, "中", True, 1800.0), (5, "中", True, 1.0), (8, "低", None, 1.0)])
        self.assertEqual(self.rules(findings, "LONG_CALL")[0]["observation_end_line"], 5)

    def test_spawn_calls_do_not_report_long_call(self):
        start = lt.parse_ts("2026-11-30T02:00:00Z")
        end = start + lt.dt.timedelta(seconds=1801)
        events = [
            lt.Event(start, 1, "tool_call", "spawn_agent", "spawn", {}, "pending"),
            lt.Event(start, 2, "tool_call", "spawn_agent", "spawn", {}, "completed"),
            lt.Event(end, 3, "tool_output", call_id="completed", output="ok"),
        ]
        findings, stats = lt.audit_events(events, self.Opt)
        self.assertFalse(self.rules(findings, "LONG_CALL"))
        self.assertEqual(stats["spawn_calls"], 2)

    def test_deepseek_v4_compressed_calls_and_source_filter(self):
        backend = lt._zstd_backend()
        if backend is None:
            self.skipTest("no existing Zstandard backend")
        now_ms = 1764468000000

        def row(kind, seq, data, **fields):
            return dict(fields, type=kind, seq=seq, time=now_ms + seq, data=data)

        def result(seq, source, output):
            return row("tool/result", seq, {"message": {
                "toolCallId": "shell-1", "content": [{"type": "text", "text": output}], "isError": False,
            }}, sourceEventSeqs=[source])

        records = [
            {"type": "session", "version": 4, "id": "private-session", "createdAt": now_ms},
            row("user/message", 1, {"source": {"kind": "runtime-context"}, "content": [{"text": "status seed"}]}),
            row("user/message", 2, {"source": {"kind": "user"}, "content": [{"text": "synthetic user text"}]}),
            row("tool/call", 3, {"name": "pwsh", "callId": "shell-1",
                                 "arguments": '{"command":"Start-Sleep -Seconds 400 # private-command"}'}),
            result(4, 1, "synthetic replay"),
            result(5, 3, "private-result"),
            row("tool/call", 6, {"name": "subagent", "callId": "spawn-1",
                                 "arguments": '{"model":"private-model","reasoning_effort":"high"}'}),
            row("tool/call", 7, {"name": "subagent_fork", "callId": "fork-1", "arguments": "{}"}),
            row("assistant/message", 8, {"message": {"content": [{"text": "private-assistant"}]}}),
        ]
        raw = "".join(json.dumps(value) + "\n" for value in records).encode("utf-8")
        name, decoder = backend
        if name == "compression.zstd":
            packed = decoder.compress(raw)
        elif name == "zstandard":
            packed = decoder.ZstdCompressor().compress(raw)
        else:
            packed = subprocess.run([decoder, "-c"], input=raw, capture_output=True, check=True).stdout
        with tempfile.TemporaryDirectory(prefix="lt-deepseek-") as folder:
            log = Path(folder) / "private-log.jsonl.zstd"
            log.write_bytes(packed)
            events = lt.load_events(log, "deepseek")
            self.assertEqual([(e.line, e.kind) for e in events],
                             [(3, "user"), (4, "tool_call"), (6, "tool_output"), (7, "tool_call"),
                              (8, "tool_call"), (9, "assistant")])
            self.assertEqual(events[2].status, "done")
            self.assertEqual(events[2].output, "private-result")
            self.assertEqual((events[2].ts - events[1].ts).total_seconds(), 0.002)
            out = subprocess.run([PY, "-X", "utf8", LT, "audit", str(log), "--json", "--redact"],
                                 capture_output=True, check=True)
            self.assertNotIn(b"private-", out.stdout)
            report = json.loads(out.stdout)
            self.assertEqual(report["stats"]["tool_calls"], 3)
            self.assertEqual(report["stats"]["user_messages"], 1)
            self.assertEqual(report["stats"]["spawn_calls"], 2)
            self.assertEqual([(f["rule"], f["requested_s"]) for f in report["findings"]], [("LONG_SLEEP", 400)])

    def test_deepseek_error_without_decoder(self):
        with tempfile.TemporaryDirectory(prefix="lt-deepseek-no-decoder-") as folder:
            log = Path(folder) / "private-synthetic.zstd"
            log.write_bytes(lt._ZSTD_MAGIC)
            error = io.StringIO()
            with patch("lt._zstd_backend", return_value=None), redirect_stderr(error), redirect_stdout(io.StringIO()):
                code = lt.main(["audit", str(log), "--json", "--redact"])
            self.assertEqual(code, 2)
            self.assertIn("Zstandard", error.getvalue())
            self.assertNotIn(log.name, error.getvalue())


    def test_grok_telemetry_with_chat_companion(self):
        directory = Path(tempfile.mkdtemp(prefix="lt-grok-test-"))
        telemetry = directory / "events.jsonl"
        chat = directory / "chat_history.jsonl"
        rows = [
            {"ts": "2026-01-01T01:00:00Z", "type": "turn_started", "turn_number": 0,
             "conversation_message_count": 2},
            {"ts": "2026-01-01T01:00:08Z", "type": "tool_completed", "tool_name": "run_terminal_command",
             "duration_ms": 4000, "tool_call_id": "background", "outcome": "success"},
            {"ts": "2026-01-01T01:00:08.100Z", "type": "tool_completed",
             "tool_name": "get_command_or_subagent_output", "duration_ms": 50,
             "tool_call_id": "poll", "outcome": "success"},
            {"ts": "2026-01-01T01:00:09Z", "type": "turn_started", "turn_number": 2,
             "conversation_message_count": 5},
        ]
        companion = [
            {"type": "system", "content": "synthetic initial instructions"},
            {"type": "user", "content": [{"type": "text", "text": "Data ready"}]},
            {"type": "assistant", "tool_calls": [
                {"id": "background", "name": "run_terminal_command", "arguments": '{"command":"sleep 400"}'},
                {"id": "poll", "name": "get_command_or_subagent_output", "arguments": '{"timeout_ms":500}'},
            ]},
            {"type": "tool_result", "tool_call_id": "background", "content": "test output"},
            {"type": "user", "content": "test generated user input", "synthetic_reason": "fixture"},
            {"type": "user", "content": "status please", "prompt_index": 2},
        ]
        for path, records in ((telemetry, rows), (chat, companion)):
            path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        events = lt.load_grok_events(str(telemetry))
        self.assertEqual([(event.kind, event.line) for event in events], [
            ("user", 1), ("tool_call", 2), ("tool_output", 2), ("tool_call", 3),
            ("tool_output", 3), ("user", 4),
        ])
        self.assertEqual((events[2].ts - events[1].ts).total_seconds(), 4)
        self.assertEqual(events[2].status, "success")
        self.assertEqual(events[3].args["timeout_ms"], 500)
        findings, stats = lt.audit_events(events, self.Opt)
        self.assertEqual((stats["tool_calls"], stats["user_messages"], stats["wait_calls"],
                          stats["short_wait_calls"], stats["sleep_requested_s"]), (2, 2, 1, 1, 400))
        self.assertEqual([(f["rule"], f["line"]) for f in findings], [("LONG_SLEEP", 2), ("USER_NUDGE", 4)])
        completed = subprocess.run([PY, LT, "audit", str(telemetry), "--json", "--redact"],
                                   capture_output=True, timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(completed.stdout)
        self.assertEqual(report["stats"]["tool_calls"], 2)
        self.assertEqual(report["file"], "…")

class WakeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lt-wake-")
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        self.d = temp.name
        os.chdir(self.d)
        self.home = Path(self.d, "home")
        home_env = patch.dict(os.environ, {"LT_HOME": str(self.home)})
        home_env.start()
        self.addCleanup(home_env.stop)
        self.created = lt.dt.datetime(2025, 1, 1, tzinfo=lt.dt.timezone.utc)

    def wait_args(self, wake_id, backend="none", extra=()):
        return ["wait-until", "--in", "2m", "--task", "LT-03", "--resume", "接续实验",
                "--id", wake_id, "--register", backend] + list(extra)

    def record_path(self, wake_id, legacy=False):
        home = Path(self.d, ".lt") if legacy else self.home
        return home / "wakes" / (wake_id + ".json")

    def record(self, wake_id, legacy=False):
        return json.loads(self.record_path(wake_id, legacy).read_text(encoding="utf-8"))

    def legacy_record(self, wake_id, **fields):
        record = self.record(wake_id)
        record.update(schema="lt-wake/1", **fields)
        path = self.record_path(wake_id, legacy=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")

    def test_pending_provenance_and_at(self):
        args = ["wait-until", "--at", "2035-12-03T09:00+08:00", "--task", "LT-02",
                "--resume", "继续", "--register", "none", "--id", "at-1", "--session", "thread-1"]
        rc, out, err = run_lt(["run", "--timeout", "10s", "--", PY, LT] + args, self.d)
        self.assertEqual(rc, 0, err)
        self.assertIn("本轮请结束", out)
        record = self.record("at-1")
        self.assertEqual(record["schema"], "lt-wake/2")
        self.assertEqual(record["scheduled_at"], "2035-12-03T01:00:00.000000+00:00")
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["source"]["session"], "thread-1")
        with open(record["source"]["receipt"], encoding="utf-8") as f:
            self.assertEqual(json.load(f)["status"], "ok")
        rc, out, err = run_lt(["wakes", "--json"], self.d)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), [record])
        rc, _, err = run_lt(["wake", "at-1"], self.d)
        self.assertEqual(rc, 2)
        self.assertIn("尚未到唤醒时间", err)
        self.assertIn(lt.iso(lt.parse_ts(record["scheduled_at"]).astimezone()), err)

    def test_invalid_and_duplicate_requests(self):
        args = [
            ["wake", "../escape"],
            ["wake", "--cancel", "con"],
            ["wake", "--cancel", "bad*"],
            ["wake", "nonexistent"],
            self.wait_args("invalid-time") + ["--at", "2035-01-02T03:04Z"],
            ["wait-until", "--at", "2035-01-02T03:04", "--task", "LT-02", "--resume", "x"],
            ["wait-until", "--at", "2025-01-02T03:04+00:75", "--task", "LT-02", "--resume", "x"],
            ["wait-until", "--in", "0s", "--task", "LT-02", "--resume", "x"],
        ]
        for argv in args:
            with self.subTest(argv=argv):
                self.assertEqual(run_lt(argv, self.d)[0], 2)
        self.assertFalse(Path(self.d, ".lt").exists())
        self.assertFalse(self.home.exists())
        self.assertEqual(run_lt(self.wait_args("same"), self.d)[0], 0)
        before = self.record("same")
        self.assertEqual(run_lt(self.wait_args("same"), self.d)[0], 2)
        self.assertEqual(self.record("same"), before)

    def test_registration_reports_absolute_path_and_both_sources(self):
        rc, out, err = run_lt(self.wait_args("reported"), self.d)
        self.assertEqual(rc, 0, err)
        self.assertIn(str(self.record_path("reported").resolve()), out)
        self.assertIn("LT_HOME 来源：环境变量", out)
        default = Path(self.d, "mock-default")
        with patch.dict(os.environ, {"LT_HOME": ""}), patch.object(lt, "_wake_home", return_value=str(default)), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(lt.main(self.wait_args("default-source")), 0)
        self.assertIn(str(default / "wakes/default-source.json"), output.getvalue())
        self.assertIn("LT_HOME 来源：默认 ~/.lt", output.getvalue())

    def test_home_fields_are_written_and_remain_optional_on_read(self):
        self.assertEqual(run_lt(self.wait_args("provenance"), self.d)[0], 0)
        record = self.record("provenance")
        self.assertEqual(record.pop("home"), str(self.home.resolve()))
        self.assertEqual(record.pop("home_source"), "env")
        self.record_path("provenance").write_text(json.dumps(record), encoding="utf-8")
        rc, out, err = run_lt(["wakes", "--json"], self.d)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), [record])

    def test_wakes_marks_legacy_directory_for_v2_even_as_explicit_home(self):
        legacy = Path(self.d, ".lt")
        with patch.dict(os.environ, {"LT_HOME": str(legacy)}):
            self.assertEqual(run_lt(self.wait_args("legacy-v2"), self.d)[0], 0)
            rc, out, err = run_lt(["wakes"], self.d)
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.splitlines()[0].startswith("[lt] LT_HOME："))
        self.assertIn("legacy-v2（无执行器）", out)
        rc, out, err = run_lt(["wakes", "--json"], self.d)
        self.assertEqual(rc, 0, err)
        self.assertIn(str(self.home.resolve()), err)
        self.assertTrue(json.loads(out)[0]["_legacy_location"])

    def test_strict_mode_requires_home_before_registration(self):
        with patch.dict(os.environ, {"LT_HOME": "", "LT_HOME_REQUIRED": "1"}):
            rc, _, err = run_lt(self.wait_args("blocked"), self.d)
        self.assertEqual(rc, 2)
        self.assertIn("必须显式设置 LT_HOME", err)
        self.assertFalse(self.home.exists())
        with patch.dict(os.environ, {"LT_HOME_REQUIRED": "1"}):
            self.assertEqual(run_lt(self.wait_args("allowed"), self.d)[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows Task Scheduler time limit")
    def test_windows_custom_timeout_adds_five_minutes_to_task_limit(self):
        with patch.dict(os.environ, {"LT_WAKE_TEST_ONLY": "1"}), \
                patch.object(lt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as execute:
            self.assertEqual(lt.main(self.wait_args("test-time", "windows", ["--on-wake-timeout", "12m30s"])), 0)
        script = base64.b64decode(execute.call_args.args[0][-1]).decode("utf-16le")
        encoded = script.split("FromBase64String('", 1)[1].split("')", 1)[0]
        data = json.loads(base64.b64decode(encoded))
        self.assertEqual(data["execution_limit_seconds"], 1050)
        self.assertIn("-ExecutionTimeLimit (New-TimeSpan -Seconds $data.execution_limit_seconds)", script)

    def test_on_wake_receives_message_session_and_custom_timeout(self):
        Path(self.d, "hook.py").write_text(
            "import json, os\nfrom pathlib import Path\n"
            "keys = ['LT_WAKE_ID', 'LT_WAKE_SESSION', 'LT_WAKE_MESSAGE_FILE']\n"
            "values = [os.environ[key] for key in keys]\n"
            "values.append(Path(values[2]).read_text(encoding='utf-8'))\n"
            "Path('hook.json').write_text(json.dumps(values), encoding='utf-8')\n", encoding="utf-8")
        argv = [PY, "hook.py"]
        command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
        with patch.object(lt, "now", return_value=self.created):
            self.assertEqual(lt.main(self.wait_args("env-test", extra=["--session", "session-8", "--on-wake", command,
                                                                       "--on-wake-timeout", "37s"])), 0)
        rc, _, err = run_lt(["wake", "env-test"], self.d)
        self.assertEqual(rc, 0, err)
        ident, session, filename, message = json.loads(Path(self.d, "hook.json").read_text(encoding="utf-8"))
        self.assertEqual((ident, session, message), ("env-test", "session-8", "[定时唤醒 env-test] 接续实验"))
        self.assertFalse(Path(filename).exists())
        self.assertEqual(last_receipt(self.d)["timeout_s"], 37)

    def test_cron_prints_without_install(self):
        with patch.object(lt, "now", return_value=self.created), patch.object(lt.subprocess, "run") as execute:
            with patch("builtins.print") as output:
                rc = lt.main(self.wait_args("cron-1", "cron"))
        self.assertEqual(rc, 0)
        execute.assert_not_called()
        self.assertEqual(self.record("cron-1")["scheduled_at"], "2025-01-01T00:02:00.000000+00:00")
        cron = output.call_args_list[0].args[0]
        when = (self.created + lt.dt.timedelta(minutes=2)).astimezone()
        self.assertTrue(cron.startswith("%s %s %s %s * cd " % (when.minute, when.hour, when.day, when.month)))
        self.assertIn(" wake cron-1 --scheduled-home ", cron)
        self.assertIn(self.record("cron-1")["owner"], cron)
        self.assertIs(output.call_args_list[1].kwargs["file"], sys.stderr)
        self.assertIn(lt._WAKE_CRON_REMINDER, output.call_args_list[1].args[0])
        rc, out, err = run_lt(["wake", "cron-1"], self.d)
        self.assertEqual(rc, 0, err)
        self.assertIn(lt._WAKE_CRON_REMINDER, out)

    def test_fire_only_once_with_on_wake_receipt(self):
        command = [PY, "-c", "from pathlib import Path; p=Path('marker.txt'); "
                   "p.write_text((p.read_text() if p.exists() else '') + 'fired')"]
        on_wake = subprocess.list2cmdline(command) if os.name == "nt" else lt.shlex.join(command)
        with patch.object(lt, "now", return_value=self.created):
            self.assertEqual(lt.main(self.wait_args("fire-1", extra=["--on-wake", on_wake])), 0)
        rc, out, err = run_lt(["wakes"], self.d)
        self.assertEqual(rc, 0, err)
        self.assertIn("missed", out)
        self.assertEqual(self.record("fire-1")["status"], "missed")
        argv = [PY, LT, "wake", "fire-1"]
        with subprocess.Popen(argv, cwd=self.d, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first:
            rc, _, err = run_lt(argv[2:], self.d)
            self.assertEqual(rc, 0, err)
            _, err = first.communicate(timeout=15)
            self.assertEqual(first.returncode, 0, err)
        record = self.record("fire-1")
        self.assertEqual(record["status"], "fired")
        self.assertIsNotNone(record["missed_at"])
        self.assertEqual(record["on_wake_exit_code"], 0)
        self.assertEqual(Path(self.d, "marker.txt").read_text(), "fired")
        with open(record["on_wake_receipt"], encoding="utf-8") as f:
            receipt = json.load(f)
        self.assertEqual(receipt["timeout_s"], 600)
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(len(list(Path(self.d, ".lt", "receipts").glob("*.json"))), 1)

    def test_cancel_is_idempotent_and_blocks_fire(self):
        rc, _, err = run_lt(self.wait_args("cancel-1"), self.d)
        self.assertEqual(rc, 0, err)
        self.assertEqual(run_lt(["wake", "--cancel", "cancel-1"], self.d)[0], 0)
        record = self.record("cancel-1")
        self.assertEqual(record["status"], "cancelled")
        self.assertEqual(run_lt(["wake", "--cancel", "cancel-1"], self.d)[0], 0)
        self.assertEqual(run_lt(["wake", "cancel-1"], self.d)[0], 0)
        self.assertEqual(self.record("cancel-1"), record)

    def test_windows_scheduler_payload_and_test_scope(self):
        with patch.object(lt, "_wake_lock", side_effect=lt.contextlib.nullcontext), \
                patch.object(lt, "IS_WIN", True), patch.dict(os.environ, {"LT_WAKE_TEST_ONLY": "1"}), \
                patch.object(lt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as execute:
            self.assertEqual(lt.main(self.wait_args("test-task", "windows")), 0)
            argv = execute.call_args.args[0]
            script = base64.b64decode(argv[-1]).decode("utf-16le")
            encoded_data = script.split("FromBase64String('", 1)[1].split("')", 1)[0]
            data = json.loads(base64.b64decode(encoded_data))
            record = self.record("test-task")
            self.assertEqual(data["name"], "lt-wake-test-task")
            self.assertEqual(data["owner"], "lt wake owner " + record["owner"])
            self.assertEqual(os.path.realpath(data["cwd"]), os.path.realpath(self.d))
            self.assertIn("wake test-task", data["arguments"])
            self.assertIn("--scheduled-home", data["arguments"])
            self.assertIn("--scheduled-owner " + record["owner"], data["arguments"])
            self.assertTrue(data["test_only"])
            self.assertIn("InvariantCulture", script)
            self.assertIn("([datetime]$start.LocalDateTime)", script)
            self.assertIn("Get-ScheduledTask -TaskPath '\\' -TaskName $name", script)
            self.assertEqual(lt.main(self.wait_args("ordinary-task", "windows")), 2)
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(lt.main(["wake", "--cancel", "test-task"]), 0)
            script = base64.b64decode(execute.call_args.args[0][-1]).decode("utf-16le")
            self.assertIn("$task.Description -cne $data.owner", script)
            self.assertIn("Unregister-ScheduledTask -TaskPath '\\' -TaskName $name", script)
            self.assertEqual(self.record("test-task")["status"], "cancelled")

    def test_failed_registration_and_cleanup_retry(self):
        wake_id = "test-retry"
        with patch.object(lt, "_wake_lock", side_effect=lt.contextlib.nullcontext), \
                patch.object(lt, "IS_WIN", True), \
                patch.object(lt, "_windows_wake_task", side_effect=[
                    OSError("register error"), OSError("rollback error"), OSError("cancel error"), None,
                ]) as schedule:
            self.assertEqual(lt.main(self.wait_args(wake_id, "windows")), 2)
            record = self.record(wake_id)
            self.assertEqual(record["registration_status"], "failed")
            self.assertEqual(record["cleanup_error"], "rollback error")
            self.assertEqual(lt.main(["wake", wake_id]), 2)
            self.assertEqual(lt.main(["wake", "--cancel", wake_id]), 2)
            self.assertEqual(self.record(wake_id), dict(record, cleanup_error="cancel error"))
            self.assertEqual(lt.main(["wake", "--cancel", wake_id]), 0)
        self.assertEqual(self.record(wake_id)["status"], "cancelled")
        self.assertEqual([call.kwargs["register"] for call in schedule.call_args_list], [True, False, False, False])

    def test_global_discovery_here_and_legacy(self):
        other = Path(self.d, "other")
        other.mkdir()
        with patch.object(lt, "now", return_value=self.created):
            self.assertEqual(lt.main(self.wait_args("global")), 0)
            self.assertEqual(lt.main(self.wait_args("legacy-fire")), 0)
            self.assertEqual(lt.main(self.wait_args("legacy-cancel")), 0)
        for wake_id in ("legacy-fire", "legacy-cancel"):
            self.legacy_record(wake_id)
            self.record_path(wake_id).unlink()
        self.assertEqual(run_lt(self.wait_args("other"), other)[0], 0)
        rc, out, err = run_lt(["wakes", "--json"], other)
        self.assertEqual(rc, 0, err)
        self.assertEqual({r["id"] for r in json.loads(out)}, {"global", "other"})
        rc, out, err = run_lt(["wakes", "--here", "--json"], other)
        self.assertEqual(rc, 0, err)
        self.assertEqual({r["id"] for r in json.loads(out)}, {"other"})
        rc, out, err = run_lt(["wakes", "--here", "--json"], self.d)
        self.assertEqual(rc, 0, err)
        records = {r["id"]: r for r in json.loads(out)}
        self.assertEqual(set(records), {"global", "legacy-fire", "legacy-cancel"})
        self.assertTrue(records["legacy-fire"]["_legacy_location"])
        self.assertNotIn("_legacy_location", records["global"])
        self.assertIn("无执行器", run_lt(["wakes", "--here"], self.d)[1])
        self.assertEqual(run_lt(["wake", "legacy-fire"], other)[0], 2)
        self.assertEqual(run_lt(["wake", "legacy-fire"], self.d)[0], 0)
        self.assertEqual(run_lt(["wake", "--cancel", "legacy-cancel"], self.d)[0], 0)
        self.assertEqual(self.record("legacy-fire", True)["status"], "fired")
        self.assertEqual(self.record("legacy-cancel", True)["status"], "cancelled")
        self.assertEqual(self.record("legacy-cancel", True)["schema"], "lt-wake/1")

    def test_scheduler_owner_and_home_isolate_id_collisions(self):
        wake_id = "test-collision"
        with patch.object(lt, "_wake_lock", side_effect=lt.contextlib.nullcontext), \
                patch.object(lt, "IS_WIN", True), patch.object(lt, "_windows_wake_task") as schedule:
            with patch.object(lt, "now", return_value=self.created):
                self.assertEqual(lt.main(self.wait_args(wake_id, "windows")), 0)
            global_record = self.record(wake_id)
            old_owner = "0" * 32
            self.legacy_record(wake_id, owner=old_owner)
            schedule.reset_mock()
            self.assertEqual(lt.main(["wake", wake_id]), 2)
            self.assertEqual(lt.main(["wake", "--cancel", wake_id]), 2)
            args = ["wake", wake_id, "--scheduled-home", str(self.home), "--scheduled-owner"]
            self.assertEqual(lt.main(args + [old_owner]), 2)
            schedule.assert_not_called()
            with patch.dict(os.environ, {"LT_HOME": str(self.home / "different-home")}):
                self.assertEqual(lt.main(args + [global_record["owner"]]), 0)
            self.assertEqual(schedule.call_args.args[0]["owner"], global_record["owner"])
            self.assertFalse(schedule.call_args.kwargs["register"])
            self.assertEqual(self.record(wake_id)["status"], "fired")
            self.assertEqual(self.record(wake_id, True)["status"], "pending")

    def test_auto_cleanup_after_on_wake_success_and_failure(self):
        with patch.object(lt, "_wake_lock", side_effect=lt.contextlib.nullcontext), \
                patch.object(lt, "IS_WIN", True), patch.object(lt, "_windows_wake_task") as schedule, \
                patch.object(lt, "pid_alive", return_value=True):
            for expected in (0, 7):
                with self.subTest(code=expected):
                    wake_id = "test-run-%d" % expected
                    with patch.object(lt, "now", return_value=self.created):
                        self.assertEqual(lt.main(self.wait_args(wake_id, "windows", ["--on-wake", "dummy"])), 0)
                    schedule.reset_mock()

                    def run(opts, receipt_ready, child_env):
                        self.assertEqual(opts.timeout, "10m")
                        receipt_ready(str(self.home / "run.json"))
                        self.assertEqual(lt.main(["wakes", "--prune"]), 0)
                        schedule.assert_not_called()
                        self.assertIsNone(self.record(wake_id).get("on_wake_finished_at"))
                        return expected

                    with patch.object(lt, "cmd_run", side_effect=run):
                        self.assertEqual(lt.main(["wake", wake_id]), expected)
                    record = self.record(wake_id)
                    self.assertEqual(record["status"], "fired")
                    self.assertEqual(record["registration_status"], "removed")
                    self.assertEqual(record["on_wake_exit_code"], expected)
                    self.assertTrue(schedule.call_args.args[0]["on_wake_finished_at"])
                    self.assertFalse(schedule.call_args.kwargs["register"])
                    self.assertEqual(schedule.call_count, 1)

    def test_missed_grace_and_prune_owner_mismatch(self):
        with patch.object(lt, "_wake_lock", side_effect=lt.contextlib.nullcontext), \
                patch.object(lt, "IS_WIN", True), patch.object(lt, "_windows_wake_task") as schedule:
            with patch.object(lt, "now", return_value=self.created):
                self.assertEqual(lt.main(self.wait_args("test-expire", "windows")), 0)
            record = self.record("test-expire")
            scheduled = lt.parse_ts(record["scheduled_at"])
            schedule.reset_mock()
            with patch.object(lt, "now", return_value=scheduled + lt.dt.timedelta(seconds=119)):
                self.assertEqual(lt.main(["wakes", "--prune"]), 0)
            schedule.assert_not_called()
            self.assertEqual(self.record("test-expire")["status"], "pending")
            with patch.object(lt, "now", return_value=scheduled + lt.dt.timedelta(seconds=120)):
                schedule.side_effect = OSError("owner mismatch")
                self.assertEqual(lt.main(["wakes", "--prune"]), 2)
                self.assertEqual(schedule.call_args.args[0]["owner"], record["owner"])
                self.assertEqual(self.record("test-expire")["status"], "missed")
                self.assertEqual(self.record("test-expire")["registration_status"], "registered")
                self.assertEqual(self.record("test-expire")["cleanup_error"], "owner mismatch")
                schedule.side_effect = None
                self.assertEqual(lt.main(["wakes", "--prune"]), 0)
            self.assertEqual(self.record("test-expire")["registration_status"], "removed")
            self.assertNotIn("cleanup_error", self.record("test-expire"))


class RunnerTest(unittest.TestCase):
    session = "01234567-89ab-cdef-0123-456789abcdef"
    fallback_session = "11234567-89ab-cdef-0123-456789abcdef"

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lt-runner-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "host"
        self.work = self.root / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.env = dict(os.environ, LT_HOME=str(self.home), PYTHONUTF8="1")
        harness = self.home / "runner_test_entry.py"
        harness.write_text(
            "import sys\n"
            "from unittest.mock import patch\n"
            "import lt\n"
            "launch = lt._runner_launch\n"
            "def child(home, action):\n"
            "    return [sys.executable, '-B', __file__, 'runner', '--runner-home', home, action]\n"
            "def no_desktop_notifications(home, record, action='_deliver'):\n"
            "    if action == '_deliver':\n"
            "        return launch(home, record, action)\n"
            "with patch.object(lt, '_runner_command', child), patch.object(lt, '_runner_launch', no_desktop_notifications), \\\n"
            "        patch.object(lt, '_windows_runner_task', return_value=''):\n"
            "    raise SystemExit(lt.main())\n", encoding="utf-8")
        self.env["PYTHONPATH"] = str(Path(LT).parent)
        self.cli = [PY, str(harness)]
        script = self.home / "fake.py"
        script.write_text(
            "import os, sys, json\nfrom pathlib import Path\n"
            "message = sys.stdin.buffer.read().decode('utf-8')\n"
            "with Path('messages.jsonl').open('a', encoding='utf-8') as log:\n"
            "    log.write(json.dumps([sys.argv[1:], message, os.environ['CODEX_HOME']]) + '\\n')\n"
            "if sys.argv[1:] == ['-']:\n"
            "    print(json.dumps({'type': 'thread.started', 'thread_id': '" + self.fallback_session + "'}))\n"
            "    raise SystemExit(0)\n"
            "if 'ALREADY-RAN' in message:\n"
            "    print(json.dumps({'type': 'turn.started'}))\n"
            "    print('thread/resume failed: thread ' + sys.argv[2] + ' already has an active writer')\n"
            "    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message'}}))\n"
            "    raise SystemExit(1)\n"
            "if 'MISMATCHED-ID' in message:\n"
            "    print('thread/resume failed: thread 11234567-89ab-cdef-0123-456789abcdef already has an active writer', file=sys.stderr)\n"
            "    raise SystemExit(1)\n"
            "if 'CONFLICT' in message and not Path('desktop-closed').exists():\n"
            "    print('Error: thread/resume: thread/resume failed: thread ' + sys.argv[2] + ' already has an active writer (code -32600)', file=sys.stderr)\n"
            "    raise SystemExit(1)\n"
            "raise SystemExit(7 if 'FAIL-HOOK' in message else 0)\n", encoding="utf-8")
        self.config = self.home / "runner.json"
        self.config.write_text(json.dumps({"templates": {"default": {"prefix": [PY, str(script)],
                                "codex_home": str(self.home / "codex")}}, "workspaces": {}}), encoding="utf-8")

    def call(self, *argv):
        return subprocess.run([*self.cli, *argv], cwd=self.work, env=self.env, capture_output=True,
                              text=True, encoding="utf-8", timeout=15)

    def add(self):
        result = self.call("runner", "add", str(self.work))
        self.assertEqual(result.returncode, 0, result.stderr)

    def argv(self, ident, message="继续"):
        return ("wait-until", "--register", "runner", "--in", "2m", "--id", ident,
                "--task", "LT-07", "--resume", message, "--session", self.session)

    def due(self, ident, message="继续", late=1, **changes):
        result = self.call(*self.argv(ident, message))
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.work / ".lt/wakes" / (ident + ".json")
        record = json.loads(path.read_text(encoding="utf-8"))
        record.update(scheduled_at=(lt.now() - lt.dt.timedelta(seconds=late)).isoformat(), **changes)
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def finished(self, path):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            record = json.loads(path.read_text(encoding="utf-8"))
            # A Windows worker can still hold its current directory after writing the receipt.
            if "on_wake_exit_code" in record and (not lt.IS_WIN or lt.pid_alive(record.get("wake_pid")) is False):
                return record
            time.sleep(.05)
        self.fail("runner worker did not finish")

    def test_unmonitored_hint_and_host_directory_management(self):
        refused = self.call(*self.argv("unmonitored"))
        self.assertEqual(refused.returncode, 2)
        self.assertIn("该目录未被唤醒执行器监视，请在回执里请主人运行 lt runner add", refused.stderr)
        self.assertFalse((self.work / ".lt").exists())
        self.add()
        self.assertEqual(json.loads(self.call("runner", "list").stdout),
                         {str(self.work): {"template": "default", "deliver": "exec"}})
        self.due("monitored")
        self.assertIn("monitored（执行器监视中）", self.call("wakes").stdout)
        self.assertEqual(self.call("runner", "remove", str(self.work)).returncode, 0)
        self.assertIn("monitored（无执行器）", self.call("wakes").stdout)

    def test_forbidden_hook_and_invalid_session_are_rejected(self):
        self.add()
        forbidden = self.call(*self.argv("hook"), "--on-wake", "echo exploit")
        self.assertEqual(forbidden.returncode, 2)
        self.assertEqual(self.call(*self.argv("bad"), "--session", "invalid").returncode, 2)
        self.due("forged-hook", on_wake="echo exploit")
        self.due("forged-session", source={"session": "invalid"})
        tick = json.loads(self.call("runner", "tick").stdout)
        self.assertEqual({row["id"] for row in tick["errors"]}, {"forged-hook", "forged-session"})
        self.assertFalse((self.work / "messages.jsonl").exists())
        status = [json.loads(line) for line in self.call("runner", "status").stdout.splitlines()]
        self.assertEqual(status[0], tick)
        self.assertEqual({row["id"] for row in status[1:]}, {"forged-hook", "forged-session"})

    def test_overlapping_ticks_preserve_literal_stdin_and_run_once(self):
        self.add()
        prompt = '中文 "双引号"\n& ; $(echo 不执行)'
        path = self.due("overlap", prompt)
        argv = [*self.cli, "runner", "tick"]
        first = subprocess.Popen(argv, cwd=self.work, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        second = self.call("runner", "tick")
        first_stdout, first_stderr = first.communicate(timeout=10)
        self.assertEqual(first.returncode, 0, first_stderr)
        ticks = [json.loads(first_stdout), json.loads(second.stdout)]
        self.assertEqual(sum(len(tick["triggered"]) for tick in ticks), 1)
        record = self.finished(path)
        self.assertEqual(record["status"], "fired")
        self.assertEqual(record["on_wake_exit_code"], 0)
        rows = (self.work / "messages.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]), [["resume", self.session, "-"],
                         "[定时唤醒 overlap] " + prompt, str(self.home / "codex")])
        report = json.loads(Path(record["on_wake_receipt"]).read_text(encoding="utf-8"))
        self.assertFalse(report["shell"])
        self.assertEqual(report["tree"]["orphans_after_exit"], [])

    def test_exec_fired_record_cannot_be_replayed_as_pending(self):
        self.add()
        path = self.due("exec-replay", "只执行一次")
        original = path.read_bytes()
        self.assertEqual(len(self.tick()["triggered"]), 1)
        self.assertEqual(self.finished(path)["on_wake_exit_code"], 0)
        for _ in range(2):
            path.write_bytes(original)
            self.assertFalse(self.tick()["triggered"])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "rejected")
        self.assertEqual(len((self.work / "messages.jsonl").read_text(encoding="utf-8").splitlines()), 1)
        with lt.contextlib.closing(lt._runner_incidents(str(self.home))) as db:
            self.assertEqual(db.execute("SELECT last_result FROM exec_claims").fetchone()[0], "fired")

    def test_late_missed_and_nonzero_exit_are_visible_without_retry(self):
        self.add()
        late = self.due("late", "FAIL-HOOK", late=600)
        old = self.due("old", late=25 * 3600)
        event = json.loads(self.call("runner", "tick").stdout)
        self.assertEqual([row["id"] for row in event["missed"]], ["old"])
        self.assertEqual(self.finished(late)["on_wake_exit_code"], 7)
        self.assertEqual(json.loads(old.read_text(encoding="utf-8"))["status"], "missed")
        self.assertIn("[定时唤醒 late，迟到 10 分钟]", json.loads((self.work / "messages.jsonl").read_text(encoding="utf-8"))[1])
        self.assertFalse(json.loads(self.call("runner", "tick").stdout)["triggered"])
        self.assertIn("续会话退出码 7", self.call("wakes").stdout)

    def test_status_shows_recent_incidents_independently_of_tick_rotation(self):
        self.add()
        path = self.due("failed", "FAIL-HOOK")
        self.due("missed", late=25 * 3600)
        self.due("rejected", on_wake="not an allowed hook")
        stale = dict(workspace=str(self.work), id="stale")
        with patch.object(lt, "IS_WIN", False), patch.object(lt.time, "time", return_value=time.time() - 86401):
            lt._runner_incident(str(self.home), "failed", stale, "expired", "unused")
        self.assertEqual(self.call("runner", "tick").returncode, 0)
        finished = self.finished(path)
        (self.home / "runner.log").write_bytes(b"x" * lt._RUNNER_LOG_SEGMENT)
        latest = json.loads(self.call("runner", "tick").stdout)
        status = [json.loads(line) for line in self.call("runner", "status").stdout.splitlines()]
        self.assertEqual(status[0], latest)
        incidents = {row["kind"]: row for row in status[1:]}
        self.assertEqual(set(incidents), {"failed", "missed", "rejected"})
        self.assertEqual(incidents["failed"]["reason"], "续会话退出码 7")
        self.assertEqual(incidents["failed"]["receipt"], finished["on_wake_receipt"])

    def test_malformed_record_is_rejected_once_and_shown_in_wakes(self):
        self.add()
        file = self.due("broken")
        file.write_text("{", encoding="utf-8")
        first = json.loads(self.call("runner", "tick").stdout)
        self.assertEqual([item["id"] for item in first["errors"]], ["broken"])
        record = json.loads(file.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "rejected")
        self.assertTrue(record["rejection_reason"])
        self.assertFalse(json.loads(self.call("runner", "tick").stdout)["errors"])
        self.assertIn("rejected  broken", self.call("wakes").stdout)

    def tick(self):
        result = self.call("runner", "tick")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def force_conflict_due(self, path, expired=False):
        blocked = json.loads(path.read_text(encoding="utf-8"))
        blocked["next_attempt_at"] = blocked["conflict_since"]
        if expired:
            blocked["conflict_deadline"] = blocked["conflict_since"]
        blocked.pop("on_wake_exit_code")
        path.write_text(json.dumps(blocked), encoding="utf-8")

    def test_conflict_blocks_then_retries_when_due_and_fires_after_release(self):
        self.add()
        path = self.due("conflict", "CONFLICT")
        self.tick()
        first = self.finished(path)
        self.assertEqual(first["status"], "blocked")
        self.assertEqual(first["conflict_attempts"], 1)
        self.assertAlmostEqual((lt.parse_ts(first["conflict_deadline"]) -
                                lt.parse_ts(first["conflict_since"])).total_seconds(), 6 * 3600)
        self.assertAlmostEqual((lt.parse_ts(first["next_attempt_at"]) -
                                lt.parse_ts(first["conflict_since"])).total_seconds(), 300)
        self.assertIn("blocked（会话被桌面版占用，第 1 次，下次", self.call("wakes").stdout)
        rows = [json.loads(line) for line in self.call("runner", "status").stdout.splitlines()]
        self.assertEqual([(r["kind"], r["id"]) for r in rows[1:]], [("blocked", "conflict")])
        self.assertFalse(self.tick()["triggered"])
        self.force_conflict_due(path)
        self.tick()
        second = self.finished(path)
        self.assertEqual(second["conflict_attempts"], 2)
        self.assertEqual(second["conflict_since"], first["conflict_since"])
        with lt.contextlib.closing(lt._runner_incidents(str(self.home))) as db:
            self.assertEqual(db.execute("SELECT kind FROM incidents").fetchall()[0][0], "blocked")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM incidents").fetchone()[0], 1)
        (self.work / "desktop-closed").touch()
        self.force_conflict_due(path)
        first_tick = subprocess.Popen([*self.cli, "runner", "tick"], cwd=self.work, env=self.env,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        second_tick = self.tick()
        stdout, stderr = first_tick.communicate(timeout=10)
        self.assertEqual(first_tick.returncode, 0, stderr)
        self.assertEqual(len(json.loads(stdout)["triggered"]) + len(second_tick["triggered"]), 1)
        resumed = self.finished(path)
        self.assertEqual((resumed["status"], resumed["on_wake_exit_code"]), ("fired", 0))
        self.assertEqual(len((self.work / "messages.jsonl").read_text(encoding="utf-8").splitlines()), 3)

    def test_notify_deadline_marks_failed_without_another_command(self):
        self.add()
        path = self.due("expired", "CONFLICT")
        self.tick()
        self.assertEqual(self.finished(path)["status"], "blocked")
        self.force_conflict_due(path, expired=True)
        self.assertFalse(self.tick()["triggered"])
        failed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["failure_reason"], "会话被桌面版占用，已超过等待时限")
        self.assertEqual(len((self.work / "messages.jsonl").read_text(encoding="utf-8").splitlines()), 1)
        self.assertIn(failed["failure_reason"], self.call("runner", "status").stdout)

    def test_only_startup_stderr_of_the_requested_session_is_retryable(self):
        self.add()
        first = self.due("already-ran", "ALREADY-RAN")
        second = self.due("mismatched-id", "MISMATCHED-ID")
        self.tick()
        for path in (first, second):
            self.assertEqual(self.finished(path)["status"], "failed")
        self.assertFalse(self.tick()["triggered"])
        self.assertFalse(self.tick()["triggered"])
        self.assertEqual(len((self.work / "messages.jsonl").read_text(encoding="utf-8").splitlines()), 2)
        stream = lt._RunnerOutput(self.session)
        stream.stderr(("thread/resume failed: thread " + self.session + " already has an active writer").encode())
        stream.stdout(b'{"type":"item.started"}')
        self.assertTrue(stream.conflict and stream.started)

    def test_conflict_attempt_ceiling_prefers_template_and_applies_policy(self):
        self.add()
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["conflict_max_attempts"] = 5
        config["templates"]["default"]["conflict_max_attempts"] = 1
        self.config.write_text(json.dumps(config), encoding="utf-8")
        path = self.due("at-cap", "CONFLICT")
        self.tick()
        self.assertEqual(self.finished(path)["conflict_attempts"], 1)
        self.assertFalse(self.tick()["triggered"])
        failed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(failed["status"], "failed")
        self.assertIn("次数上限", failed["failure_reason"])

    def test_fallback_uses_template_policy_and_literal_stdin(self):
        self.add()
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["on_conflict"] = "notify"
        config["conflict_retry"] = "20m"
        config["conflict_wait"] = "2h"
        config["templates"]["default"].update(on_conflict="new_session", conflict_retry="3m", conflict_wait="10m")
        self.config.write_text(json.dumps(config), encoding="utf-8")
        prompt = 'CONFLICT "双引号" & $(touch injected)\n继续'
        path = self.due("fallback", prompt, task="独立任务")
        self.tick()
        blocked = self.finished(path)
        since = lt.parse_ts(blocked["conflict_since"])
        self.assertEqual((lt.parse_ts(blocked["next_attempt_at"]) - since).total_seconds(), 180)
        self.assertEqual((lt.parse_ts(blocked["conflict_deadline"]) - since).total_seconds(), 600)
        self.force_conflict_due(path, expired=True)
        self.assertEqual(len(self.tick()["triggered"]), 1)
        record = self.finished(path)
        self.assertEqual((record["status"], record["on_wake_exit_code"]), ("fired", 0))
        self.assertEqual(record["fallback_session"], self.fallback_session)
        resume, fallback = (json.loads(line) for line in (self.work / "messages.jsonl").read_text(
            encoding="utf-8").splitlines())
        self.assertEqual(resume[0], ["resume", self.session, "-"])
        self.assertEqual(fallback[0], ["-"])
        self.assertEqual(resume[2], fallback[2])
        self.assertIn("原会话 " + self.session, fallback[1])
        self.assertIn("任务：独立任务", fallback[1])
        self.assertIn("醒来要做的事：" + prompt, fallback[1])
        self.assertIn("原定时间：", fallback[1])
        self.assertIn(str(self.work / ".lt/receipts"), fallback[1])
        self.assertTrue(fallback[1].endswith("先运行 `lt last -n 5` 和 `lt wakes --here` 了解上一轮停在哪里。"))
        self.assertFalse((self.work / "injected").exists())
        self.assertIn(self.fallback_session, self.call("runner", "status").stdout)

    def test_bad_record_prefix_is_kept_only_in_host_database(self):
        self.add()
        path = self.due("bad-bytes")
        bad = b"\xff" + b"unparseable example " * 300
        path.write_bytes(bad)
        self.tick()
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "rejected")
        self.assertNotIn("unparseable example", path.read_text(encoding="utf-8"))
        with lt.contextlib.closing(lt._runner_incidents(str(self.home))) as db:
            raw = db.execute("SELECT raw_prefix_b64 FROM rejected_payloads WHERE id = ?", ("bad-bytes",)).fetchone()
            self.assertEqual(lt.base64.b64decode(raw[0]), bad[:4096])
        self.assertFalse(self.tick()["errors"])

    def test_hard_link_reject_does_not_touch_target_or_repeat(self):
        self.add()
        ordinary = self.due("ordinary", late=-60)
        target = self.root / "outside.json"
        target.write_bytes(b"outside")
        forged = ordinary.with_name("forged-link.json")
        os.link(target, forged)
        first = json.loads(self.call("runner", "tick").stdout)
        self.assertEqual([item["id"] for item in first["errors"]], ["forged-link"])
        self.assertEqual(target.read_bytes(), b"outside")
        self.assertTrue(os.path.samefile(target, forged))
        self.assertFalse(json.loads(self.call("runner", "tick").stdout)["errors"])
        status = [json.loads(line) for line in self.call("runner", "status").stdout.splitlines()]
        self.assertEqual([item["id"] for item in status[1:]], ["forged-link"])

    def test_session_requires_lowercase_uuid_with_exact_separator_positions(self):
        self.add()
        deceptive = "a" * 36
        upper = self.session.upper()
        for session in (deceptive, upper):
            refused = self.call(*self.argv("spoof"), "--session", session)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("UUID", refused.stderr)
        path = self.due("forged", source={"session": deceptive})
        self.assertEqual(self.call("runner", "tick").returncode, 0)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "rejected")
        self.assertFalse((self.work / "messages.jsonl").exists())

    def test_incident_does_not_notify_on_posix(self):
        with patch.object(lt, "IS_WIN", False), patch.object(lt, "_runner_launch") as notify:
            lt._runner_incident(str(self.home), "missed", {"workspace": str(self.work), "id": "posix"},
                                "too late", str(self.work / "posix.json"))
        notify.assert_not_called()

    @unittest.skipUnless(lt.IS_WIN, "Windows 专属通知")
    def test_windows_notification_passes_data_via_stdin_and_logs_failure(self):
        detail = {"workspace": str(self.work), "id": "warning"}
        with patch.object(lt, "_runner_launch", side_effect=OSError("cannot start notification")) as launch:
            self.assertTrue(lt._runner_incident(str(self.home), "rejected", detail, "bad", "safe.json"))
        self.assertEqual(launch.call_args.args[2], "_notify")
        with patch.object(lt.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"error")) as command:
            notification = dict(detail, reason="unicode & <附件>", receipt="safe.json")
            lt._runner_notify(str(self.home), notification)
        sent = command.call_args
        self.assertEqual(json.loads(lt.base64.b64decode(sent.kwargs["input"])), notification)
        self.assertFalse(sent.kwargs.get("shell", False))
        log = (self.home / "runner-notifications.log").read_text(encoding="utf-8")
        self.assertIn("cannot start notification", log)
        self.assertIn('"error":"error"', log)

    def test_tick_log_rotates_and_posix_install_only_prints(self):
        log = self.home / "runner.log"
        log.write_bytes(b"x" * lt._RUNNER_LOG_SEGMENT)
        with patch.object(lt, "IS_WIN", False), patch.dict(os.environ, {"LT_HOME": str(self.home)}), \
                redirect_stdout(io.StringIO()) as output, patch.object(lt.subprocess, "run") as process:
            self.assertEqual(lt.main(["runner", "install"]), 0)
        self.assertIn("* * * * * ", output.getvalue())
        process.assert_not_called()
        self.assertEqual(self.call("runner", "tick").returncode, 0)
        self.assertEqual((self.home / "runner.log.1").stat().st_size, lt._RUNNER_LOG_SEGMENT)
        self.assertEqual(json.loads(log.read_text(encoding="utf-8"))["scanned"], 0)


class QueueRunnerTest(unittest.TestCase):
    session = RunnerTest.session

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lt-queue-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.work = self.root / "work"
        self.host = self.root / "host"
        self.codex_home = self.root / "codex"
        self.work.mkdir()
        self.host.mkdir()
        self.logs = self.codex_home / "sessions/2026/12/02"
        self.logs.mkdir(parents=True)
        self.rollout = self.logs / ("rollout-test-" + self.session + ".jsonl")
        self.clock = lt.now()
        self.queue = self.root / ("codex.exe" if lt.IS_WIN else "codex")
        config = {"templates": {"default": {"mode": "queue", "prefix": [str(self.queue), "queue"],
                                            "codex_home": str(self.codex_home)}}, "workspaces": {}}
        (self.host / "runner.json").write_text(json.dumps(config), encoding="utf-8")
        self.original_run = subprocess.run
        self.mock_submit = unittest.mock.Mock(
            return_value=subprocess.CompletedProcess([], 0, b"Queued message", b""))
        self.mock_notification = unittest.mock.Mock()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.work)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"LT_HOME": str(self.host)}).start()
        patch.object(lt, "_runner_launch", self.mock_notification).start()
        patch.object(lt, "_windows_runner_task", return_value="").start()
        code, out = self.call("runner", "add", str(self.work), "--deliver", "queue")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[str(self.work)]["deliver"], "queue")

    def call(self, *argv):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            code = lt.main(list(argv))
        return code, stdout.getvalue()

    def register(self, wake_id, text="下一步", keep=True):
        args = ["wait-until", "--register", "runner", "--in", "2s", "--task", "LT-11", "--resume=" + text,
                "--session", self.session]
        if keep:
            args += ["--id", wake_id]
        with patch.object(lt, "now", return_value=self.clock - lt.dt.timedelta(seconds=5)):
            code, out = self.call(*args)
        if not keep or len(text) + len("LT-11") > 8000:
            self.assertEqual(code, 2)
            return None, {}
        self.assertEqual(code, 0)
        path = self.work / ".lt/wakes" / (wake_id + ".json")
        row = self.read(path)
        self.assertIn(lt._RUNNER_SIGNATURE_PREFIX + row["signature"], out.splitlines())
        return path, row

    @staticmethod
    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    def write(self, row, kind="desktop", alteration=None):
        file = Path(__file__).resolve().parent / "fixtures" / ("queue-%s.jsonl" % kind)
        header, event = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]
        header["payload"].update(id=self.session, cwd=str(self.work))
        event["timestamp"] = lt.iso(self.clock)
        payload = event["payload"]
        payload.update(thread_id=self.session, started_at_ms=int(self.clock.timestamp() * 1000))
        script = '$env:LT_HOME="fake"\npython -B "lt.py" wait-until --register runner --id="%s"' % row["id"]
        cmd = payload["item"]["command"]
        cmd[-1] = script if kind == "desktop" else row["id"]
        payload["item"].update(cwd=self.work.as_uri(), aggregated_output=lt._RUNNER_SIGNATURE_PREFIX + row["signature"])
        records = [header, event]
        if alteration:
            alteration(records)
        self.rollout.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in records), encoding="utf-8")

    def tick(self, at=None):
        with patch.object(lt.subprocess, "run", self.mock_submit), patch.object(lt, "now", return_value=at or self.clock):
            code, output = self.call("runner", "tick")
        self.assertEqual(code, 0)
        return json.loads(output)

    def test_registration_requires_explicit_id_and_enforces_size(self):
        self.register("missing", keep=False)
        self.register("overlong", "x" * 8000)

    def test_bad_rollout_provenance_fails_before_queue(self):
        def author(records, role):
            records[1] = {"type": "response_item", "payload": {
                "role": role, "type": "message", "content": records[1]["payload"]["item"]["aggregated_output"]}}

        scenarios = {
            "no-call": lambda records: records.pop(),
            "user-message": lambda records: author(records, "user"),
            "agent-message": lambda records: author(records, "assistant"),
            "other-command": lambda records: records[1]["payload"]["item"].update(
                command=["python", "other.py", "--id", "other-command"]),
            "wrong-cwd": lambda records: records[0]["payload"].update(cwd=str(self.root)),
            "wrong-id": lambda records: records[0]["payload"].update(id=RunnerTest.fallback_session),
            "late-call": lambda records: records[1]["payload"].update(
                started_at_ms=int((self.clock + lt.dt.timedelta(minutes=3)).timestamp() * 1000)),
            "signature-suffix": lambda records: records[1]["payload"]["item"].update(
                aggregated_output=records[1]["payload"]["item"]["aggregated_output"] + " suffix"),
        }
        for nick, alteration in scenarios.items():
            with self.subTest(nick=nick):
                path, row = self.register(nick)
                self.write(row, alteration=alteration)
                self.assertFalse(self.tick()["triggered"])
                self.assertEqual(self.read(path)["status"], "rejected")
        self.mock_submit.assert_not_called()

    def test_signature_and_resume_tampering_are_rejected(self):
        for key, value in (("signature", "0" * 64), ("resume", "changed")):
            path, row = self.register("tamper-" + key)
            self.write(row)
            row[key] = value
            path.write_text(json.dumps(row), encoding="utf-8")
            self.assertFalse(self.tick()["triggered"])
            self.assertEqual(self.read(path)["status"], "rejected")
        self.mock_submit.assert_not_called()

    def test_hardlinked_rollout_is_not_accepted(self):
        path, row = self.register("hardlinked")
        self.write(row)
        alias = self.root / "other-rollout.jsonl"
        os.link(self.rollout, alias)
        self.assertFalse(self.tick()["triggered"])
        self.assertEqual(self.read(path)["status"], "rejected")
        self.mock_submit.assert_not_called()

    def test_interrupted_queuing_is_failed_without_resubmission(self):
        path, row = self.register("interrupted")
        row["status"] = "queuing"
        path.write_text(json.dumps(row), encoding="utf-8")
        self.assertIn('"kind":"queuing"', self.call("runner", "status")[1])
        self.tick()
        self.tick()
        self.assertEqual(self.read(path)["failure_reason"], "排队结果未知")
        self.mock_submit.assert_not_called()

    def test_queue_failure_gets_three_retries_then_fails(self):
        path, row = self.register("fail")
        self.write(row, kind="exec")
        self.mock_submit.return_value = subprocess.CompletedProcess([], 7, b"", b"failure")
        for count in range(1, 5):
            self.tick()
            self.assertEqual(self.read(path)["queue_attempts"], count)
        self.tick()
        self.assertEqual(self.read(path)["status"], "failed")
        self.assertEqual(self.mock_submit.call_count, 4)

    def test_completed_queue_do_not_replay_even_from_original_pending(self):
        path, row = self.register("queue-replay")
        self.write(row)
        pending = path.read_bytes()
        self.tick()
        self.assertEqual(self.read(path)["status"], "queued")
        for _ in range(3):
            path.write_bytes(pending)
            self.tick()
            denied = self.read(path)
            self.assertEqual(denied["status"], "rejected")
            self.assertEqual(denied["rejection_reason"], "这条唤醒已经排过")
        self.mock_submit.assert_called_once()
        with lt.contextlib.closing(lt._runner_incidents(str(self.host))) as db:
            host = db.execute("SELECT * FROM queue_claims WHERE signature=?", (row["signature"],)).fetchone()
        self.assertEqual((host["attempts"], host["last_result"]), (1, "queued"))

    def test_queue_retry_budget_cannot_be_reset_in_workspace(self):
        path, row = self.register("reset-attempts")
        self.write(row)
        self.mock_submit.return_value = subprocess.CompletedProcess([], 7, b"", b"failure")
        for i in range(5):
            row["queue_attempts"] = 0
            path.write_text(json.dumps(row), encoding="utf-8")
            self.tick()
            if i < 4:
                self.assertEqual(self.read(path)["queue_attempts"], i + 1)
        self.mock_submit.assert_has_calls([self.mock_submit.call_args] * 4)
        self.assertEqual(self.mock_submit.call_count, 4)
        self.assertEqual(self.read(path)["status"], "rejected")
        with lt.contextlib.closing(lt._runner_incidents(str(self.host))) as db:
            self.assertEqual(tuple(db.execute("SELECT attempts, last_result FROM queue_claims").fetchone()), (4, "failed"))

    def test_queue_rejects_v1_signature_records_with_or_without_version_field(self):
        for suffix, version in (("old", "lt-wake-sig/1"), ("implicit", None)):
            path, row = self.register("legacy-" + suffix)
            fields = {key: row[key] for key in ("id", "task", "resume", "scheduled_at", "owner")}
            fields.update(session=self.session, cwd=lt._runner_cwd_path(row["cwd"]))
            legacy = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            row["signature"] = lt.hashlib.sha256(legacy.encode("utf-8")).hexdigest()
            if version is None:
                row.pop("signature_version")
            else:
                row["signature_version"] = version
            self.write(row, alteration=lambda records: records[1]["payload"]["item"].update(
                aggregated_output="[lt] 唤醒签名 lt-wake-sig/1 " + row["signature"]))
            path.write_text(json.dumps(row), encoding="utf-8")
            self.tick()
            self.assertEqual(self.read(path)["rejection_reason"], "签名版本过旧，请重新登记")
        self.mock_submit.assert_not_called()

    def test_changing_created_at_breaks_v2_signature(self):
        path, row = self.register("rewritten-clock")
        self.write(row)
        row["created_at"] = lt.iso(lt.parse_ts(row["created_at"]) + lt.dt.timedelta(seconds=1))
        path.write_text(json.dumps(row), encoding="utf-8")
        self.tick()
        self.assertEqual(self.read(path)["rejection_reason"], "唤醒签名与记录内容不一致")
        self.mock_submit.assert_not_called()

    def test_queue_host_claim_survives_unknown_outcome_and_pending_restore(self):
        path, row = self.register("unknown-outcome")
        self.write(row)
        self.mock_submit.side_effect = subprocess.TimeoutExpired([], 10)
        self.tick()
        self.assertEqual(self.read(path)["failure_reason"], "排队结果未知")
        path.write_text(json.dumps(row), encoding="utf-8")
        self.tick()
        self.assertEqual(self.read(path)["rejection_reason"], "这条唤醒已经排过")
        self.mock_submit.assert_called_once()

    def test_queue_wait_notice_once_then_delivered_only_on_queue_turn(self):
        path, row = self.register("complete")
        self.write(row)
        self.tick()
        state = self.read(path)
        self.assertEqual(state["status"], "queued")
        self.assertIn('"kind":"queued"', self.call("runner", "status")[1])
        self.assertIn("queued（已排队", self.call("wakes")[1])
        now = self.clock + lt.dt.timedelta(minutes=2, seconds=1)
        for _ in range(2):
            self.tick(now)
        with lt.contextlib.closing(lt._runner_incidents(str(self.host))) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM incidents WHERE kind='queue_waiting'").fetchone()[0], 1)
        for trigger in ("user", "queue"):
            turn = trigger + "-turn"
            notifications = [
                {"type": "task_started", "turn_id": turn, "turn_attribution": {"turn_trigger": trigger}},
                {"type": "item_completed", "thread_id": self.session, "turn_id": turn, "item":
                    {"type": "UserMessage", "content": [{"type": "text", "text": "[定时唤醒 complete] 下一步"}]}},
            ]
            with self.rollout.open("a", encoding="utf-8") as stream:
                for payload in notifications:
                    stream.write(json.dumps({"timestamp": lt.iso(now), "type": "event_msg", "payload": payload}) + "\n")
            self.tick(now)
            self.assertEqual(self.read(path)["status"], "fired" if trigger == "queue" else "queued")
        self.assertTrue(self.read(path)["delivered_at"])
        self.assertIn("fired（已执行", self.call("wakes")[1])
        self.mock_submit.assert_called_once()

    def test_queue_argv_is_literal_at_the_process_boundary(self):
        body = '-开头 "%^&" \\"two"\nnext % ^ &'
        path, row = self.register("literal", body)
        self.write(row)
        sink = self.root / "capture.py"
        sink.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")

        def collect(argv, **options):
            return self.original_run([PY, str(sink), *argv[2:]], **options)

        self.mock_submit.side_effect = collect
        self.tick()
        invocation = self.mock_submit.call_args
        expected = ["--thread", self.session, "--message=[定时唤醒 literal] " + body]
        self.assertEqual(invocation.args[0], [str(self.queue), "queue", *expected])
        self.assertFalse(invocation.kwargs["shell"])
        receipt = self.read(Path(self.read(path)["queue_receipt"]))
        self.assertEqual(json.loads(receipt["stdout"]), expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
