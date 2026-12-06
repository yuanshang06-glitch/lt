#!/usr/bin/env python3
"""lt — 长期任务辅助工具 v0.9.6

子命令
  lt run    有界执行：超时、收回整棵进程树、写回执
  lt watch  有界等待一个文件、日志、进程或探测条件
  lt last   查看最近的回执（换会话接手时先看这个）
  lt wait-until / wakes / wake  登记、查看、触发或取消唤醒
  lt task / supervise / nudge  声明长任务、登记监工和提交追问
  lt audit  体检 Codex 会话日志：长休眠、一秒轮询、漏传推理档位、挂起的调用、用户追问

只用 Python 标准库，支持 Python 3.9+，macOS / Linux / Windows。
"""
import argparse
import base64
import bisect
import collections
import contextlib
import datetime as dt
import errno
import glob
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

VERSION = "0.9.6"
IS_WIN = os.name == "nt"
RECEIPT_SCHEMA = "lt-receipt/1"

EXIT_TIMEOUT = 124
EXIT_SPAWN_ERROR = 127
EXIT_INTERRUPTED = 130


# ----------------------------------------------------------------- 通用工具

def now():
    return dt.datetime.now().astimezone()


def iso(t):
    return t.isoformat(timespec="milliseconds") if t else None


_DUR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)?", re.I)
_DUR_UNIT = {"ms": 0.001, "s": 1, "": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text):
    """'90' '90s' '10m' '1h30m' '500ms' -> 秒（float）。"""
    s = str(text).strip().lower().replace(" ", "")
    if not s:
        raise ValueError("空的时长")
    pos, total = 0, 0.0
    while pos < len(s):
        m = _DUR_RE.match(s, pos)
        if not m or m.end() == pos:
            raise ValueError("看不懂的时长：%r（例：90s、10m、1h30m）" % text)
        total += float(m.group(1)) * _DUR_UNIT[(m.group(2) or "").lower()]
        pos = m.end()
    return total


def fmt_secs(sec):
    if sec is None:
        return "?"
    sec = float(sec)
    if sec < 60:
        return "%.1f 秒" % sec
    if sec < 3600:
        return "%.1f 分钟" % (sec / 60)
    return "%.2f 小时" % (sec / 3600)


def atomic_write_json(path, obj):
    fd, tmp = tempfile.mkstemp(prefix=".lt-", suffix=".tmp", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        for _ in range(20):  # Windows 上偶尔有人正在读，稍等重试
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.05)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def slug(text, limit=40):
    s = re.sub(r"[^\w.-]+", "-", str(text), flags=re.U).strip("-.")
    return (s or "run")[:limit]


def pid_alive(pid):
    if not pid:
        return False
    if IS_WIN:
        try:
            out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                                 capture_output=True, text=True, timeout=10).stdout
            return str(pid) in out
        except Exception:
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# ----------------------------------------------------------- 进程树控制

class _WinJob:
    """Windows Job Object：子进程默认继承作业，整组可一次结束。
    设了 KILL_ON_JOB_CLOSE，lt 自己被强杀时整棵树也会跟着结束。"""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ct = ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k = k

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXT_LIMIT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC_LIMIT),
                        ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        class ACCOUNTING(ctypes.Structure):
            _fields_ = [("TotalUserTime", ctypes.c_int64),
                        ("TotalKernelTime", ctypes.c_int64),
                        ("ThisPeriodTotalUserTime", ctypes.c_int64),
                        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                        ("TotalPageFaultCount", wintypes.DWORD),
                        ("TotalProcesses", wintypes.DWORD),
                        ("ActiveProcesses", wintypes.DWORD),
                        ("TotalTerminatedProcesses", wintypes.DWORD)]

        self.ACCOUNTING = ACCOUNTING
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.TerminateJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.QueryInformationJobObject.restype = wintypes.BOOL
        k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                wintypes.DWORD, ctypes.c_void_p]
        k.CloseHandle.argtypes = [wintypes.HANDLE]

        self.h = k.CreateJobObjectW(None, None)
        if not self.h:
            raise OSError("CreateJobObject 失败：%d" % ctypes.get_last_error())
        info = EXT_LIMIT()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(self.h, 9, ctypes.byref(info), ctypes.sizeof(info)):
            error = ctypes.get_last_error()
            self.close()
            raise OSError("SetInformationJobObject 失败：%d" % error)

    def assign(self, proc_handle):
        if not self.k.AssignProcessToJobObject(self.h, int(proc_handle)):
            raise OSError("AssignProcessToJobObject 失败：%d" % self.ct.get_last_error())

    def active(self):
        acc = self.ACCOUNTING()
        ok = self.k.QueryInformationJobObject(self.h, 1, self.ct.byref(acc), self.ct.sizeof(acc), None)
        return int(acc.ActiveProcesses) if ok else None

    def terminate(self, code=1):
        return bool(self.k.TerminateJobObject(self.h, code))

    def close(self):
        self.k.CloseHandle(self.h)


class ProcessTree:
    """启动命令并管住它开出来的所有子进程。
    POSIX：新会话 + 进程组，按组发信号。
    Windows：Job Object；失败时退回 taskkill /T。"""

    def __init__(self):
        self.proc = None
        self.job = None
        self.method = None

    def start(self, cmd, shell, cwd, env, output=subprocess.PIPE, input_stream=subprocess.DEVNULL,
              error_stream=subprocess.STDOUT):
        kw = dict(stdout=output, stderr=error_stream,
                  stdin=input_stream, cwd=cwd, env=env, shell=shell)
        if IS_WIN:
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        self.proc = subprocess.Popen(cmd, **kw)
        if IS_WIN:
            try:
                self.job = _WinJob()
                self.job.assign(self.proc._handle)
                self.method = "job_object"
            except Exception as e:  # noqa: BLE001
                if self.job:
                    self.job.close()
                self.job = None
                self.method = "taskkill(%s)" % e
        else:
            self.method = "process_group"
        return self.proc

    # 组里是否还有活着的进程（直接子进程已退出也算在内）
    def remaining(self):
        if IS_WIN:
            if self.job:
                n = self.job.active()
                return None if n is None else n > 0
            return None if self.proc.poll() is not None else True
        self.proc.poll()  # 先回收直接子进程，避免僵尸进程被算成"还活着"
        try:
            os.killpg(self.proc.pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def member_pids(self):
        if IS_WIN:
            return []
        try:
            out = subprocess.run(["pgrep", "-g", str(self.proc.pid)],
                                 capture_output=True, text=True, timeout=5).stdout
            return sorted(int(x) for x in out.split() if x.strip().isdigit())
        except Exception:
            return []

    def kill(self, grace=3.0):
        """先礼后兵：TERM → 等 grace 秒 → KILL。返回杀完后是否还有残留。"""
        if IS_WIN:
            if self.job:
                self.job.terminate(1)
            else:
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                               capture_output=True, timeout=30)
        else:
            for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
                try:
                    os.killpg(self.proc.pid, sig)
                except ProcessLookupError:
                    break
                except PermissionError:
                    pass
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline and self.remaining():
                    time.sleep(0.05)
                if not self.remaining():
                    break
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.remaining():
            time.sleep(0.05)
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        return self.remaining()


# ---------------------------------------------------------------- lt run

class _OutputPump(threading.Thread):
    """把子进程输出写进日志、按需回显，并记住最后若干行。"""

    def __init__(self, stream, log_f, echo, tail_lines, observe_line=None):
        super().__init__(daemon=True)
        self.stream, self.log_f, self.echo = stream, log_f, echo
        self.tail = collections.deque(maxlen=tail_lines)
        self.partial = b""
        self.last_output = time.monotonic()
        self.bytes = 0
        self.lock = threading.Lock()
        self.observe_line = observe_line

    def run(self):
        read = getattr(self.stream, "read1", None) or self.stream.read
        while True:
            try:
                chunk = read(65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            self.last_output = time.monotonic()
            self.bytes += len(chunk)
            self.log_f.write(chunk)
            self.log_f.flush()
            if self.echo:
                try:
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.flush()
                except Exception:
                    pass
            with self.lock:
                data = self.partial + chunk
                lines = data.split(b"\n")
                self.partial = lines.pop()
                for ln in lines:
                    self.tail.append(ln)
                    if self.observe_line is not None:
                        self.observe_line(ln)
        if self.partial and self.observe_line is not None:
            self.observe_line(self.partial)

    def tail_text(self):
        with self.lock:
            lines = list(self.tail) + ([self.partial] if self.partial else [])
        out = []
        for ln in lines[-self.tail.maxlen:]:
            out.append(_decode(ln).rstrip("\r"))
        return out


def _decode(b):
    for enc in ("utf-8", "gbk"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


def _collect_evidence(patterns, cwd, since_ts):
    seen, items = set(), []
    for pat in patterns:
        full = pat if os.path.isabs(pat) else os.path.join(cwd, pat)
        for p in glob.glob(full, recursive=True):
            if not os.path.isfile(p):
                continue
            ap = os.path.abspath(p)
            if ap in seen:
                continue
            seen.add(ap)
            st = os.stat(ap)
            if st.st_mtime >= since_ts - 1:
                items.append({"path": ap, "size": st.st_size,
                              "mtime": iso(dt.datetime.fromtimestamp(st.st_mtime).astimezone())})
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def _default_next_step(status, exit_code, timeout_s, idle_s, leftover):
    if status == "ok":
        return ""
    if status == "timeout":
        s = ("命令超过 %s 仍未结束，lt 已结束整棵进程树。先看 log_tail 末尾，判断卡在哪一步，"
             "改了脚本再重试；不要原样重跑。" % fmt_secs(timeout_s))
    elif status == "idle_timeout":
        s = ("命令连续 %s 没有任何输出，按挂起处理，lt 已结束整棵进程树。"
             "看 log_tail 最后一行就是它停住的位置。" % fmt_secs(idle_s))
    elif status == "failed":
        s = "命令以退出码 %s 失败。先看 log_tail 里的报错，修正原因后再跑。" % exit_code
    elif status == "interrupted":
        s = "lt 被中断，已收回进程树。确认中断原因后再决定是否重跑。"
    else:
        s = "命令没能启动。检查命令名、路径和工作目录。"
    if leftover:
        s += " 注意：仍有进程未能结束，需要人工处理。"
    return s


class _Stop(Exception):
    pass


def cmd_run(a, receipt_ready=None, child_env=None, input_stream=subprocess.DEVNULL, receipt_finished=None,
            observe_line=None, observe_stderr=None):
    cmd = list(a.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("[lt] 缺少要运行的命令。用法：lt run --timeout 10m -- <命令> [参数...]", file=sys.stderr)
        return 2
    try:
        timeout_s = parse_duration(a.timeout)
        idle_s = parse_duration(a.idle_timeout) if a.idle_timeout else None
    except ValueError as e:
        print("[lt] %s" % e, file=sys.stderr)
        return 2

    cwd = os.path.abspath(a.cwd or os.getcwd())
    rdir = os.path.abspath(a.receipts or os.environ.get("LT_RECEIPTS") or os.path.join(cwd, ".lt", "receipts"))
    os.makedirs(rdir, exist_ok=True)
    name = a.name or os.path.basename(cmd[0] if not a.shell else cmd[0].split()[0])
    started = now()
    rid = "%s-%s-%d" % (started.strftime("%Y%m%d-%H%M%S"), slug(name), os.getpid())
    rpath = os.path.join(rdir, rid + ".json")
    lpath = os.path.join(rdir, rid + ".log")
    if receipt_ready is not None:
        receipt_ready(rpath)

    receipt = collections.OrderedDict([
        ("schema", RECEIPT_SCHEMA), ("lt_version", VERSION), ("id", rid), ("name", name),
        ("status", "running"), ("note", a.note or ""),
        ("command", cmd if not a.shell else " ".join(cmd)), ("shell", bool(a.shell)), ("cwd", cwd),
        ("host", socket.gethostname()), ("platform", sys.platform),
        ("started_at", iso(started)), ("last_heartbeat", iso(started)), ("ended_at", None),
        ("duration_s", None), ("timeout_s", timeout_s), ("idle_timeout_s", idle_s),
        ("pid", None), ("lt_pid", os.getpid()), ("exit_code", None), ("lt_exit_code", None),
        ("terminated_by_lt", False),
        ("tree", {}), ("log", lpath), ("log_bytes", 0), ("log_tail", []),
        ("evidence", []), ("last_evidence", None), ("next_step", ""),
    ])

    stop = {"why": None}

    def on_signal(signum, _frame):
        stop["why"] = "signal %d" % signum
        raise _Stop()

    old = {}
    for sname in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        s = getattr(signal, sname, None)
        if s is not None:
            try:
                old[s] = signal.signal(s, on_signal)
            except (ValueError, OSError):
                pass

    tree = ProcessTree()
    log_f = open(lpath, "wb" if input_stream == subprocess.DEVNULL else "xb")
    err_f = None
    if observe_stderr is not None:
        receipt["stderr_log"] = os.path.join(rdir, rid + ".stderr.log")
        try:
            err_f = open(receipt["stderr_log"], "xb")
        except OSError:
            log_f.close()
            raise
    pumps = []
    status, exit_code, kill_reason, leftover, orphans = None, None, None, None, []
    terminated_by_lt = False
    t0 = time.monotonic()
    try:
        try:
            env = os.environ.copy()
            if child_env is not None:
                env.update(child_env)
            env["LT_RECEIPT"] = rpath
            proc = tree.start(" ".join(cmd) if a.shell else cmd, a.shell, cwd, env, input_stream=input_stream,
                              error_stream=subprocess.PIPE if err_f else subprocess.STDOUT)
        except OSError as e:
            status, exit_code = "spawn_error", None
            log_f.write(("[lt] 启动失败：%s\n" % e).encode("utf-8"))
            receipt["log_tail"] = ["[lt] 启动失败：%s" % e]
            raise _Stop()
        receipt["pid"] = proc.pid
        receipt["tree"] = {"method": tree.method}
        atomic_write_json(rpath, receipt)
        pumps.append(_OutputPump(proc.stdout, log_f, not a.quiet, a.tail, observe_line))
        if err_f:
            pumps.append(_OutputPump(proc.stderr, err_f, False, a.tail, observe_stderr))
        for pump in pumps:
            pump.start()
        last_hb = time.monotonic()
        while True:
            rc = proc.poll()
            if rc is not None:
                exit_code = rc
                status = "ok" if rc == 0 else "failed"
                break
            el = time.monotonic() - t0
            if el >= timeout_s:
                status, kill_reason = "timeout", "timeout"
                break
            if idle_s and time.monotonic() - max(pump.last_output for pump in pumps) >= idle_s:
                status, kill_reason = "idle_timeout", "idle_timeout"
                break
            if time.monotonic() - last_hb >= a.heartbeat:
                last_hb = time.monotonic()
                receipt["last_heartbeat"] = iso(now())
                receipt["log_bytes"] = sum(pump.bytes for pump in pumps)
                receipt["log_tail"] = [line for pump in pumps for line in pump.tail_text()][-a.tail:]
                atomic_write_json(rpath, receipt)
            time.sleep(0.1)
    except (KeyboardInterrupt, _Stop):
        if status != "spawn_error":
            status, kill_reason = "interrupted", stop["why"] or "keyboard_interrupt"
    finally:
        for s, h in old.items():
            try:
                signal.signal(s, h)
            except (ValueError, OSError):
                pass
        if tree.proc is not None:
            if kill_reason:
                command_was_running = tree.proc.poll() is None
                leftover = tree.kill(a.grace)
                exit_code = tree.proc.returncode
                terminated_by_lt = command_was_running and exit_code is not None
            else:
                # 命令自己结束了，但可能留下了后台子进程（孤儿）
                remaining = tree.remaining()
                if IS_WIN and remaining:
                    # 进程退出信号可能先于 Job Object 的活动计数更新。
                    time.sleep(0.05)
                    remaining = tree.remaining()
                if remaining:
                    orphans = tree.member_pids() or ["?"]
                    if not a.keep_orphans:
                        leftover = tree.kill(a.grace)
                    else:
                        leftover = True
        for pump in pumps:
            pump.join(timeout=3)
        if err_f:
            err_f.close()
        log_f.close()

    ended = now()
    lt_exit = {"ok": exit_code or 0, "failed": exit_code if exit_code else 1,
               "timeout": EXIT_TIMEOUT, "idle_timeout": EXIT_TIMEOUT,
               "interrupted": EXIT_INTERRUPTED, "spawn_error": EXIT_SPAWN_ERROR}[status]
    evidence = _collect_evidence(a.evidence or [], cwd, started.timestamp())
    tree_info = dict(receipt.get("tree") or {})
    tree_info.update({"kill_reason": kill_reason, "orphans_after_exit": orphans,
                      "orphans_killed": bool(orphans) and not a.keep_orphans,
                      "leftover_after_kill": leftover})
    next_step = a.on_ok if status == "ok" and a.on_ok else (a.on_fail if status != "ok" and a.on_fail else
                                                           _default_next_step(status, exit_code, timeout_s, idle_s, leftover))
    receipt.update({
        "status": status, "ended_at": iso(ended), "last_heartbeat": iso(ended),
        "duration_s": round(time.monotonic() - t0, 3), "exit_code": exit_code, "lt_exit_code": lt_exit,
        "terminated_by_lt": terminated_by_lt,
        "tree": tree_info, "log_bytes": sum(pump.bytes for pump in pumps),
        "log_tail": ([line for pump in pumps for line in pump.tail_text()][-a.tail:]
                     if pumps else receipt["log_tail"]),
        "evidence": evidence, "last_evidence": evidence[0]["path"] if evidence else None,
        "next_step": next_step,
    })
    if terminated_by_lt and not IS_WIN and exit_code < 0:
        receipt["signal"] = signal.Signals(-exit_code).name
    atomic_write_json(rpath, receipt)
    if receipt_finished is not None:
        receipt_finished(receipt)
    _print_summary(receipt, rpath, a.quiet)
    return lt_exit


_STATUS_ZH = {"ok": "成功", "failed": "失败", "timeout": "超时", "idle_timeout": "无输出挂起",
              "interrupted": "被中断", "spawn_error": "启动失败", "running": "运行中",
              "abandoned": "已失联", "unconfirmed": "无法确认（可能在沙箱外运行）"}


def _sandbox_process_view():
    return (bool(os.environ.get("CODEX_SANDBOX"))
            or os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1"
            or os.environ.get("CODEX_PERMISSION_PROFILE") in (":workspace", ":read-only"))


def _print_summary(r, rpath, quiet):
    st = r["status"]
    bits = ["[lt] %s：%s" % (r["name"], _STATUS_ZH.get(st, st)),
            "耗时 %s" % fmt_secs(r["duration_s"])]
    if r.get("terminated_by_lt"):
        bits.append("被 lt 结束（原始退出码 %s）" % r["exit_code"])
    elif r.get("exit_code") is not None:
        bits.append("退出码 %s" % r["exit_code"])
    t = r.get("tree") or {}
    if t.get("kill_reason"):
        bits.append("已结束进程树" + ("（仍有残留！）" if t.get("leftover_after_kill") else ""))
    if t.get("orphans_after_exit"):
        bits.append("发现遗留子进程 %s，%s" % (t["orphans_after_exit"],
                                        "已收回" if t.get("orphans_killed") else "按要求保留"))
    if r.get("last_evidence"):
        bits.append("最新证据 %s" % r["last_evidence"])
    print(" | ".join(bits), file=sys.stderr)
    if st != "ok" and quiet and r.get("log_tail"):
        print("[lt] 日志末尾：", file=sys.stderr)
        for ln in r["log_tail"][-10:]:
            print("    " + ln, file=sys.stderr)
    if r.get("next_step"):
        print("[lt] 下一步：%s" % r["next_step"], file=sys.stderr)
    print("[lt] 回执：%s" % rpath, file=sys.stderr)


# ---------------------------------------------------------------- lt last

def _queue_receipt_id(record, path):
    if (not isinstance(record, dict) or "exit_code" not in record
            or type(record["exit_code"]) is not int and record["exit_code"] is not None):
        return None
    filename = os.path.basename(path)
    if record.get("schema") == "lt-task-queue/1" and re.fullmatch(r"queue-task-[0-9a-f]{32}\.json", filename):
        return record["id"] if isinstance(record.get("id"), str) else None
    match = re.fullmatch(r"queue-(.+)-[1-9][0-9]*\.json", filename)
    return match.group(1) if match else None


def cmd_last(a):
    rdir = os.path.abspath(a.receipts or os.environ.get("LT_RECEIPTS") or os.path.join(os.getcwd(), ".lt", "receipts"))
    files = sorted(glob.glob(os.path.join(rdir, "*.json")), key=os.path.getmtime, reverse=True)
    if not files:
        print("[lt] %s 下没有回执。" % rdir, file=sys.stderr)
        return 1
    out = []
    for p in files[:a.n]:
        try:
            with open(p, encoding="utf-8") as f:
                r = json.load(f)
        except Exception as e:  # noqa: BLE001
            print("[lt] 读不了 %s：%s" % (p, e), file=sys.stderr)
            continue
        if not isinstance(r, dict) or (not isinstance(r.get("status"), str) and _queue_receipt_id(r, p) is None):
            print("[lt] 跳过无法识别的回执：%s" % p, file=sys.stderr)
            continue
        if r.get("status") == "running":
            alive = pid_alive(r.get("lt_pid"))
            if alive is not True and _sandbox_process_view():
                r["status"] = "unconfirmed"
                r["next_step"] = "最后心跳 %s。请在宿主机确认进程状态后再决定是否重跑。" % r.get("last_heartbeat")
            elif alive is False:
                r["status"] = "abandoned"
                r["next_step"] = ("这条命令的 lt 进程已经不在了，但没写完回执（可能被强制结束或机器重启）。"
                                  "最后心跳 %s。检查目标进程是否还在，再决定是否重跑。" % r.get("last_heartbeat"))
        r["_path"] = p
        out.append(r)
    if a.json:
        print(json.dumps(out if a.n > 1 else next(iter(out), None), ensure_ascii=False, indent=2))
        return 0
    for r in out:
        if r.get("schema") == "lt-task-queue/1" or not isinstance(r.get("status"), str):
            wake_id = _queue_receipt_id(r, r["_path"])
            if wake_id is not None:
                exit_code = "未知" if r["exit_code"] is None else r["exit_code"]
                print("排队  %s  退出码 %s" % (wake_id, exit_code))
                continue
        print("%s  %s  %s  %s" % (r.get("started_at"), _STATUS_ZH.get(r["status"], r["status"]),
                                  r.get("name"), fmt_secs(r.get("duration_s")) if r.get("duration_s") else ""))
        if r.get("note"):
            print("    备注：%s" % r["note"])
        if r["status"] not in ("ok",):
            for ln in (r.get("log_tail") or [])[-a.tail:]:
                print("    | " + ln)
        if r.get("last_evidence"):
            print("    最新证据：%s" % r["last_evidence"])
        if r.get("next_step"):
            print("    下一步：%s" % r["next_step"])
        print("    回执：%s" % r["_path"])
    return 0


# --------------------------------------------------------------- lt watch

class _WatchLog:
    """只检查基准偏移量之后的日志，处理新文件、轮转和截断。"""

    def __init__(self, path, pattern):
        self.path, self.pattern = path, pattern
        self.offset, self.identity, self.anchor = 0, None, b""
        self.partial = bytearray()
        try:
            with open(path, "rb") as f:
                stat = os.fstat(f.fileno())
                self.identity = (stat.st_dev, stat.st_ino)
                self.offset = stat.st_size
                self.anchor = self._tail_at(f, self.offset)
        except FileNotFoundError:
            pass

    def check(self, deadline):
        try:
            with open(self.path, "rb") as f:
                stat = os.fstat(f.fileno())
                identity = (stat.st_dev, stat.st_ino)
                if (identity != self.identity or stat.st_size < self.offset
                        or self._tail_at(f, self.offset) != self.anchor):
                    self.offset, self.identity, self.anchor = 0, identity, b""
                    self.partial.clear()
                f.seek(self.offset)
                while self.offset < stat.st_size and time.monotonic() < deadline:
                    chunk = f.read(min(65536, stat.st_size - self.offset))
                    if not chunk:
                        break
                    self.offset += len(chunk)
                    self.anchor = (self.anchor + chunk)[-64:]
                    parts = chunk.split(b"\n")
                    for line in parts[:-1]:
                        self.partial.extend(line)
                        text = _decode(self.partial).rstrip("\r")
                        self.partial.clear()
                        if self.pattern.search(text):
                            return True, text
                    self.partial.extend(parts[-1])
        except FileNotFoundError:
            return False, "日志不存在"
        if self.partial:
            text = _decode(self.partial).rstrip("\r")
            if self.pattern.search(text):
                return True, text
        return False, "新增日志未匹配"

    @staticmethod
    def _tail_at(f, offset):
        start = max(0, offset - 64)
        f.seek(start)
        return f.read(offset - start)


def _watch_file_stat(path):
    try:
        stat = os.stat(path)
        return stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


def _watch_pid(pid):
    if not IS_WIN:
        return pid_alive(pid)
    import _winapi

    try:
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    except OSError as e:
        return False if e.winerror == 87 else None
    try:
        return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
    finally:
        _winapi.CloseHandle(handle)


def _watch_probe(command, timeout, cwd):
    tree = ProcessTree()
    deadline = time.monotonic() + timeout
    args, shell, stdin = command, True, subprocess.DEVNULL
    if IS_WIN:
        # 等 Job Object 绑定完成后再启动 shell，避免 shell 提前创建未受管控的后代。
        launcher = ("import subprocess, sys\n"
                    "if sys.stdin.buffer.read(1):\n"
                    "    sys.exit(subprocess.call(sys.argv[1], shell=True))")
        args, shell, stdin = [sys.executable, "-c", launcher, command], False, subprocess.PIPE
    try:
        proc = tree.start(args, shell, cwd, os.environ.copy(), output=subprocess.DEVNULL, input_stream=stdin)
        if proc.stdin is not None:
            with proc.stdin:
                proc.stdin.write(b"1")
        rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
        return rc == 0, "探测退出码 %d" % rc
    except OSError as e:
        return False, "探测启动失败：%s" % e
    except subprocess.TimeoutExpired:
        return False, "探测超时"
    finally:
        try:
            if tree.proc is not None and (tree.proc.poll() is None or tree.remaining()):
                tree.kill(grace=0)
        finally:
            if tree.job:
                tree.job.close()


def cmd_watch(a):
    try:
        max_s, interval_s = parse_duration(a.max), parse_duration(a.interval)
        if max_s > 1800:
            raise ValueError("--max 最长 30m，更长的等待用 lt wait-until")
        if max_s <= 0:
            raise ValueError("--max 必须大于 0")
        if not 1 <= interval_s < float("inf"):
            raise ValueError("--interval 最短 1s，必须是有限时长")
        kind, values = next((key, getattr(a, key)) for key in ("file", "changed", "log", "pid", "probe")
                            if getattr(a, key) is not None)
        if len(values) != 1:
            raise ValueError("只能指定一个等待条件")
        value = values[0]
        if not str(value).strip():
            raise ValueError("等待条件不能为空")
        if (kind == "log") != (a.match is not None):
            raise ValueError("--log 与 --match 必须同时使用")
        if a.probe_timeout is not None and kind != "probe":
            raise ValueError("--probe-timeout 只能和 --probe 一起使用")
        probe_s = parse_duration(a.probe_timeout if a.probe_timeout is not None else "30s")
        if not 0 < probe_s < float("inf"):
            raise ValueError("--probe-timeout 必须是有限的正时长")
        if kind == "pid" and not 0 < value <= 0x7fffffff:
            raise ValueError("--pid 必须是有效的正整数 PID")
        if kind in ("file", "changed", "log"):
            value = os.path.abspath(value)
        check_log = _WatchLog(value, re.compile(a.match)) if kind == "log" else None
        baseline = _watch_file_stat(value) if kind == "changed" else None
    except (ValueError, OSError, re.error) as e:
        print("[lt] watch 参数错误：%s" % e, file=sys.stderr)
        return 2

    cwd = os.getcwd()
    rdir = os.path.abspath(a.receipts or os.environ.get("LT_RECEIPTS") or os.path.join(cwd, ".lt", "receipts"))
    os.makedirs(rdir, exist_ok=True)
    started = now()
    t0 = time.monotonic()
    deadline = t0 + max_s
    name = a.name or "watch-" + kind
    rid = "%s-%s-%d" % (started.strftime("%Y%m%d-%H%M%S"), slug(name), os.getpid())
    rpath = os.path.join(rdir, rid + ".json")
    condition = {"type": kind, "value": value}
    if kind == "log":
        condition["match"] = a.match
    if kind == "probe":
        condition["probe_timeout_s"] = probe_s
    receipt = {
        "schema": RECEIPT_SCHEMA, "lt_version": VERSION, "kind": "watch", "id": rid,
        "name": name, "status": "running", "note": a.note or "", "condition": condition,
        "cwd": cwd, "host": socket.gethostname(), "platform": sys.platform, "lt_pid": os.getpid(),
        "started_at": iso(started), "last_heartbeat": iso(started), "ended_at": None,
        "timeout_s": max_s, "interval_s": interval_s, "backoff": a.backoff, "duration_s": None,
        "lt_exit_code": None, "check_count": 0, "first_matched_at": None, "last_result": None,
    }
    status, code = "timeout", EXIT_TIMEOUT
    delay = min(interval_s, 60) if a.backoff else interval_s

    def on_signal(_signum, _frame):
        raise _Stop()

    old = {}
    for sname in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, sname, None)
        if sig is not None:
            old[sig] = signal.signal(sig, on_signal)
    try:
        atomic_write_json(rpath, receipt)
        while time.monotonic() < deadline:
            receipt["check_count"] += 1
            try:
                if kind == "file":
                    matched = os.path.isfile(value)
                    detail = "文件已出现" if matched else "文件不存在"
                elif kind == "changed":
                    current = _watch_file_stat(value)
                    matched = current is not None and current != baseline
                    detail = "mtime_ns=%d size=%d" % current if current is not None else "文件不存在"
                elif kind == "log":
                    matched, detail = check_log.check(deadline)
                elif kind == "pid":
                    alive = _watch_pid(value)
                    matched = alive is False
                    detail = {True: "进程仍在运行", False: "进程已退出", None: "无法确认进程状态"}[alive]
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    matched, detail = _watch_probe(value, min(remaining, probe_s), cwd)
            except OSError as e:
                matched, detail = False, "检查失败：%s" % e
            receipt["last_result"] = detail[:200]
            if matched and time.monotonic() <= deadline:
                status, code = "ok", 0
                receipt["first_matched_at"] = iso(now())
                break
            left = deadline - time.monotonic()
            if left > 0:
                time.sleep(min(delay, left))
            if a.backoff:
                delay = min(delay * 2, 60)
    except (KeyboardInterrupt, _Stop):
        status, code = "interrupted", EXIT_INTERRUPTED
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    ended = iso(now())
    receipt.update(status=status, lt_exit_code=code, ended_at=ended, last_heartbeat=ended,
                   duration_s=round(time.monotonic() - t0, 3))
    atomic_write_json(rpath, receipt)
    summary = {"ok": "条件已满足", "timeout": "等待超时", "interrupted": "等待被中断"}[status]
    line = "[lt] %s：%s | 检查 %d 次 | %s | 回执 %s" % (
        name, summary, receipt["check_count"], fmt_secs(receipt["duration_s"]), rpath)
    print(line.replace("\n", "\\n").replace("\r", "\\r"), file=sys.stderr)
    return code


# --------------------------------------------------------------- lt audit

_FRAC_RE = re.compile(r"(\.\d+)")


def parse_ts(s):
    if not s:
        return None
    s = str(s).strip().replace("Z", "+00:00")
    m = _FRAC_RE.search(s)
    if m:
        frac = (m.group(1) + "000000")[:7]
        s = s[:m.start()] + frac + s[m.end():]
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t


def parse_audit_tz(value):
    match = re.fullmatch(r"([+-])([0-9]{2}):([0-9]{2})", value)
    if match:
        sign, hours, minutes = match.groups()
        hours, minutes = int(hours), int(minutes)
        if hours < 24 and minutes < 60:
            offset = dt.timedelta(hours=hours, minutes=minutes)
            return dt.timezone(-offset if sign == "-" else offset)
    raise argparse.ArgumentTypeError("时区偏移量应为 ±HH:MM，例如 +08:00")


EVENT_SCHEMA = "lt-event/1"
_EVENT_KINDS = {"tool_call", "tool_output", "user", "assistant", "other"}
_TOOL_CATEGORIES = {"sleep", "wait", "spawn", "shell", "other"}
Event = collections.namedtuple(
    "Event", "ts line kind tool category args call_id text output status effort_supported effort_parameter",
    defaults=("", "other", None, None, "", None, None, True, "reasoning_effort"),
)

_TOOL_CALL = {"function_call", "custom_tool_call", "local_shell_call", "mcp_tool_call", "tool_call"}
_TOOL_OUT = {"function_call_output", "custom_tool_call_output", "local_shell_call_output",
             "mcp_tool_call_output", "tool_call_output"}


def _as_args(v):
    if isinstance(v, dict):
        return v
    if isinstance(v, str):
        try:
            j = json.loads(v)
            return j if isinstance(j, dict) else {"_raw": v}
        except ValueError:
            return {"_raw": v}
    if v is None:
        return {}
    return {"_raw": v}


def _content_text(c):
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for x in c:
            if isinstance(x, str):
                parts.append(x)
            elif isinstance(x, dict):
                parts.append(str(x.get("text") or x.get("content") or ""))
        return "\n".join(parts)
    if isinstance(c, dict):
        return str(c.get("text") or "")
    return str(c)


def _user_text(p):
    content = p.get("content")
    metadata = p.get("internal_chat_message_metadata_passthrough")
    item_metadata = metadata.get("content_item_metadata") if isinstance(metadata, dict) else None
    annotated = isinstance(content, list) and isinstance(item_metadata, list) and len(content) == len(item_metadata)
    if annotated:
        authored_parts = []
        for part, meta in zip(content, item_metadata):
            provenance = meta.get("provenance") if isinstance(meta, dict) else None
            if isinstance(provenance, dict) and provenance.get("type") in ("agents_md", "harness"):
                continue
            authored_parts.append(part)
        if content and not authored_parts:
            return None
        content = authored_parts
    text = _content_text(content)
    stripped = text.strip()
    if not annotated and stripped.startswith(("# AGENTS.md instructions\n", "<environment_context>", "<INSTRUCTIONS>")):
        return None

    # A question reply contains a JSON array with both the prompt and the user's answer.
    open_tag = "<send_user_message_question_reply>"
    close_tag = "</send_user_message_question_reply>"
    if stripped.startswith(open_tag) and stripped.endswith(close_tag):
        try:
            replies = json.loads(stripped[len(open_tag):-len(close_tag)])
        except ValueError:
            return text
        if isinstance(replies, list) and all(isinstance(r, dict) and isinstance(r.get("answer"), str)
                                             for r in replies):
            return "\n".join(r["answer"] for r in replies)
    return text


def _iter_jsonl(path, limit=None):
    with open(path, encoding="utf-8-sig") as f:
        for lineno, raw in enumerate(f, 1):
            if limit is not None and lineno > limit:
                break
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if isinstance(d, dict):
                yield lineno, d


def _event_order(event):
    return event.ts, event.line if isinstance(event.line, int) else 0


def _sorted_events(events):
    return sorted(events, key=_event_order)


def _event_status(value):
    return value.lower() if isinstance(value, str) else None


def load_codex_events(path):
    """读取 Codex rollout JSONL。也兼容研究资料包里的投影格式（record_type/event_type）。"""
    events, ev_user = [], []
    for lineno, d in _iter_jsonl(path):
        if isinstance(d.get("payload"), dict):
            rtype, p = d.get("type"), d["payload"]
            etype = p.get("type")
            ts = parse_ts(d.get("timestamp") or p.get("timestamp"))
            line = lineno
        else:
            rtype, p = d.get("record_type"), d
            etype = d.get("event_type")
            ts = parse_ts(d.get("timestamp_utc_plus_8") or d.get("timestamp_utc") or d.get("timestamp"))
            line = d.get("source_line") or lineno
        if ts is None:
            continue
        ns, nm = p.get("namespace"), p.get("name")
        full = "%s.%s" % (ns, nm) if ns and nm else (nm or "")
        status = _event_status(p.get("status"))
        if etype in _TOOL_CALL:
            args = _as_args(p.get("arguments") if "arguments" in p else p.get("input", p.get("action")))
            tool = full or etype
            events.append(Event(ts, line, "tool_call", tool, _codex_tool_category(tool, args),
                                args, p.get("call_id") or p.get("id"), status=status))
        elif etype in _TOOL_OUT:
            out = p.get("output")
            if isinstance(out, dict):
                out = out.get("content") or out.get("output") or json.dumps(out, ensure_ascii=False)
            events.append(Event(ts, line, "tool_output", full, call_id=p.get("call_id"),
                                output=_content_text(out), status=status))
        elif etype == "message":
            role = p.get("role")
            if role == "user":
                text = _user_text(p)
                if text is not None:
                    events.append(Event(ts, line, "user", text=text, status=status))
            elif role == "assistant":
                events.append(Event(ts, line, "assistant", text=_content_text(p.get("content")), status=status))
        elif rtype == "event_msg" and etype == "user_message":
            ev_user.append(Event(ts, line, "user", text=str(p.get("message") or ""), status=status))
    if not any(e.kind == "user" for e in events):
        events.extend(ev_user)  # 只有 event_msg 版本时才用，避免重复计数
    calls = {e.call_id: e for e in events if e.kind == "tool_call" and e.call_id}
    for i, event in enumerate(events):
        if event.kind == "tool_output" and event.call_id in calls:
            call = calls[event.call_id]
            events[i] = event._replace(tool=call.tool, category=call.category)
    return _sorted_events(events)


def _is_sleep(name):
    n = (name or "").lower()
    return n in ("sleep", "clock.sleep") or n.endswith(".sleep") or n.endswith("__sleep")


def _is_wait(name):
    n = (name or "").lower()
    return n == "wait" or n.endswith(".wait") or n.endswith("__wait")


def _is_spawn(name):
    return (name or "").lower().split(".")[-1].split("__")[-1] == "spawn_agent"


def _codex_tool_category(tool, args):
    if _is_sleep(tool):
        return "sleep"
    if _is_wait(tool):
        return "wait"
    if _is_spawn(tool):
        return "spawn"
    name = re.split(r"\.|__", tool.lower())[-1]
    if name in {"exec", "exec_command", "shell", "local_shell_call"} or "command" in args or "cmd" in args:
        return "shell"
    return "other"


def _sleep_seconds(args):
    for k, mul in (("duration_ms", 0.001), ("ms", 0.001), ("milliseconds", 0.001),
                   ("duration_s", 1), ("seconds", 1), ("duration", 1)):
        if k in args:
            try:
                return float(args[k]) * mul
            except (TypeError, ValueError):
                pass
    return None


_SHELL_SLEEP = [
    (re.compile(r"(?<![\w-])sleep\s+(\d+(?:\.\d+)?)([smhd]?)\b"), None),
    (re.compile(r"start-sleep\s+(?:-s(?:econds)?\s+)?(\d+(?:\.\d+)?)\b", re.I), "s"),
    (re.compile(r"start-sleep\s+-m(?:illiseconds)?\s+(\d+)\b", re.I), "ms"),
    (re.compile(r"time\.sleep\(\s*(\d+(?:\.\d+)?)\s*\)"), "s"),
    (re.compile(r"timeout(?:\.exe)?\s+/t\s+(\d+)", re.I), "s"),
]


def _shell_sleep_seconds(args):
    raw = args.get("command", args.get("cmd", args.get("_raw", args.get("input", ""))))
    if isinstance(raw, list):
        raw = " ".join(str(x) for x in raw)
    raw = str(raw or "")
    best = None
    for rx, unit in _SHELL_SLEEP:
        for m in rx.finditer(raw):
            u = unit or (m.group(2) if m.lastindex and m.lastindex >= 2 else "") or "s"
            sec = float(m.group(1)) * _DUR_UNIT[u.lower()]
            best = sec if best is None else max(best, sec)
    return best


_NUDGE_RE = re.compile(r"什么情况|啥情况|怎么样了|咋样了|进度|汇报|还在吗|在吗|卡住|卡了|在干嘛|干嘛呢|好了没|"
                       r"怎么没动|没反应|status|progress|any update|still there", re.I)
_REDACTED = "…"
_DEEPSEEK_TOOLS = {
    "pwsh", "write", "read", "edit", "grep", "todo_write", "subagent", "subagent_fork",
    "get_goal", "update_goal", "present", "glob", "create_goal", "ask_user_question",
    "agent_teams_status", "working_directory", "load_workspace_dependencies", "list_agents",
    "send_message", "job_list", "list_subagent_models",
}
_DEEPSEEK_CATEGORIES = {"pwsh": "shell", "subagent": "spawn", "subagent_fork": "spawn"}
_PUBLIC_AUDIT_TOOLS = {
    "clock.sleep", "collaboration.followup_task", "collaboration.interrupt_agent",
    "collaboration.list_agents", "collaboration.send_message", "collaboration.spawn_agent",
    "collaboration.wait_agent", "exec", "exec_command", "functions.exec", "functions.exec_command",
    "functions.wait", "functions.write_stdin", "local_shell_call", "mcp__cua_repl.js",
    "request_user_input_async", "send_message_to_user_async", "shell", "sleep", "spawn_agent",
    "wait", "write_stdin", "read_file", "run_command", "write_file", "update_focus",
    "update_steps", "edit_file", "manage_task",
} | {"deepseek." + tool for tool in _DEEPSEEK_TOOLS}


def audit_events(events, opt):
    findings, stats = [], collections.OrderedDict()
    tz = getattr(opt, "tz", None)
    redact = getattr(opt, "redact", False)
    calls = [e for e in events if e.kind == "tool_call"]
    outputs = {}
    for e in events:
        if e.kind == "tool_output" and e.call_id and e.call_id not in outputs:
            outputs[e.call_id] = e

    def add(rule, sev, e, msg, **extra):
        if redact:
            msg = _REDACTED
            for key in ("task", "model"):
                if key in extra:
                    extra[key] = _REDACTED
        f = collections.OrderedDict([("rule", rule), ("severity", sev),
                                     ("line", e.line if e else None),
                                     ("time", iso(e.ts.astimezone(tz)) if e else None),
                                     ("message", msg)])
        f.update(extra)
        findings.append(f)

    # 1. 长休眠（工具休眠 + shell 里的 sleep）
    sleeps = []
    for e in calls:
        if e.category == "sleep":
            sec, kind = _sleep_seconds(e.args or {}), "工具"
        elif e.category == "shell":
            sec, kind = _shell_sleep_seconds(e.args or {}), "命令行"
        else:
            continue
        if sec is None:
            continue
        sleeps.append((e, sec))
        if sec > opt.sleep_max:
            out = outputs.get(e.call_id)
            note = ""
            if out is not None:
                note = "，实际 %s 后返回" % fmt_secs((out.ts - e.ts).total_seconds())
                if "interrupt" in (out.output or "").lower():
                    note += "（被新输入打断）"
            add("LONG_SLEEP", "高", e, "%s休眠请求 %s%s。等外部时间点应交给定时任务。" % (kind, fmt_secs(sec), note),
                requested_s=sec)

    # 2. 醒来又睡（连续两次休眠之间没有别的工具调用）
    chain = []
    chains = []
    idx = {id(e): i for i, e in enumerate(calls)}
    long_sleeps = [(e, s) for e, s in sleeps if s > opt.sleep_max]
    for i, (e, s) in enumerate(long_sleeps):
        if chain:
            prev_e, _ = chain[-1]
            if idx[id(e)] == idx[id(prev_e)] + 1:
                chain.append((e, s))
                continue
            if len(chain) > 1:
                chains.append(chain)
        chain = [(e, s)]
    if len(chain) > 1:
        chains.append(chain)
    for ch in chains:
        gaps = []
        for (pe, _), (ne, _) in zip(ch, ch[1:]):
            out = outputs.get(pe.call_id)
            if out is not None:
                gaps.append(round((ne.ts - out.ts).total_seconds(), 3))
        last_out = outputs.get(ch[-1][0].call_id)
        span_end = last_out.ts if last_out else ch[-1][0].ts
        add("SLEEP_CHAIN", "高", ch[0][0],
            "连续 %d 次长休眠，中间没有任何其他工具调用；醒来后 %s 秒就再次休眠；共请求 %s，实际跨度 %s。" % (
                len(ch), "、".join("%.1f" % g for g in gaps) or "?",
                fmt_secs(sum(s for _, s in ch)), fmt_secs((span_end - ch[0][0].ts).total_seconds())),
            count=len(ch), wake_to_next_sleep_s=gaps)

    # 3. 高频短轮询
    waits = []
    for e in calls:
        if e.category == "wait":
            args = e.args or {}
            ms = args.get("yield_time_ms", args.get("timeout_ms", args.get("ms")))
            try:
                ms = float(ms) if ms is not None else None
            except (TypeError, ValueError):
                ms = None
            waits.append((e, ms))
    short = [e for e, ms in waits if ms is not None and ms <= opt.poll_ms]
    win = opt.poll_window
    densest, dense_at = 0, None
    times = [e.ts.timestamp() for e in short]
    for i, t in enumerate(times):
        j = bisect.bisect_right(times, t + win)
        if j - i > densest:
            densest, dense_at = j - i, short[i]
    if len(short) >= opt.poll_count:
        add("POLL_BURST", "中", short[0],
            "共 %d 次 wait，其中 %d 次 ≤%d 毫秒；%s内最多 %d 次（从第 %s 行起）。考虑一次有界等待（lt watch）代替。" % (
                len(waits), len(short), opt.poll_ms, fmt_secs(win), densest, dense_at.line if dense_at else "?"),
            total_waits=len(waits), short_waits=len(short), densest_in_window=densest)

    # 4. 子代理档位漏传
    spawns = [e for e in calls if e.category == "spawn"]
    for e in spawns:
        args = e.args or {}
        model = args.get("model")
        effort = args.get("reasoning_effort") or args.get("effort")
        if e.effort_supported and model and not effort:
            add("SPAWN_NO_EFFORT", "中", e,
                "派子代理 %s 指定了模型 %s，却没传 %s，实际档位可能落到默认低档。" % (
                    args.get("task_name") or args.get("name") or "?", model, e.effort_parameter),
                task=args.get("task_name") or args.get("name"), model=model)

    # 5. 工具调用挂起很久（非休眠）
    sleep_ids = {id(e) for e, _ in sleeps}
    wait_ids = {id(e) for e, _ in waits}
    last_ts = events[-1].ts if events else None
    users = [e for e in events if e.kind == "user"]
    user_keys = [_event_order(e) for e in users]
    long_calls = []

    def add_long_call(e, out, msg, duration, **extra):
        long_calls.append((e, out))
        add("LONG_CALL", "高", e, msg, duration_s=round(duration, 3), **extra)

    for e in calls:
        if e.category == "spawn" or id(e) in sleep_ids or id(e) in wait_ids:
            continue
        out = outputs.get(e.call_id) if e.call_id else None
        if e.status == "running":
            i = bisect.bisect_right(user_keys, _event_order(e))
            if i < len(users) and (out is None or users[i].ts < out.ts):
                dur = (users[i].ts - e.ts).total_seconds()
                if dur > opt.call_max:
                    add_long_call(e, out, "%s 到用户发言（第 %s 行，%s）仍在运行。" % (
                        e.tool, users[i].line, fmt_secs(dur)),
                        dur, returned=False, observation_end_line=users[i].line)
                continue
        if out is not None:
            dur = (out.ts - e.ts).total_seconds()
            if dur > opt.call_max:
                add_long_call(e, out, "%s 调用 %s 后才返回。外层等待应设超时（lt run --timeout）。" % (
                    e.tool, fmt_secs(dur)), dur)
        elif e.call_id and last_ts is not None:
            dur = (last_ts - e.ts).total_seconds()
            if dur > opt.call_max:
                add_long_call(e, None, "%s 调用到日志结束（%s）都没有返回记录。" % (e.tool, fmt_secs(dur)),
                              dur, returned=False)

    # 6. 用户追问 / 打断
    interrupts, nudges = 0, 0
    prev_activity = None
    prev_call = None
    for e in events:
        if e.kind == "user":
            gap = (e.ts - prev_activity.ts).total_seconds() if prev_activity else None
            interrupted = False
            extra = {}
            if prev_call:
                c = prev_call
                o = outputs.get(c.call_id)
                pending = o is None or o.ts >= e.ts - dt.timedelta(seconds=2)
                if pending:
                    if o is not None and "interrupt" in (o.output or "").lower():
                        interrupted = True
                    elif c.status != "running" and (e.ts - c.ts).total_seconds() > opt.call_max:
                        interrupted = True
            if interrupted:
                interrupts += 1
                rule, severity, label = "USER_INTERRUPT", "中", "用户发言打断了正在等待的调用"
            elif _NUDGE_RE.search(e.text or ""):
                nudges += 1
                rule, severity, label = "USER_NUDGE", "低", "用户发言命中追问用词"
                order = _event_order(e)
                if (gap is not None and gap >= opt.call_max) or any(
                        _event_order(call) < order and (out is None or order < _event_order(out))
                        for call, out in long_calls):
                    severity = "中"
                    extra["after_silence"] = True
            else:
                continue
            add(rule, severity, e, "%s：「%s」%s" % (
                label, (e.text or "").strip().replace("\n", " ")[:60],
                "（距上一次代理动作 %s）" % fmt_secs(gap) if gap is not None else ""),
                gap_s=round(gap, 3) if gap is not None else None, interrupted=interrupted, **extra)
        elif e.kind in ("tool_call", "assistant"):  # 代理主动做的事；工具返回不算
            prev_activity = e
            if e.kind == "tool_call":
                prev_call = e

    by_name = collections.Counter(
        e.tool if not redact or e.tool in _PUBLIC_AUDIT_TOOLS else _REDACTED for e in calls)
    stats["first_event"] = iso(events[0].ts.astimezone(tz)) if events else None
    stats["last_event"] = iso(events[-1].ts.astimezone(tz)) if events else None
    stats["span_s"] = round((events[-1].ts - events[0].ts).total_seconds(), 3) if events else 0
    stats["tool_calls"] = len(calls)
    stats["tool_calls_by_name"] = dict(by_name.most_common())
    stats["assistant_messages"] = sum(1 for e in events if e.kind == "assistant")
    stats["user_messages"] = sum(1 for e in events if e.kind == "user")
    stats["sleep_requests_over_max"] = len(long_sleeps)
    stats["sleep_requested_s"] = round(sum(s for _, s in long_sleeps), 3)
    stats["wait_calls"] = len(waits)
    stats["short_wait_calls"] = len(short)
    stats["spawn_calls"] = len(spawns)
    stats["spawn_missing_effort"] = sum(1 for f in findings if f["rule"] == "SPAWN_NO_EFFORT")
    stats["user_interrupts"] = interrupts
    stats["user_nudges"] = nudges
    return findings, stats


_AGY_RUNNING_ID = re.compile(
    r"(?mi)^[^\r\n]{0,60}\bis running\b[^\r\n]{0,60}\bbackground task with task id:[ \t]*(\S+)[ \t]*$")
_AGY_COMPLETION = re.compile(
    r'(?mi)^\[Message\][^\r\n]*?\bTask id "([^"\r\n]+)" (finished|was cance[l]+ed)\b')
_AGY_USER_TEXT = re.compile(r"(?s)<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>")


def _agy_planner_events(planner, replies):
    ts, line, row = planner
    events = []
    content = _content_text(row.get("content"))
    if content:
        events.append(Event(ts, line, "assistant", text=content, status=_event_status(row.get("status"))))
    calls = row.get("tool_calls", [])
    paired = len(calls) == len(replies)
    for i, call in enumerate(calls):
        tool = call["name"]
        args = _as_args(call.get("args"))
        category = "shell" if tool == "run_command" else "other"
        command = args.get("CommandLine")
        if category == "shell" and isinstance(command, str):
            args = dict(args, command=command)
        call_id = "agy:%s:%d" % (line, i) if paired else None
        if paired:
            out_ts, out_line, response = replies[i]
            output = _content_text(response.get("content"))
            status = _event_status(response.get("status"))
            header = _AGY_RUNNING_ID.search(output) if status == "running" else None
            if header and category == "shell" and command and command in output:
                events.append(Event(out_ts, out_line, "tool_call", tool, category, args, header.group(1),
                                    output=output, status="running"))
                continue
            events.append(Event(out_ts, out_line, "tool_output", tool, category, call_id=call_id,
                                output=output, status=status))
        events.append(Event(ts, line, "tool_call", tool, category, args, call_id))
    if not paired:
        for out_ts, out_line, response in replies:
            events.append(Event(out_ts, out_line, "other", output=_content_text(response.get("content")),
                                status=_event_status(response.get("status"))))
    return events


def load_agy_events(path):
    events, planner_groups, system = [], [], []
    for physical_line, row in _iter_jsonl(path):
        ts = parse_ts(row.get("created_at"))
        if ts is None:
            continue
        line = row.get("step_index", physical_line)
        raw_type = row.get("type")
        status = _event_status(row.get("status"))
        if raw_type == "PLANNER_RESPONSE" and row.get("source") == "MODEL":
            planner_groups.append(((ts, line, row), []))
        elif raw_type == "GENERIC" and row.get("source") == "MODEL" and planner_groups:
            planner_groups[-1][1].append((ts, line, row))
        elif raw_type == "SYSTEM_MESSAGE" and row.get("source") == "SYSTEM":
            system.append((ts, line, row))
        elif raw_type == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
            content = _content_text(row.get("content"))
            match = _AGY_USER_TEXT.search(content)
            events.append(Event(ts, line, "user", text=match.group(1) if match else content, status=status))
        else:
            events.append(Event(ts, line, "other", status=status))

    for planner, replies in planner_groups:
        events.extend(_agy_planner_events(planner, replies))
    running = {e.call_id: e for e in events if e.kind == "tool_call" and e.status == "running"}
    for ts, line, row in system:
        output = _content_text(row.get("content"))
        match = _AGY_COMPLETION.search(output)
        call = running.get(match.group(1)) if match else None
        if call and ts >= call.ts:
            status = "done" if match.group(2).lower() == "finished" else "cancelled"
            events.append(Event(ts, line, "tool_output", call.tool, call.category,
                                call_id=call.call_id, output=output, status=status))
        else:
            events.append(Event(ts, line, "other", output=output, status=_event_status(row.get("status"))))
    return _sorted_events(events)


class AuditFormatError(ValueError):
    pass


def _at_path(row, path):
    if not path:
        return None
    for key in path.split("."):
        if not isinstance(row, dict):
            return None
        row = row.get(key)
    return row


def load_mapping_events(path, mapping_file):
    try:
        with open(mapping_file, encoding="utf-8-sig") as source:
            mapping = json.load(source)
    except (ValueError, UnicodeError):
        raise AuditFormatError("映射文件应为 UTF-8 JSON 对象")
    if not isinstance(mapping, dict):
        raise AuditFormatError("映射文件应为 UTF-8 JSON 对象")
    fields = mapping.get("fields", {})
    kinds = mapping.get("kinds", {})
    categories = mapping.get("tool_categories", {})
    spawn = mapping.get("spawn", {})
    if not all(isinstance(v, dict) for v in (fields, kinds, categories, spawn)):
        raise AuditFormatError("映射中的 fields、kinds、tool_categories、spawn 必须是对象")
    if not all(isinstance(v, str) and v for v in fields.values()) or not {"ts", "kind"} <= set(fields):
        raise AuditFormatError("映射 fields 必须包含 ts、kind，各字段使用点分隔路径")
    if not all(isinstance(v, str) and v in _EVENT_KINDS for v in kinds.values()):
        raise AuditFormatError("映射 kinds 包含未知的统一事件类型")
    if not all(isinstance(v, str) and v in _TOOL_CATEGORIES for v in categories.values()):
        raise AuditFormatError("映射 tool_categories 包含未知的统一工具类别")
    spawn_fields = {"model": spawn.get("model", "model"), "reasoning_effort": spawn.get("effort", "reasoning_effort"),
                    "task_name": spawn.get("task", "task_name")}
    effort_supported = spawn.get("effort_supported", True)
    if not isinstance(effort_supported, bool) or not all(isinstance(v, str) and v for v in spawn_fields.values()):
        raise AuditFormatError("映射 spawn 中的参数名必须是字符串，effort_supported 必须是布尔值")

    events = []
    for physical_line, row in _iter_jsonl(path):
        event = {key: _at_path(row, field) for key, field in fields.items()}
        ts = parse_ts(event.get("ts"))
        if ts is None:
            continue
        line = event.get("line")
        raw_kind = event.get("kind")
        kind = kinds.get(raw_kind, raw_kind) if isinstance(raw_kind, str) else "other"
        tool = event.get("tool")
        tool = tool if isinstance(tool, str) else ""
        category = categories.get(tool, "other")
        args = _as_args(event.get("args"))
        if kind == "tool_call" and category == "spawn":
            args = dict(args)
            for key, field in spawn_fields.items():
                if field in args:
                    args[key] = args[field]
        call_id = event.get("call_id")
        events.append(Event(
            ts, line if type(line) is int else physical_line, kind if kind in _EVENT_KINDS else "other",
            tool, category, args, str(call_id) if isinstance(call_id, (str, int)) else None,
            _content_text(event.get("text")), _content_text(event.get("output")) if event.get("output") is not None else None,
            _event_status(event.get("status")), effort_supported, spawn_fields["reasoning_effort"],
        ))
    return _sorted_events(events)


def _is_grok_row(row):
    kind = row.get("type")
    return isinstance(row.get("ts"), str) and (
        (kind == "turn_started" and isinstance(row.get("turn_number"), int) and
         isinstance(row.get("conversation_message_count"), int)) or
        (kind == "tool_completed" and isinstance(row.get("tool_call_id"), str) and
         isinstance(row.get("duration_ms"), int) and isinstance(row.get("tool_name"), str)))


def _grok_history(path):
    calls, results, users = {}, {}, {}
    companion = os.path.join(os.path.dirname(path), "chat_history.jsonl")
    if os.path.basename(path) != "events.jsonl" or not os.path.isfile(companion):
        return calls, results, users
    for line, row in _iter_jsonl(companion):
        kind = row.get("type")
        if kind == "assistant":
            for call in row.get("tool_calls") or []:
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    calls[call["id"]] = (call.get("name"), _as_args(call.get("arguments")))
        elif kind == "tool_result" and isinstance(row.get("tool_call_id"), str):
            results[row["tool_call_id"]] = _content_text(row.get("content"))
        elif kind == "user" and "synthetic_reason" not in row:
            turn = row.get("prompt_index")
            if isinstance(turn, int):
                users[turn] = (line - 1, _content_text(row.get("content")))
            elif not users and turn is None:
                users[0] = (line, _content_text(row.get("content")))
    return calls, results, users


def load_grok_events(path):
    history, results, users = _grok_history(path)
    events = []
    categories = {"run_terminal_command": "shell", "monitor": "shell",
                  "get_command_or_subagent_output": "wait"}
    seen_calls = set()
    for line, row in _iter_jsonl(path):
        if not _is_grok_row(row):
            continue
        ts = parse_ts(row["ts"])
        if ts is None:
            continue
        if row["type"] == "turn_started":
            number = row["turn_number"]
            user = users.get(number)
            if user is not None and user[0] == row["conversation_message_count"]:
                events.append(Event(ts, line, "user", text=user[1]))
                del users[number]
            continue

        call_id, tool, duration = row["tool_call_id"], row["tool_name"], row["duration_ms"]
        if not call_id or call_id in seen_calls or duration < 0:
            continue
        seen_calls.add(call_id)
        # Started rows lack call IDs. The completion gives the measured execution interval.
        start = ts - dt.timedelta(milliseconds=duration)
        category = categories.get(tool, "other")
        recorded_tool, args = history.get(call_id, (None, {}))
        args = args if recorded_tool == tool else {}
        events.append(Event(start, line, "tool_call", tool, category, args, call_id))
        events.append(Event(ts, line, "tool_output", tool, category, {}, call_id,
                            output=results.get(call_id), status=row.get("outcome")))
    return sorted(events, key=lambda e: (e.ts, e.line))


_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def _zstd_backend():
    try:
        from compression import zstd
    except ImportError:
        pass
    else:
        return "compression.zstd", zstd
    try:
        import zstandard
    except ImportError:
        pass
    else:
        return "zstandard", zstandard
    command = shutil.which("zstd.exe" if IS_WIN else "zstd")
    return ("zstd", command) if command else None


@contextlib.contextmanager
def _open_zstd_text(path):
    backend = _zstd_backend()
    if backend is None:
        raise AuditFormatError("缺少现有 Zstandard 后端（compression.zstd、zstandard 或 PATH 上的 zstd）")
    name, decoder = backend
    if name == "compression.zstd":
        try:
            with decoder.open(path, "rt", encoding="utf-8-sig") as text:
                yield text
        except (decoder.ZstdError, EOFError):
            raise AuditFormatError("Zstandard 解压失败") from None
    elif name == "zstandard":
        try:
            with open(path, "rb") as packed:
                reader = decoder.ZstdDecompressor().stream_reader(packed, read_across_frames=True)
                with io.TextIOWrapper(reader, encoding="utf-8-sig") as text:
                    yield text
        except decoder.ZstdError:
            raise AuditFormatError("Zstandard 解压失败") from None
    else:
        with subprocess.Popen([decoder, "-dc", "--", os.fspath(path)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as process:
            try:
                with io.TextIOWrapper(process.stdout, encoding="utf-8-sig") as text:
                    yield text
            except BaseException:
                if process.poll() is None:
                    process.kill()
                raise
            if process.wait() != 0:
                raise AuditFormatError("PATH 上的 zstd 解压失败")


def _is_deepseek_header(row):
    return (isinstance(row, dict) and row.get("type") == "session" and type(row.get("version")) is int
            and type(row.get("createdAt")) is int)


def _deepseek_json(raw, line):
    try:
        record = json.loads(raw)
    except ValueError:
        raise AuditFormatError("DeepSeek v4 第 %d 行不是有效 JSON" % line) from None
    if not isinstance(record, dict):
        raise AuditFormatError("DeepSeek v4 第 %d 行应为 JSON 对象" % line)
    return record


def _load_deepseek_stream(stream):
    header = _deepseek_json(stream.readline(), 1)
    if not _is_deepseek_header(header) or header["version"] != 4:
        raise AuditFormatError("DeepSeek 适配仅支持已验证的 v4 JSONL 会话")
    events, calls, finished = [], {}, set()
    epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    for line, raw in enumerate(stream, 2):
        if not raw.strip():
            continue
        row = _deepseek_json(raw, line)
        millis, data = row.get("time"), row.get("data")
        if type(millis) is not int or not isinstance(data, dict):
            continue
        try:
            ts = epoch + dt.timedelta(milliseconds=millis)
        except OverflowError:
            continue
        kind = row.get("type")
        if kind == "tool/call":
            name, call_id, seq = data.get("name"), data.get("callId"), row.get("seq")
            if not isinstance(name, str) or not isinstance(call_id, str) or type(seq) is not int:
                continue
            tool = "deepseek." + name
            category = _DEEPSEEK_CATEGORIES.get(name, "other")
            call = Event(ts, line, "tool_call", tool, category, _as_args(data.get("arguments")), call_id,
                         effort_supported=name != "subagent_fork")
            calls[call_id] = (seq, call)
            events.append(call)
        elif kind == "tool/result":
            msg, sources = data.get("message"), row.get("sourceEventSeqs")
            if not isinstance(msg, dict) or not isinstance(sources, list):
                continue
            call_id = msg.get("toolCallId")
            if not isinstance(call_id, str) or call_id not in calls or call_id in finished:
                continue
            seq, call = calls[call_id]
            if seq in sources:
                finished.add(call_id)
                events.append(Event(ts, line, "tool_output", call.tool, call.category, call_id=call_id,
                                    output=_content_text(msg.get("content")),
                                    status="error" if msg.get("isError") else "done"))
        elif kind == "assistant/message" and isinstance(data.get("message"), dict):
            events.append(Event(ts, line, "assistant", text=_content_text(data["message"].get("content"))))
        elif kind == "user/message" and isinstance(data.get("source"), dict) and data["source"].get("kind") == "user":
            events.append(Event(ts, line, "user", text=_content_text(data.get("content"))))
    return _sorted_events(events)


def load_deepseek_events(path):
    with open(path, "rb") as source:
        compressed = source.read(4) == _ZSTD_MAGIC
    if compressed:
        with _open_zstd_text(path) as stream:
            return _load_deepseek_stream(stream)
    with open(path, encoding="utf-8-sig") as stream:
        return _load_deepseek_stream(stream)


_EVENT_LOADERS = {
    "codex": load_codex_events, "agy": load_agy_events, "deepseek": load_deepseek_events, "grok": load_grok_events,
}


def _detect_event_format(path):
    with open(path, "rb") as source:
        if source.read(4) == _ZSTD_MAGIC:
            return "deepseek"
    records = _iter_jsonl(path, limit=20)
    try:
        for _, row in records:
            if _is_deepseek_header(row):
                return "deepseek"
            if (isinstance(row.get("payload"), dict) and row.get("timestamp") and
                    row.get("type") in ("session_meta", "response_item", "event_msg", "turn_context")) or (
                    isinstance(row.get("record_type"), str) and isinstance(row.get("event_type"), str)):
                return "codex"
            if (type(row.get("step_index")) is int and isinstance(row.get("created_at"), str) and
                    row.get("type") in ("PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE", "USER_INPUT")):
                return "agy"
            if _is_grok_row(row):
                return "grok"
    finally:
        records.close()
    raise AuditFormatError("无法识别日志格式；请用 --format 指定，支持项见 lt audit --list-formats")


def load_events(path, format_name="auto"):
    if format_name == "auto":
        format_name = _detect_event_format(path)
    if format_name.startswith("mapping:"):
        mapping_file = format_name.split(":", 1)[1]
        if not mapping_file:
            raise AuditFormatError("mapping: 后需要指定映射文件")
        return load_mapping_events(path, mapping_file)
    if format_name in _EVENT_LOADERS:
        return _EVENT_LOADERS[format_name](path)
    raise AuditFormatError("未知 --format 值；支持项见 lt audit --list-formats")


def _report_audit_error(path, error, redact):
    if isinstance(error, OSError):
        detail = "系统错误 %s" % error.errno if redact else str(error)
    elif isinstance(error, UnicodeError):
        detail = "日志不是 UTF-8 文本"
    else:
        detail = str(error)
    print("[lt] 读不了 %s：%s" % (_REDACTED if redact else path, detail), file=sys.stderr)


def cmd_events(a):
    try:
        events = load_events(a.path, a.format)
    except (OSError, AuditFormatError, UnicodeError) as error:
        _report_audit_error(a.path, error, a.redact)
        return 2
    public_status = {"completed", "running", "done", "cancelled", "canceled", "success", "error", "failed", "started"}
    for event in events:
        row = {"schema": EVENT_SCHEMA}
        row.update(event._asdict())
        del row["effort_parameter"]
        row["ts"] = iso(event.ts.astimezone(dt.timezone.utc))
        row["args"] = event.args or {}
        if a.redact:
            if event.tool and event.tool not in _PUBLIC_AUDIT_TOOLS:
                row["tool"] = _REDACTED
            if type(event.line) is not int:
                row["line"] = _REDACTED
            if event.status and event.status not in public_status:
                row["status"] = _REDACTED
            if event.args:
                row["args"] = {"redacted": _REDACTED}
            for key in ("call_id", "text", "output"):
                if row[key]:
                    row[key] = _REDACTED
        print(json.dumps(row, ensure_ascii=False))
    return 0


def cmd_audit(a):
    if getattr(a, "list_formats", False):
        print("auto")
        for name in _EVENT_LOADERS:
            print(name)
        print("mapping:<文件>")
        return 0
    paths = []
    for p in a.paths:
        if os.path.isdir(p):
            paths += sorted(glob.glob(os.path.join(p, "**", "*.jsonl"), recursive=True))
        else:
            paths += sorted(glob.glob(p)) or [p]
    if not paths:
        print("[lt] 没找到日志文件。", file=sys.stderr)
        return 2
    reports = []
    redact = getattr(a, "redact", False)
    format_name = getattr(a, "format", "auto")
    failed = False
    for p in paths:
        try:
            ev = load_events(p, format_name)
        except (OSError, AuditFormatError, UnicodeError) as error:
            _report_audit_error(p, error, redact)
            failed = True
            continue
        findings, stats = audit_events(ev, a)
        reports.append({"file": _REDACTED if redact else os.path.abspath(p),
                        "events": len(ev), "stats": stats, "findings": findings})
    if a.json:
        print(json.dumps(reports if len(reports) != 1 else reports[0], ensure_ascii=False, indent=2))
    else:
        for r in reports:
            s = r["stats"]
            print("== %s" % r["file"])
            print("   事件 %d 条，工具调用 %d 次，跨度 %s（%s → %s）" % (
                r["events"], s["tool_calls"], fmt_secs(s["span_s"]), s["first_event"], s["last_event"]))
            print("   长休眠 %d 次（共请求 %s）| wait %d 次（短轮询 %d）| 子代理 %d 个（漏档位 %d）"
                  "| 用户打断 %d 次 | 追问用词 %d 次" % (
                s["sleep_requests_over_max"], fmt_secs(s["sleep_requested_s"]), s["wait_calls"],
                s["short_wait_calls"], s["spawn_calls"], s["spawn_missing_effort"],
                s["user_interrupts"], s["user_nudges"]))
            if not r["findings"]:
                print("   没有发现问题。")
            for f in r["findings"]:
                print("   [%s] %-15s 第 %s 行 %s  %s" % (f["severity"], f["rule"], f["line"], f["time"], f["message"]))
            print()
    if failed:
        return 2
    if a.strict and any(r["findings"] for r in reports):
        return 1
    return 0


# ------------------------------------------------------------ lt wait-until

_WAKE_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_WAKE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?"
                        r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)")
_WAKE_STATES = {"pending", "blocked", "queuing", "queued", "fired", "failed", "missed", "cancelled", "rejected"}
_WINDOWS_DEVICE_NAME = re.compile(r"con|prn|aux|nul|(?:com|lpt)[0-9]")
_WAKE_MISSED_GRACE = dt.timedelta(minutes=2)
_WAKE_CRON_REMINDER = "触发后请删除这一行；cron 不带年份，明年同一天会再次触发"


def _wake_id(value):
    if not _WAKE_ID.fullmatch(value):
        raise argparse.ArgumentTypeError("唤醒 ID 只能包含小写英文字母、数字和连字符，最长 64 字符")
    if _WINDOWS_DEVICE_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("唤醒 ID 不能使用 Windows 保留的设备名")
    return value


def _wake_home():
    return os.path.realpath(os.path.expanduser(os.environ.get("LT_HOME") or "~/.lt"))


def _wake_home_source():
    return "env" if os.environ.get("LT_HOME") else "default"


def _wake_home_label(source):
    return {"env": "环境变量", "runner": "runner 工作区", "default": "默认 ~/.lt"}[source]


def _wake_timeout(value):
    seconds = parse_duration(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("--on-wake-timeout 要求有限的正时长")
    return seconds


def _wake_path(wake_id, home=None):
    return os.path.join(home or _wake_home(), "wakes", _wake_id(wake_id) + ".json")


def _same_wake_path(left, right):
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def _legacy_wake_home():
    return os.path.join(os.getcwd(), ".lt")


def _find_wake_path(a):
    if a.scheduled_home is not None or a.scheduled_owner is not None:
        if (not a.scheduled_home or not os.path.isabs(a.scheduled_home) or not a.scheduled_owner
                or a.cancel or a.legacy):
            raise ValueError("计划触发来源参数无效")
        return _wake_path(a.id, a.scheduled_home)
    legacy = _wake_path(a.id, _legacy_wake_home())
    if a.legacy:
        return legacy
    path = _wake_path(a.id)
    if os.path.lexists(legacy) and not _same_wake_path(path, legacy):
        if os.path.lexists(path):
            raise ValueError("全局和旧位置均有唤醒 ID %s；在原目录用 --legacy，或从其他目录操作全局记录" % a.id)
        return legacy
    return path


@contextlib.contextmanager
def _wake_lock(path, timeout=55):
    # Lock a stable sibling file so atomic JSON replacement does not change the lock.
    with open(path + ".lock", "a+b") as lock:
        if IS_WIN:
            import msvcrt

            def acquire():
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise OSError("唤醒记录锁忙：%s" % path) from exc
                time.sleep(0.05)
        yield


def _read_wake(path):
    with open(path, encoding="utf-8") as f:
        return _validate_wake(json.load(f), path)


def _validate_wake(record, path):
    required = ("id", "task", "resume", "scheduled_at", "status", "registration", "cwd", "receipts")
    if (not isinstance(record, dict) or record.get("schema") not in ("lt-wake/1", "lt-wake/2")
            or not all(isinstance(record.get(k), str) for k in required)
            or record["id"] + ".json" != os.path.basename(path)
            or record["status"] not in _WAKE_STATES or not parse_ts(record["scheduled_at"])
            or record["registration"] not in ("none", "cron", "windows", "runner")
            or ((record["registration"] == "windows" or record["schema"] == "lt-wake/2")
                and not (isinstance(record.get("owner"), str) and re.fullmatch(r"[0-9a-f]{32}", record["owner"])))
            or (record.get("on_wake") is not None and not isinstance(record["on_wake"], str))):
        raise ValueError("无效唤醒记录：%s" % path)
    return record


def _wake_start_time(at, delay, created_at, backend):
    if at:
        if not _WAKE_TIME.fullmatch(at):
            raise ValueError("--at 要求带时区的 ISO 8601 日期，例如 2026-12-03T09:00+08:00")
        scheduled_at = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
    else:
        scheduled_at = created_at + dt.timedelta(seconds=parse_duration(delay))
    scheduled_at = scheduled_at.astimezone(dt.timezone.utc)
    if scheduled_at <= created_at:
        raise ValueError("唤醒时间必须在未来")
    if backend == "cron" and (scheduled_at.second or scheduled_at.microsecond):
        scheduled_at = scheduled_at.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    elif backend == "windows" and scheduled_at.microsecond:
        scheduled_at = scheduled_at.replace(microsecond=0) + dt.timedelta(seconds=1)
    return scheduled_at


def _wake_local_time(value):
    return iso(parse_ts(value).astimezone())


def _wake_argv(record):
    return [sys.executable, "-X", "utf8", os.path.abspath(__file__), "wake", record["id"],
            "--scheduled-home", record.get("home") or _wake_home(), "--scheduled-owner", record["owner"]]


def _wake_cron_line(record):
    when = parse_ts(record["scheduled_at"]).astimezone()
    action = "cd %s && %s" % (
        shlex.quote(record["cwd"]), " ".join(shlex.quote(arg) for arg in _wake_argv(record)))
    if "\n" in action or "\r" in action:
        raise ValueError("cron 命令的文件路径不能包含换行")
    return ("%d %d %d %d * " % (when.minute, when.hour, when.day, when.month)
            + action.replace("%", r"\%"))


_WINDOWS_WAKE_QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$data = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__DATA__')) |
    ConvertFrom-Json
$name = $data.name
if ($name -cnotmatch '^lt-wake-[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$' -or
    (($data.test_only -or $env:LT_WAKE_TEST_ONLY -eq '1') -and $name -cnotmatch '^lt-wake-test-.+$')) {
    throw 'Invalid task name'
}
$task = $null
try {
    $task = Get-ScheduledTask -TaskPath '\' -TaskName $name
} catch {
    if ($_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound*') { throw }
}
"""

_WINDOWS_WAKE_REGISTER = r"""
if ($null -ne $task) { throw "Task already exists: $name" }
$start = [datetimeoffset]::ParseExact($data.when, "yyyy-MM-dd'T'HH:mm:sszzz",
    [System.Globalization.CultureInfo]::InvariantCulture)
if ($start.UtcDateTime -le [datetime]::UtcNow) { throw 'Scheduled time has already passed' }
$action = New-ScheduledTaskAction -Execute $data.exe -Argument $data.arguments -WorkingDirectory $data.cwd
$trigger = New-ScheduledTaskTrigger -Once -At ([datetime]$start.LocalDateTime)
$trigger.StartBoundary = $data.when
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Seconds $data.execution_limit_seconds)
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskPath '\' -TaskName $name -Description $data.owner -Action $action `
    -Trigger $trigger -Settings $settings -Principal $principal | Out-Null
"""

_WINDOWS_WAKE_CANCEL = r"""
if ($null -ne $task) {
    if ($task.Description -cne $data.owner) { throw "Task is not owned by this wake record: $name" }
    Unregister-ScheduledTask -TaskPath '\' -TaskName $name -Confirm:$false
}
"""


def _windows_wake_task(record, register):
    if not IS_WIN:
        raise ValueError("Windows 计划任务要求在 Windows 上执行")
    wake_id = _wake_id(record["id"])
    test_only = bool(record.get("test_scheduler_only")) or os.environ.get("LT_WAKE_TEST_ONLY") == "1"
    if test_only and not wake_id.startswith("test-"):
        raise ValueError("本次 Windows 计划任务操作只允许 test- 开头的唤醒 ID")
    data = {"name": "lt-wake-" + wake_id, "owner": "lt wake owner " + record["owner"], "test_only": test_only}
    if register:
        argv = _wake_argv(record)
        data.update({"exe": argv[0], "arguments": subprocess.list2cmdline(argv[1:]),
                     "cwd": record["cwd"], "when": parse_ts(record["scheduled_at"]).isoformat(timespec="seconds"),
                     "execution_limit_seconds": math.ceil(_wake_timeout(record.get("on_wake_timeout", "10m")) + 300)})
    payload = base64.b64encode(json.dumps(data).encode("utf-8")).decode("ascii")
    script = _WINDOWS_WAKE_QUERY.replace("__DATA__", payload)
    script += _WINDOWS_WAKE_REGISTER if register else _WINDOWS_WAKE_CANCEL
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                              "WindowsPowerShell", "v1.0", "powershell.exe")
    try:
        result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                capture_output=True, encoding="utf-8", errors="replace", timeout=25)
    except subprocess.TimeoutExpired as exc:
        raise OSError("Windows 计划任务操作超时：%s" % data["name"]) from exc
    if result.returncode:
        raise OSError("Windows 计划任务操作失败（%s，退出码 %d）：%s" %
                      (data["name"], result.returncode, (result.stderr or result.stdout).strip()[-2000:]))


def cmd_wait_until(a):
    backend = ("windows" if IS_WIN else "cron") if a.register == "auto" else a.register
    wake_id = a.id or uuid.uuid4().hex
    created_at = now()
    try:
        source = _wake_home_source()
        if source == "default" and os.environ.get("LT_HOME_REQUIRED") == "1":
            raise ValueError("LT_HOME_REQUIRED=1 时必须显式设置 LT_HOME，唤醒未登记")
        home = _wake_home()
        cwd = os.path.realpath(os.getcwd())
        session = a.session or os.environ.get("CODEX_THREAD_ID") or os.environ.get("LT_SESSION")
        if backend == "runner":
            if a.on_wake is not None:
                raise ValueError("--register runner 不允许 --on-wake")
            route = _runner_workspace(_runner_config(home), cwd)
            if route is None:
                raise ValueError("该目录未被唤醒执行器监视，请在回执里请主人运行 lt runner add \"%s\"" % cwd)
            if route["deliver"] == "queue" and not a.id:
                raise ValueError("queue 工作区登记时必须在命令中显式传入 --id")
            if len(a.task) + len(a.resume) > 8000:
                raise ValueError("runner 的 task 和 resume 合计不能超过 8000 字符")
            _runner_session(session)
            home, source = os.path.dirname(_runner_wake_directory(cwd, create=True)), "runner"
        path = _wake_path(wake_id, home)
        _wake_timeout(a.on_wake_timeout)
        scheduled_at = _wake_start_time(a.at, a.delay, created_at, backend)
        if not a.task.strip() or not a.resume.strip() or (a.on_wake is not None and not a.on_wake.strip()):
            raise ValueError("--task、--resume 和提供的 --on-wake 不能留空")
        origin_receipt = a.from_receipt or os.environ.get("LT_RECEIPT")
        record = {
            "schema": "lt-wake/2", "id": wake_id, "task": a.task, "resume": a.resume,
            "scheduled_at": scheduled_at.isoformat(timespec="microseconds"), "created_at": iso(created_at),
            "on_wake": a.on_wake, "on_wake_timeout": a.on_wake_timeout,
            "home": home, "home_source": source, "status": "pending", "registration": backend,
            "source": {"receipt": os.path.abspath(origin_receipt) if origin_receipt else None,
                       "session": session,
                       "pid": os.getpid(), "parent_pid": os.getppid()},
            "cwd": cwd, "receipts": os.path.abspath(os.environ.get("LT_RECEIPTS") or
                                                   os.path.join(cwd, ".lt", "receipts")),
            "on_wake_receipt": None, "owner": uuid.uuid4().hex,
        }
        if backend == "runner":
            record.update(signature_version=_RUNNER_SIGNATURE_VERSION, signature=_runner_signature(record))
        cron_line = _wake_cron_line(record) if backend == "cron" else None
        if backend == "windows":
            if not IS_WIN:
                raise ValueError("Windows 计划任务要求在 Windows 上执行")
            test_only = os.environ.get("LT_WAKE_TEST_ONLY") == "1"
            if test_only and not wake_id.startswith("test-"):
                raise ValueError("本次 Windows 计划任务操作只允许 test- 开头的唤醒 ID")
            record.update(test_scheduler_only=test_only, registration_status="registering")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _wake_lock(path):
            if os.path.lexists(path):
                raise ValueError("唤醒 ID 已存在：%s" % wake_id)
            atomic_write_json(path, record)
            if backend == "windows":
                try:
                    _windows_wake_task(record, register=True)
                except OSError as exc:
                    record.update(registration_status="failed", registration_error=str(exc))
                    try:
                        _windows_wake_task(record, register=False)
                    except OSError as cleanup_error:
                        record["cleanup_error"] = str(cleanup_error)
                    atomic_write_json(path, record)
                    raise OSError("%s；唤醒 ID：%s" % (exc, wake_id)) from exc
                record["registration_status"] = "registered"
                atomic_write_json(path, record)
    except (OSError, OverflowError, ValueError) as exc:
        print("[lt] %s" % exc, file=sys.stderr)
        return 2
    if cron_line:
        print(cron_line)
        print("[lt] " + _WAKE_CRON_REMINDER, file=sys.stderr)
    summary = "[lt] 已登记 %s 唤醒（%s）。本轮请结束，并写清下一步。" % (
        iso(scheduled_at.astimezone()), wake_id)
    print(summary, file=sys.stderr if cron_line else sys.stdout)
    print("[lt] 唤醒记录：%s（LT_HOME 来源：%s）" % (path, _wake_home_label(source)),
          file=sys.stderr if cron_line else sys.stdout)
    if backend == "runner":
        print(_RUNNER_SIGNATURE_PREFIX + record["signature"])
    return 0


def _wake_running(record, current):
    if not record.get("on_wake") or record.get("on_wake_finished_at"):
        return False
    if not record.get("fired_at"):
        return False
    pid = record.get("wake_pid")
    if isinstance(pid, int):
        return pid_alive(pid) is not False
    # v1 records did not store the wake PID. A run receipt can still identify it.
    if record.get("on_wake_receipt"):
        try:
            with open(record["on_wake_receipt"], encoding="utf-8") as f:
                receipt = json.load(f)
            if receipt.get("status") != "running":
                return False
            if isinstance(receipt.get("lt_pid"), int):
                return pid_alive(receipt["lt_pid"]) is not False
        except (OSError, ValueError):
            pass
    return current - parse_ts(record["fired_at"]) < dt.timedelta(minutes=15)


def _cleanup_windows_wake(path, record):
    if not IS_WIN or record["registration"] != "windows" or record.get("registration_status") == "removed":
        return
    try:
        _windows_wake_task(record, register=False)
    except (OSError, ValueError) as exc:
        record["cleanup_error"] = str(exc)
        atomic_write_json(path, record)
        raise
    record["registration_status"] = "removed"
    record.pop("cleanup_error", None)
    atomic_write_json(path, record)


def _wake_missed(record, current):
    return (record["registration"] != "runner" and record["status"] == "pending"
            and current - parse_ts(record["scheduled_at"]) >= _WAKE_MISSED_GRACE)


def cmd_wakes(a):
    records = []
    failed = False
    current = now()
    cwd = os.getcwd()
    homes = [_wake_home()]
    try:
        monitored = _runner_config(homes[0])["workspaces"]
    except (OSError, ValueError) as error:
        print("[lt] runner：%s" % error, file=sys.stderr)
        return 2
    print("[lt] LT_HOME：%s（%s）" % (homes[0], _wake_home_label(_wake_home_source())),
          file=sys.stderr if a.json else sys.stdout)
    legacy_home = _legacy_wake_home()
    if not _same_wake_path(homes[0], legacy_home):
        homes.append(legacy_home)
    paths = (path for home in homes for path in sorted(glob.glob(os.path.join(home, "wakes", "*.json"))))
    for path in paths:
        try:
            record = _read_wake(path)
            if a.here and not _same_wake_path(record["cwd"], cwd):
                continue
            if _wake_missed(record, current) or (a.prune and record["status"] != "pending"):
                with _wake_lock(path):
                    record = _read_wake(path)
                    if _wake_missed(record, current):
                        record.update(status="missed", missed_at=iso(current))
                        atomic_write_json(path, record)
                    if a.prune and record["status"] != "pending" and not _wake_running(record, current):
                        try:
                            _cleanup_windows_wake(path, record)
                        except (OSError, ValueError) as exc:
                            failed = True
                            print("[lt] %s" % exc, file=sys.stderr)
            if record["schema"] == "lt-wake/1" or _same_wake_path(os.path.dirname(os.path.dirname(path)), legacy_home):
                record["_legacy_location"] = True
                record["_runner_monitored"] = any(
                    _same_wake_path(os.path.dirname(path), os.path.join(work, ".lt", "wakes")) for work in monitored)
            records.append(record)
        except (OSError, ValueError) as exc:
            failed = True
            print("[lt] %s" % exc, file=sys.stderr)
    if a.json:
        print(json.dumps(records, ensure_ascii=False, indent=2))
    elif not records:
        print("[lt] 没有唤醒记录。")
    else:
        for record in records:
            invalid_registration = "（计划任务登记失败）" if record.get("registration_status") == "failed" else ""
            legacy_location = ""
            if record.get("_legacy_location"):
                legacy_location = "（执行器监视中）" if record["_runner_monitored"] else "（无执行器）"
            failed_resume = "（续会话退出码 %s）" % record["on_wake_exit_code"] if record.get("on_wake_exit_code") else ""
            rejected = "（%s）" % record["rejection_reason"] if record.get("rejection_reason") else ""
            state = _runner_blocked_label(record) if record["status"] == "blocked" else record["status"]
            queued = parse_ts(record.get("queued_at"))
            delivered = parse_ts(record.get("delivered_at"))
            if state == "queued" and queued:
                state = "queued（已排队 %s，等桌面版执行）" % queued.astimezone().strftime("%H:%M")
            if state == "fired" and delivered:
                state = "fired（已执行 %s）" % delivered.astimezone().strftime("%H:%M")
            print("%s  %s  %s%s  %s  %s%s%s%s" % (
                _wake_local_time(record["scheduled_at"]), state,
                record["id"], legacy_location, record["task"], record["resume"], invalid_registration, failed_resume, rejected))
    return 2 if failed else 0


def cmd_wake(a):
    try:
        path = _find_wake_path(a)
        if not os.path.isfile(path):
            raise ValueError("找不到唤醒记录：%s" % a.id)
        with _wake_lock(path):
            record = _read_wake(path)
            if (a.scheduled_owner is not None
                    and (record["schema"] != "lt-wake/2" or record["owner"] != a.scheduled_owner)):
                raise ValueError("计划触发与唤醒记录的所有权不匹配：%s" % a.id)
            if (a.legacy and record["schema"] != "lt-wake/1") or (
                    record["schema"] == "lt-wake/1" and not _same_wake_path(record["cwd"], os.getcwd())):
                raise ValueError("旧唤醒记录只能在登记它的原目录操作：%s" % a.id)
            if a.cancel:
                if record["status"] != "cancelled":
                    if record["registration"] == "windows" and not IS_WIN:
                        raise ValueError("Windows 计划任务要求在 Windows 上执行")
                    if not _wake_running(record, now()):
                        _cleanup_windows_wake(path, record)
                    record.update(status="cancelled", cancelled_at=iso(now()))
                    atomic_write_json(path, record)
                print("[lt] 已取消唤醒（%s）。" % a.id)
                return 0
            if record["registration"] == "runner":
                raise ValueError("runner 记录由宿主机 lt runner tick 触发")
            if record["status"] in ("fired", "cancelled"):
                print("[lt] 唤醒（%s）状态 %s。" % (a.id, record["status"]))
                return (record.get("on_wake_exit_code") or 0) if record["status"] == "fired" else 0
            if record.get("registration_status") == "failed":
                raise ValueError("Windows 计划任务登记失败：%s" % a.id)
            fired_at = now()
            if fired_at < parse_ts(record["scheduled_at"]):
                raise ValueError("尚未到唤醒时间：%s" % _wake_local_time(record["scheduled_at"]))
            if a.scheduled_owner and record.get("registration_status") == "removed":
                raise ValueError("对应的计划任务已移除：%s" % a.id)
            record.update(status="fired", fired_at=iso(fired_at), wake_pid=os.getpid())
            atomic_write_json(path, record)

        def receipt_ready(receipt_path):
            with _wake_lock(path):
                current = _read_wake(path)
                current["on_wake_receipt"] = receipt_path
                atomic_write_json(path, current)

        result = 0
        try:
            print("[lt] 已触发唤醒（%s）。%s" % (a.id, record["resume"]), flush=True)
            if record["registration"] == "cron":
                print("[lt] " + _WAKE_CRON_REMINDER, flush=True)
            if record.get("on_wake"):
                result = None
                timeout = record.get("on_wake_timeout", "10m")
                _wake_timeout(timeout)
                opts = build_parser().parse_args([
                    "run", "--timeout", timeout, "--name", "wake-" + a.id, "--note", record["task"],
                    "--receipts", record["receipts"], "--cwd", record["cwd"], "--shell", "--", record["on_wake"],
                ])
                with tempfile.TemporaryDirectory(prefix="lt-wake-", dir=os.path.dirname(path)) as tmp:
                    message_file = os.path.join(tmp, "message.txt")
                    with open(message_file, "w", encoding="utf-8", newline="") as message:
                        message.write("[定时唤醒 %s] %s" % (record["id"], record["resume"]))
                    child_env = {"LT_WAKE_ID": record["id"],
                                 "LT_WAKE_SESSION": (record.get("source") or {}).get("session") or "",
                                 "LT_WAKE_MESSAGE_FILE": message_file}
                    result = cmd_run(opts, receipt_ready=receipt_ready, child_env=child_env)
        finally:
            with _wake_lock(path):
                current = _read_wake(path)
                current["wake_finished_at"] = iso(now())
                if record.get("on_wake"):
                    current.update(on_wake_exit_code=result, on_wake_finished_at=current["wake_finished_at"])
                atomic_write_json(path, current)
                try:
                    _cleanup_windows_wake(path, current)
                except (OSError, ValueError) as exc:
                    print("[lt] 计划任务清理失败：%s；可用 lt wakes --prune 重试。" % exc, file=sys.stderr)
                    if result == 0:
                        result = 2
        return result
    except (OSError, ValueError) as exc:
        print("[lt] %s" % exc, file=sys.stderr)
        return 2


# ------------------------------------------------------------------ 入口

_RUNNER_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RUNNER_TASK_NAME = "lt-runner"
_RUNNER_LOG_SEGMENT = 512 * 1024


def _runner_config(home):
    path = os.path.join(home, "runner.json")
    try:
        with open(path, encoding="utf-8-sig") as stream:
            config = json.load(stream)
    except FileNotFoundError:
        return {"templates": {}, "workspaces": {}, "max_late": "24h"}
    if (not isinstance(config, dict) or not isinstance(config.get("templates"), dict)
            or not isinstance(config.get("workspaces"), dict)):
        raise ValueError("runner.json 需要 templates 和 workspaces 对象")
    for work, entry in config["workspaces"].items():
        if isinstance(entry, str):
            entry = {"template": entry, "deliver": "exec"}
        if (not os.path.isabs(work) or not isinstance(entry, dict) or not isinstance(entry.get("template"), str)
                or entry.get("deliver", "exec") not in ("exec", "queue")):
            raise ValueError("runner 工作区需要绝对路径、模板及合法投递方式")
        config["workspaces"][work] = entry = dict(entry, deliver=entry.get("deliver", "exec"))
        if type(entry.get("tasks", False)) is not bool or entry.get("tasks") and entry["deliver"] != "queue":
            raise ValueError("runner 工作区 tasks 必须是布尔值，开启时需要 queue 投递")
        if entry.get("tasks"):
            _runner_task_options(config, entry)
    return config


def _runner_workspace(config, workspace):
    return next((name for path, name in config["workspaces"].items() if _same_wake_path(path, workspace)), None)


def _runner_task_options(config, route):
    options = {}
    for name, default in (("stall_after", "10m"), ("owner_quiet", "10m"), ("report_every", "30m")):
        seconds = parse_duration(route.get(name, config.get(name, default)))
        if not math.isfinite(seconds) or seconds < 0 or (not seconds and name != "owner_quiet"):
            raise ValueError("runner %s 需要有效时长" % name)
        options[name] = seconds
    limit = route.get("nudge_max", config.get("nudge_max", 5))
    if type(limit) is not int or limit < 1:
        raise ValueError("runner nudge_max 必须是正整数")
    options["nudge_max"] = limit
    return options


def _runner_template(config, name, mode="exec"):
    entry = config["templates"].get(name)
    if not isinstance(entry, dict):
        raise ValueError("runner 续会话模板未配置：%s" % name)
    prefix, codex_home = entry.get("prefix"), entry.get("codex_home")
    if (not isinstance(prefix, list) or not prefix or not all(isinstance(x, str) and "\x00" not in x for x in prefix)
            or not os.path.isabs(prefix[0]) or not isinstance(codex_home, str) or not os.path.isabs(codex_home)):
        raise ValueError("runner 模板需要绝对可执行文件、参数数组与绝对 CODEX_HOME")
    if (entry.get("mode", "exec") != mode or
            (mode == "queue" and (prefix[1:] != ["queue"] or IS_WIN and not prefix[0].lower().endswith(".exe")))):
        raise ValueError("runner 模板模式不匹配：%s" % name)
    return prefix, codex_home


_APPX_CODEX_PATH = re.compile(
    r"OpenAI\.Codex_[0-9]+(?:\.[0-9]+){3}_x64__([a-z0-9]+)[/\\]app[/\\]resources[/\\]codex\.exe",
    re.IGNORECASE,
)
_APPX_CODEX_EXE = ("app", "resources", "codex.exe")
_APPX_CODEX_QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$packages = @(Get-AppxPackage -Name OpenAI.Codex | Select-Object Name, PublisherId, InstallLocation,
    @{Name='Version';Expression={$_.Version.ToString()}})
ConvertTo-Json -InputObject $packages -Compress
"""


class _QueueNotStarted(OSError):
    """Queue failed before the executable started."""


def _appx_codex_candidate(package, windows_apps, publisher):
    if not isinstance(package, dict) or package.get("Name") != "OpenAI.Codex" or package.get("PublisherId") != publisher:
        return None
    location, version = package.get("InstallLocation"), package.get("Version")
    if (not isinstance(location, str) or "\x00" in location or not os.path.isabs(location)
            or not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){3}", version)):
        return None
    try:
        if os.path.normcase(os.path.commonpath([location, windows_apps])) != os.path.normcase(windows_apps):
            return None
    except ValueError:
        return None
    version = tuple(map(int, version.split(".")))
    exe = os.path.join(location, *_APPX_CODEX_EXE)
    if (os.path.normcase(os.path.realpath(location)) != os.path.normcase(os.path.realpath(windows_apps))
            and _runner_inside(location, windows_apps) and _runner_inside(exe, windows_apps)
            and os.path.isfile(exe)):
        return version, exe
    return None


def _runner_query_codex_packages():
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                              "WindowsPowerShell", "v1.0", "powershell.exe")
    try:
        result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", _APPX_CODEX_QUERY],
                                capture_output=True, encoding="utf-8-sig", timeout=10,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise _QueueNotStarted("Get-AppxPackage 退出码 %d：%s" % (result.returncode, result.stderr.strip()))
        packages = json.loads(result.stdout)
        if not isinstance(packages, list):
            raise ValueError("预期包数组")
    except (ValueError, subprocess.TimeoutExpired) as error:
        raise _QueueNotStarted("Get-AppxPackage 查询失败：%s" % error) from error
    return packages


def _runner_queue_executable(home, configured, *, cache_result=True):
    if not IS_WIN or os.path.exists(configured):
        return configured
    program_files = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles", r"C:\Program Files")
    windows_apps = os.path.join(program_files, "WindowsApps")
    try:
        relative = os.path.relpath(configured, windows_apps)
    except ValueError:  # A separate drive cannot contain the expected package path.
        return configured
    match = _APPX_CODEX_PATH.fullmatch(relative)
    if not match:
        return configured
    publisher = match[1]
    key = hashlib.sha256(os.path.normcase(configured).encode("utf-8")).hexdigest()
    cache = os.path.join(home, "runner-codex-" + key + ".json")
    try:
        with open(cache, encoding="utf-8") as stream:
            candidate = _appx_codex_candidate(json.load(stream), windows_apps, publisher)
        if candidate:
            return candidate[1]
    except (OSError, ValueError):
        pass
    try:
        packages = _runner_query_codex_packages()
        valid = ((candidate, package) for package in packages
                 if (candidate := _appx_codex_candidate(package, windows_apps, publisher)))
        best = max(valid, key=lambda entry: entry[0], default=None)
    except _QueueNotStarted:
        raise
    except (OSError, ValueError) as error:
        raise _QueueNotStarted("Get-AppxPackage 查询失败：%s" % error) from error
    if best is None:
        raise _QueueNotStarted("Get-AppxPackage 未找到可用的 OpenAI.Codex：%s" % configured)
    if cache_result:
        with contextlib.suppress(OSError):
            atomic_write_json(cache, best[1])
    return best[0][1]


def _runner_task_queue_process(argv, *, capture_output, **options):
    # Keep process creation separate from communication. An I/O error after Popen
    # returns cannot certify non-delivery and must never authorize a retry.
    pipes = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE) if capture_output else {}
    timeout = options.pop("timeout")
    try:
        process = subprocess.Popen(argv, **pipes, **options)
    except OSError as error:
        raise _QueueNotStarted(str(error)) from error
    with process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            process.kill()
            raise
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _runner_conflict_options(config, name):
    entry = config["templates"][name]
    retry = _wake_timeout(entry.get("conflict_retry", config.get("conflict_retry", "5m")))
    wait = _wake_timeout(entry.get("conflict_wait", config.get("conflict_wait", "6h")))
    policy = entry.get("on_conflict", config.get("on_conflict", "notify"))
    limit = entry.get("conflict_max_attempts", config.get("conflict_max_attempts", 100))
    if policy not in ("notify", "new_session"):
        raise ValueError("runner on_conflict 只接受 notify 或 new_session")
    if type(limit) is not int or limit < 1:
        raise ValueError("runner conflict_max_attempts 必须是正整数")
    return retry, wait, policy, limit


def _runner_session(session):
    if not isinstance(session, str) or not _RUNNER_SESSION_ID.fullmatch(session):
        raise ValueError("runner 会话 ID 必须是小写 UUID（8-4-4-4-12）")
    return session


def _runner_inside(path, directory):
    path, directory = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(directory))
    try:
        return os.path.commonpath([path, directory]) == directory
    except ValueError:
        return False


def _runner_path_check(path, directory=False, status=None):
    if status is None:
        status = os.lstat(path)
    special = getattr(status, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    right_type = stat.S_ISDIR(status.st_mode) if directory else stat.S_ISREG(status.st_mode)
    if special or not right_type or (not directory and status.st_nlink != 1):
        raise ValueError("runner 不接受重解析点或非普通路径：%s" % path)


def _runner_stable_dirs(workspace, *leaves):
    paths = [workspace, os.path.join(workspace, ".lt")]
    paths.extend(os.path.join(workspace, ".lt", leaf) for leaf in leaves)
    return _runner_stable_directories(paths)


@contextlib.contextmanager
def _runner_stable_directories(paths):
    """On Windows, deny delete/rename sharing while using sandbox-writable paths."""
    if not IS_WIN:
        for path in paths:
            _runner_path_check(path, directory=True)
        yield
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    invalid = ctypes.c_void_p(-1).value
    handles = []
    try:
        for path in paths:
            handle = create(path, 0, 3, None, 3, 0x02200000, None)
            if handle == invalid:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.append(handle)
            _runner_path_check(path, directory=True)
        yield
    finally:
        for handle in reversed(handles):
            close(handle)


def _runner_directory(workspace, leaf, create=False):
    path = workspace
    for segment in (".lt", leaf):
        path = os.path.join(path, segment)
        if create:
            os.makedirs(path, exist_ok=True)
        _runner_path_check(path, directory=True)
    return path


def _runner_wake_directory(workspace, create=False):
    return _runner_directory(workspace, "wakes", create)


def _runner_record_path(workspace, wake_id):
    path = os.path.join(_runner_wake_directory(workspace), _wake_id(wake_id) + ".json")
    _runner_path_check(path)
    if os.path.lexists(path + ".lock"):
        _runner_path_check(path + ".lock")
    return path


@contextlib.contextmanager
def _runner_open_regular(path, writable=False):
    if IS_WIN:
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        access = 0xC0000000 if writable else 0x80000000
        handle = create(path, access, 0 if writable else 7, None, 3, 0x00200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, (os.O_RDWR if writable else os.O_RDONLY) | os.O_BINARY)
        except OSError:
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle(handle)
            raise
    else:
        fd = os.open(path, (os.O_RDWR if writable else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r+b" if writable else "rb") as stream:
        _runner_path_check(path, status=os.fstat(stream.fileno()))
        yield stream


def _runner_read_bytes(path):
    with _runner_open_regular(path) as stream:
        return stream.read()


_RUNNER_SIGNATURE_VERSION = "lt-wake-sig/2"
_RUNNER_SIGNATURE_PREFIX = "[lt] 唤醒签名 " + _RUNNER_SIGNATURE_VERSION + " "
_RUNNER_SIGNATURE_OLD = "签名版本过旧，请重新登记"


def _runner_cwd_path(path):
    if IS_WIN:
        if path.startswith("\\\\?\\UNC\\"):
            path = "\\\\" + path[8:]
        elif path.startswith("\\\\?\\"):
            path = path[4:]
    return os.path.normcase(os.path.normpath(path))


def _runner_signature(record):
    fields = {key: record[key] for key in ("id", "task", "resume", "scheduled_at", "created_at", "owner")}
    fields["session"] = _runner_session(record["source"].get("session"))
    fields["cwd"] = _runner_cwd_path(record["cwd"])
    plain = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def _runner_rollouts(directory, depth, session):
    if depth == 3:
        suffix = re.compile(r"-" + re.escape(session) +
                            r"(?:_" + _RUNNER_SESSION_ID.pattern + r")?\.jsonl\Z")
        with os.scandir(directory) as entries:
            yield from (entry.path for entry in entries
                        if entry.name.startswith("rollout-") and suffix.search(entry.name))
        return
    width = 4 if depth == 0 else 2
    with os.scandir(directory) as entries:
        for entry in entries:
            if len(entry.name) != width or not entry.name.isascii() or not entry.name.isdigit():
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
            try:
                with _runner_stable_directories([entry.path]):
                    yield from _runner_rollouts(entry.path, depth + 1, session)
            except (OSError, ValueError):
                continue


class _RunnerRollout:
    """Iterate the verified files' event bodies, oldest first."""

    def __init__(self, parts, tail_bytes):
        self.parts = parts
        if tail_bytes is not None:
            # The virtual stream consists only of event bodies, not the
            # repeated session_meta lines. Never scan a skipped file's body.
            remaining = tail_bytes
            selected = []
            for part in reversed(parts):
                stream, header_end, end = part
                body = max(0, end - header_end)
                if remaining <= 0:
                    break
                offset = max(header_end, end - remaining)
                stream.seek(offset)
                if offset > header_end:
                    stream.readline(remaining)
                selected.append(part)
                remaining -= body
            self.parts = list(reversed(selected))

    def tell(self):
        return self.parts[0][0].tell() if self.parts else 0

    def __iter__(self):
        for index, (stream, _, _) in enumerate(self.parts):
            final = index == len(self.parts) - 1
            for line in stream:
                # An unfinished earlier segment is never a complete event.
                # Leave the final one's handling to the existing readers.
                if not final and not line.endswith(b"\n"):
                    continue
                yield line


@contextlib.contextmanager
def _runner_open_rollout(codex_home, workspace, session, tail_bytes=None):
    root = os.path.join(codex_home, "sessions")
    with _runner_stable_directories([codex_home, root]):
        candidates = list(_runner_rollouts(root, 0, session))
        if len(candidates) > 32:
            raise ValueError("会话分段过多")
        # Two ordinary files are still ambiguous, not valid named segments.
        if not candidates or sum(path.endswith("-" + session + ".jsonl") for path in candidates) > 1:
            raise ValueError("没有找到唯一的来源会话 rollout")
        with contextlib.ExitStack() as stack:
            parts = []
            for path in candidates:
                directories = []
                parent = os.path.dirname(path)
                while parent != root:
                    directories.insert(0, parent)
                    parent = os.path.dirname(parent)
                stack.enter_context(_runner_stable_directories(directories))
                stream = stack.enter_context(_runner_open_regular(path))
                entry = json.loads(stream.readline())
                meta = entry.get("payload") if isinstance(entry, dict) and entry.get("type") == "session_meta" else None
                if not isinstance(meta, dict) or meta.get("id") != session:
                    raise ValueError("来源 rollout 第一行的会话 ID 不符")
                cwd = meta.get("cwd")
                if not isinstance(cwd, str) or _runner_cwd_path(cwd) != _runner_cwd_path(workspace):
                    raise ValueError("来源 rollout 的工作区不符")
                at = parse_ts(entry.get("timestamp"))
                if at is None and len(candidates) > 1:
                    raise ValueError("来源 rollout 第一行的时间无效")
                header_end = stream.tell()
                end = os.fstat(stream.fileno()).st_size
                parts.append((at, os.path.basename(path), stream, header_end, end))
            parts.sort(key=lambda part: part[:2])
            yield _RunnerRollout([part[2:] for part in parts], tail_bytes)


def _runner_rollout_events(stream):
    for line in stream:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("type") == "event_msg" and isinstance(row.get("payload"), dict):
            yield row.get("timestamp"), row["payload"]


def _runner_register_args(command, wake_id):
    def matches(argv):
        if not argv:
            return False
        words = [item.strip("\"'") for item in argv]
        exe = re.split(r"[/\\]", words[0])[-1].lower()
        if exe in ("lt", "lt.exe"):
            offset = 1
        elif re.fullmatch(r"(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?", exe):
            script = 1
            while script < len(words) and words[script] in ("-B", "-E", "-I", "-s", "-S", "-u", "-X"):
                script += 2 if words[script] == "-X" else 1
            if script >= len(words) or re.split(r"[/\\]", words[script])[-1].lower() != "lt.py":
                return False
            offset = script + 1
        else:
            return False
        if words[offset:offset + 1] != ["wait-until"]:
            return False
        opts = words[offset + 1:]
        if "--" in opts:
            opts = opts[:opts.index("--")]

        def has(flag, value):
            return any(word == flag + "=" + value or word == flag and opts[i + 1:i + 2] == [value]
                       for i, word in enumerate(opts))

        opts = [word.split("=", 1)[0] + "=" + word.split("=", 1)[1].strip("\"'")
                if word.startswith("--") and "=" in word else word for word in opts]
        return has("--register", "runner") and has("--id", wake_id) and "--help" not in opts and "-h" not in opts

    if not isinstance(command, list) or not command or not all(isinstance(x, str) for x in command):
        return False
    if matches(command):
        return True
    if re.split(r"[/\\]", command[0])[-1].lower() not in (
            "powershell", "powershell.exe", "pwsh", "pwsh.exe", "cmd", "cmd.exe", "bash", "sh", "zsh"):
        return False
    if len(command) < 3 or command[-2].lower() not in ("-command", "-c", "/c"):
        return False
    lexer = shlex.shlex(command[-1], posix=False, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    segment = []
    try:
        for token in lexer:
            if token and all(c in ";&|\n" for c in token):
                if matches(segment):
                    return True
                segment = []
            else:
                segment.append(token)
    except ValueError:
        return False
    return matches(segment)


def _runner_verify_origin(codex_home, work, session, record):
    if record.get("signature_version") != _RUNNER_SIGNATURE_VERSION:
        raise ValueError(_RUNNER_SIGNATURE_OLD)
    digest = _runner_signature(record)
    if digest != record.get("signature"):
        raise ValueError("唤醒签名与记录内容不一致")
    created = parse_ts(record.get("created_at"))
    if created is None:
        raise ValueError("唤醒记录缺少有效的登记时间")
    signed = _RUNNER_SIGNATURE_PREFIX + digest
    with _runner_open_rollout(codex_home, work, session) as stream:
        for at, payload in _runner_rollout_events(stream):
            if payload.get("type") != "item_completed" or payload.get("thread_id") != session:
                continue
            item = payload.get("item")
            if (not isinstance(item, dict) or item.get("type") != "CommandExecution"
                    or item.get("status") != "completed" or item.get("exit_code") != 0):
                continue
            if not _runner_register_args(item.get("command"), record["id"]):
                continue
            output = item.get("aggregated_output")
            if not isinstance(output, str) or signed not in output.splitlines():
                continue
            started = payload.get("started_at_ms")
            try:
                invoked = dt.datetime.fromtimestamp(started / 1000, dt.timezone.utc) if type(started) is int else parse_ts(at)
            except (OverflowError, OSError, ValueError):
                continue
            if invoked is not None and invoked <= created + dt.timedelta(minutes=2):
                return
    raise ValueError("来源 rollout 缺少同一次、时间有效的登记调用与签名输出")


def _runner_log(home, row, name="runner.log"):
    path = os.path.join(home, name)
    line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with _wake_lock(path, timeout=2):
        if os.path.exists(path) and os.path.getsize(path) + len(line) > _RUNNER_LOG_SEGMENT:
            os.replace(path, path + ".1")
        with open(path, "ab") as stream:
            stream.write(line)


def _runner_incidents(home):
    db = sqlite3.connect(os.path.join(home, "runner-incidents.sqlite3"), timeout=2)
    db.row_factory = sqlite3.Row
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS incidents (
            at REAL NOT NULL, kind TEXT NOT NULL, workspace TEXT NOT NULL, id TEXT NOT NULL,
            reason TEXT NOT NULL, receipt TEXT NOT NULL, dedup TEXT UNIQUE)""")
        db.execute("""CREATE TABLE IF NOT EXISTS rejected_payloads (
            at REAL NOT NULL, workspace TEXT NOT NULL, id TEXT NOT NULL, raw_prefix_b64 TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS queue_claims (
            signature TEXT PRIMARY KEY NOT NULL, workspace TEXT NOT NULL, wake_id TEXT NOT NULL,
            first_claimed_at TEXT NOT NULL, attempts INTEGER NOT NULL, last_result TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS exec_claims (
            workspace TEXT NOT NULL, wake_id TEXT NOT NULL, owner TEXT NOT NULL,
            first_claimed_at TEXT NOT NULL, claim TEXT NOT NULL, last_result TEXT NOT NULL,
            PRIMARY KEY (workspace, wake_id, owner))""")
        db.commit()
    except sqlite3.Error:
        db.close()
        raise
    return db


def _runner_queue_key(detail, record):
    signature = record.get("signature")
    return (signature if isinstance(signature, str) else None,
            _runner_cwd_path(detail["workspace"]), detail["id"])


def _runner_claim_queue(home, detail, record):
    key = _runner_queue_key(detail, record)
    with contextlib.closing(_runner_incidents(home)) as db, db:
        if db.execute("""INSERT OR IGNORE INTO queue_claims VALUES (?, ?, ?, ?, 1, 'queuing')""",
                      (*key, iso(now()))).rowcount:
            return 1
        if db.execute("""UPDATE queue_claims SET attempts=attempts+1, last_result='queuing'
                      WHERE signature=? AND workspace=? AND wake_id=? AND last_result='retry' AND attempts<4""",
                      key).rowcount:
            return db.execute("SELECT attempts FROM queue_claims WHERE signature=?", key[:1]).fetchone()[0]
    return None


def _runner_queue_result(home, detail, record, result, attempts=None):
    key = _runner_queue_key(detail, record)
    with contextlib.closing(_runner_incidents(home)) as db, db:
        if attempts is None:
            db.execute("""UPDATE queue_claims SET last_result=?
                        WHERE signature=? AND workspace=? AND wake_id=? AND last_result IN ('queuing','retry')""",
                       (result, *key))
        elif not db.execute("""UPDATE queue_claims SET last_result=?
                             WHERE signature=? AND workspace=? AND wake_id=?
                               AND attempts=? AND last_result='queuing'""",
                            (result, *key, attempts)).rowcount:
            raise ValueError("宿主排队认领已变化")


def _runner_exec_key(detail, record):
    return _runner_cwd_path(detail["workspace"]), detail["id"], record["owner"]


def _runner_claim_exec(home, detail, record, claim):
    key = _runner_exec_key(detail, record)
    with contextlib.closing(_runner_incidents(home)) as db, db:
        if record["status"] == "pending":
            return bool(db.execute("INSERT OR IGNORE INTO exec_claims VALUES (?, ?, ?, ?, ?, 'claimed')",
                                   (*key, iso(now()), claim)).rowcount)
        return bool(db.execute("""UPDATE exec_claims SET claim=?, last_result='claimed'
                                  WHERE workspace=? AND wake_id=? AND owner=? AND claim=? AND last_result='blocked'""",
                               (claim, *key, record.get("runner_claim"))).rowcount)


def _runner_exec_result(home, detail, record, claim, result):
    key = _runner_exec_key(detail, record)
    with contextlib.closing(_runner_incidents(home)) as db, db:
        allowed = ("claimed", "claimed" if result == "running" else "running")
        if not db.execute("""UPDATE exec_claims SET last_result=?
                            WHERE workspace=? AND wake_id=? AND owner=? AND claim=?
                              AND last_result IN (?, ?)""", (result, *key, claim, *allowed)).rowcount:
            raise ValueError("宿主 exec 认领已变化")


def _runner_incident(home, kind, detail, reason, receipt, dedup=None, hint=None, rejected_prefix=None):
    row = dict(detail, at=time.time(), kind=kind, reason=" ".join(reason.splitlines()), receipt=receipt)
    with contextlib.closing(_runner_incidents(home)) as db, db:
        db.execute("DELETE FROM incidents WHERE at < ? AND dedup IS NULL", (row["at"] - 86400,))
        db.execute("DELETE FROM rejected_payloads WHERE at < ?", (row["at"] - 86400,))
        added = db.execute("""INSERT OR IGNORE INTO incidents
            (at, kind, workspace, id, reason, receipt, dedup) VALUES
            (:at, :kind, :workspace, :id, :reason, :receipt, :dedup)""", dict(row, dedup=dedup)).rowcount
        if added and rejected_prefix is not None:
            encoded = base64.b64encode(rejected_prefix).decode("ascii")
            db.execute("INSERT INTO rejected_payloads VALUES (?, ?, ?, ?)",
                       (row["at"], row["workspace"], row["id"], encoded))
    if added and IS_WIN:
        try:
            _runner_launch(home, dict(row, hint=hint) if hint else row, "_notify")
        except OSError as error:
            _runner_notification_log(home, row, str(error))
    return bool(added)


def _runner_notification_log(home, row, error=None):
    with contextlib.suppress(OSError):
        _runner_log(home, {"at": iso(now()), "notification": "failed" if error else "submitted",
                           "workspace": row["workspace"], "id": row["id"], "kind": row.get("kind"), "error": error},
                    "runner-notifications.log")


_WINDOWS_RUNNER_TOAST = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$data = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine())) | ConvertFrom-Json
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]
$null = [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]
$null = [Windows.UI.Notifications.NotificationSetting, Windows.UI.Notifications, ContentType=WindowsRuntime]
$null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime]
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)
$setting = $notifier.Setting
if ($null -ne $setting -and $setting -ne 'Enabled') { throw "Notifications unavailable: $setting" }
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text/><text/><text/></binding></visual></toast>')
$nodes = $xml.GetElementsByTagName('text')
$nodes.Item(0).InnerText = "lt: $($data.id)"
$nodes.Item(1).InnerText = if ($data.hint) { "$($data.reason)`n$($data.hint)" } else {
    "$($data.reason)`n$($data.workspace)"
}
$receipt = [string]$data.receipt
$workspacePrefix = ([string]$data.workspace).TrimEnd('\') + '\'
if ($receipt.StartsWith($workspacePrefix, [StringComparison]::OrdinalIgnoreCase)) {
    $receipt = $receipt.Substring($workspacePrefix.Length)
}
$nodes.Item(2).InnerText = if ($data.hint) { "$($data.workspace)`n回执：$receipt" } else { "回执：$receipt" }
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$notifier.Show($toast)
"""


def _runner_notify(home, row):
    if not IS_WIN:
        return
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                              "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    command = base64.b64encode(_WINDOWS_RUNNER_TOAST.encode("utf-16-le")).decode("ascii")
    data = base64.b64encode(json.dumps(row, ensure_ascii=False).encode("utf-8")) + b"\n"
    try:
        result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
                                input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        error = (_decode(result.stderr).strip() or "PowerShell 退出码 %d" % result.returncode) if result.returncode else None
    except (OSError, subprocess.TimeoutExpired) as exc:
        error = str(exc)
    _runner_notification_log(home, row, error)


class _RunnerOutput:
    def __init__(self, session):
        self.conflict_line = re.compile(
            rb"(?:Error: thread/resume: )?thread/resume failed: thread " + session.encode("ascii") +
            rb" already has an active writer(?: \(code -32600\))?")
        self.conflict = False
        self.started = False
        self.session = None

    def stdout(self, line):
        try:
            event = json.loads(line)
        except ValueError:
            if line.strip():
                self.started = True
            return
        kind = event.get("type") if isinstance(event, dict) else None
        if isinstance(kind, str) and (kind in ("turn.started", "turn.completed") or kind.startswith("item.")):
            self.started = True
        if kind == "thread.started" and self.session is None:
            ident = event.get("thread_id")
            if isinstance(ident, str) and _RUNNER_SESSION_ID.fullmatch(ident):
                self.session = ident

    def stderr(self, line):
        self.conflict |= bool(self.conflict_line.fullmatch(line.rstrip(b"\r")))


def _runner_command(home, action):
    return [sys.executable, "-B", "-X", "utf8", os.path.abspath(__file__), "runner", "--runner-home", home, action]


def _runner_launch(home, packet, action="_deliver"):
    flags = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN else {"start_new_session": True}
    with tempfile.TemporaryFile(dir=home) as message:
        message.write(json.dumps(packet, ensure_ascii=False).encode("utf-8"))
        message.seek(0)
        return subprocess.Popen(_runner_command(home, action), stdin=message, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, cwd=home, **flags)


def _runner_reject(home, path, detail, error, record=None, rejected_prefix=None):
    if record is None:
        record = {"schema": "lt-wake/2", "owner": uuid.uuid4().hex, "id": detail["id"],
                  "task": "runner", "resume": "", "scheduled_at": iso(now()), "registration": "runner",
                  "cwd": detail["workspace"], "receipts": os.path.join(detail["workspace"], ".lt", "receipts")}
    reason = str(error)
    record.update(status="rejected", rejected_at=iso(now()), rejection_reason=reason)
    atomic_write_json(path, record)
    _runner_incident(home, "rejected", detail, reason, path, rejected_prefix=rejected_prefix)


def _runner_validate_record(record, workspace):
    if record.get("on_wake") is not None:
        raise ValueError("runner 拒绝记录内的 on_wake")
    if os.path.normcase(os.path.normpath(record["cwd"])) != os.path.normcase(workspace):
        raise ValueError("runner 拒绝不一致的工作目录")
    if not isinstance(record.get("source"), dict):
        raise ValueError("runner 缺少合法来源会话")
    if not isinstance(record.get("owner"), str) or not re.fullmatch(r"[0-9a-f]{32}", record["owner"]):
        raise ValueError("runner 缺少合法登记所有者")
    session = _runner_session(record["source"].get("session"))
    limit = record.get("on_wake_timeout", "10m")
    if not isinstance(limit, str):
        raise ValueError("runner 记录的 on_wake_timeout 必须是字符串")
    _wake_timeout(limit)
    return session, limit


_RUNNER_CONFLICT = "会话被桌面版占用"
_RUNNER_CONFLICT_EXPIRED = "会话被桌面版占用，已超过等待时限"


def _runner_blocked_timing(record):
    since, attempt, deadline = (parse_ts(record.get(key))
                                for key in ("conflict_since", "next_attempt_at", "conflict_deadline"))
    count = record.get("conflict_attempts")
    if (not since or not attempt or not deadline or not since <= attempt <= deadline
            or type(count) is not int or count < 1):
        raise ValueError("runner blocked 记录的冲突时间或次数无效")
    return attempt, deadline


def _runner_fallback_message(record, session, workspace, late):
    receipt_dir = os.path.join(workspace, ".lt", "receipts")
    return "\n".join((
        "[定时唤醒 %s] 原会话 %s 被桌面版占用，这是一个新会话，看不到原来的对话。" % (record["id"], session),
        "任务：%s" % record["task"],
        "醒来要做的事：%s" % record["resume"],
        "原定时间：%s，迟到 %s" % (_wake_local_time(record["scheduled_at"]), fmt_secs(late)),
        "回执目录：%s" % receipt_dir,
        "先运行 `lt last -n 5` 和 `lt wakes --here` 了解上一轮停在哪里。",
    ))


def _runner_blocked_label(record):
    try:
        attempt, deadline = _runner_blocked_timing(record)
    except ValueError:
        return "blocked（冲突时间或次数无效）"
    return "blocked（%s，第 %d 次，下次 %s，截止 %s）" % (
        _RUNNER_CONFLICT, record["conflict_attempts"],
        attempt.astimezone().strftime("%H:%M"), deadline.astimezone().strftime("%H:%M"))


def _runner_fail_queue(home, path, record, detail, reason):
    record.update(status="failed", failed_at=iso(now()), failure_reason=reason)
    atomic_write_json(path, record)
    _runner_incident(home, "failed", detail, reason, record.get("queue_receipt") or path)


def _runner_queue_delivery(codex_home, workspace, session, record):
    start = parse_ts(record.get("queue_started_at"))
    if start is None:
        return None
    marker = "[定时唤醒 %s]" % record["id"]
    turns = set()
    with _runner_open_rollout(codex_home, workspace, session) as stream:
        for at, payload in _runner_rollout_events(stream):
            time_at = parse_ts(at)
            if not time_at or time_at < start or payload.get("thread_id", session) != session:
                continue
            turn = payload.get("turn_id")
            if not isinstance(turn, str):
                continue
            if payload.get("type") == "task_started":
                attribution = payload.get("turn_attribution")
                if isinstance(attribution, dict) and attribution.get("turn_trigger") == "queue":
                    turns.add(turn)
            elif payload.get("type") == "item_completed" and turn in turns:
                item = payload.get("item")
                if not isinstance(item, dict) or item.get("type") != "UserMessage":
                    continue
                parts = item.get("content")
                if isinstance(parts, list) and parts and isinstance(parts[0], dict):
                    text = parts[0].get("text")
                    if isinstance(text, str) and text.startswith(marker):
                        return time_at
    return None


def _runner_poll_queue(home, path, record, detail, codex_home, session, current):
    try:
        delivered = _runner_queue_delivery(codex_home, detail["workspace"], session, record)
    except (OSError, ValueError):
        delivered = None
    if delivered:
        record.update(status="fired", fired_at=iso(delivered), delivered_at=iso(delivered))
        atomic_write_json(path, record)
    else:
        queued_at = parse_ts(record.get("queued_at"))
        if queued_at and not record.get("queue_notice_at") and current >= queued_at + dt.timedelta(minutes=2):
            record["queue_notice_at"] = iso(current)
            atomic_write_json(path, record)
            _runner_incident(home, "queue_waiting", detail, "已排进会话，打开桌面版里的这个会话后执行", path)


def _runner_submit_queue(home, path, record, detail, prefix, codex_home, session, late):
    try:
        if "\x00" in record["resume"] or len(record["task"]) + len(record["resume"]) > 8000:
            raise ValueError("queue 文本含 NUL 或超过 8000 字符")
        _runner_verify_origin(codex_home, detail["workspace"], session, record)
    except (OSError, KeyError, ValueError) as error:
        _runner_reject(home, path, detail, error, record)
        return None
    workspace = detail["workspace"]
    receipt_dir = _runner_directory(workspace, "receipts", create=True)
    attempts = _runner_claim_queue(home, detail, record)
    if attempts is None:
        _runner_reject(home, path, detail, ValueError("这条唤醒已经排过"), record)
        return None
    receipt = os.path.join(receipt_dir, "queue-%s-%d.json" % (record["id"], attempts))
    elapsed = int(late // 60)
    suffix = "（迟到 %d 分钟）" % elapsed if elapsed else ""
    message = "[定时唤醒 %s]%s %s" % (record["id"], suffix, record["resume"])
    receipt_data = {"configured_path": prefix[0], "actual_path": None, "argv": None, "exit_code": None}
    env = dict(os.environ, CODEX_HOME=codex_home)
    record.update(status="queuing", queue_started_at=iso(now()), queue_attempts=attempts, queue_receipt=receipt)
    atomic_write_json(path, record)
    with _runner_stable_dirs(workspace, "receipts"):
        try:
            executable = _runner_queue_executable(home, prefix[0])
            argv = [executable, *prefix[1:], "--thread", session, "--message=" + message]
            receipt_data.update(actual_path=executable, argv=argv)
            flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WIN else {}
            result = subprocess.run(argv, cwd=workspace, env=env, shell=False, capture_output=True, timeout=10, **flags)
        except (OSError, subprocess.TimeoutExpired) as error:
            _runner_queue_result(home, detail, record, "unknown", attempts)
            atomic_write_json(receipt, dict(receipt_data, error=str(error)))
            _runner_fail_queue(home, path, record, detail, "排队结果未知")
            return None
        atomic_write_json(receipt, dict(receipt_data, exit_code=result.returncode, verified_origin=True,
                                        stdout=_decode(result.stdout), stderr=_decode(result.stderr)))
    record["queue_exit_code"] = result.returncode
    if result.returncode == 0:
        _runner_queue_result(home, detail, record, "queued", attempts)
        record.update(status="queued", queued_at=iso(now()))
        atomic_write_json(path, record)
    elif attempts >= 4:
        _runner_queue_result(home, detail, record, "failed", attempts)
        _runner_fail_queue(home, path, record, detail, "queue 退出码 %d，已达到重试次数上限" % result.returncode)
    else:
        _runner_queue_result(home, detail, record, "retry", attempts)
        record["status"] = "pending"
        atomic_write_json(path, record)
    return dict(detail, deliver="queue", exit_code=result.returncode)


def _runner_tick(home, config):
    started = now()
    max_late = parse_duration(config.get("max_late", "24h"))
    if not math.isfinite(max_late) or max_late < 0:
        raise ValueError("runner max_late 必须是有限时长")
    log = {"at": iso(started), "scanned": 0, "triggered": [], "missed": [], "errors": []}
    if any(route.get("tasks") for route in config["workspaces"].values()):
        try:
            lt_task_runner = _load_task_module("lt_task_runner")
            # Observe active wakes before their tick can change queuing or queued to terminal states.
            log["tasks"] = lt_task_runner.tick(home, config, current=started, core=sys.modules[__name__])
        except (ImportError, OSError, ValueError, sqlite3.Error) as error:
            log["errors"].append({"kind": "tasks", "error": str(error)})
    for path, route in config["workspaces"].items():
        template, mode = route["template"], route["deliver"]
        workspace = os.path.realpath(path)
        log["scanned"] += 1
        try:
            if _runner_inside(home, workspace):
                raise ValueError("runner 配置必须位于被监视目录之外")
            prefix, codex_home = _runner_template(config, template, mode)
            if mode == "exec":
                _, _, policy, max_attempts = _runner_conflict_options(config, template)
            wake_dir = _runner_wake_directory(workspace)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            log["errors"].append({"workspace": workspace, "error": str(error)})
            continue
        for candidate in sorted(glob.glob(os.path.join(wake_dir, "*.json"))):
            wake_id = os.path.splitext(os.path.basename(candidate))[0]
            detail = {"workspace": workspace, "id": wake_id}
            try:
                with contextlib.ExitStack() as guards:
                    guards.enter_context(_runner_stable_dirs(workspace, "wakes"))
                    try:
                        record_path = _runner_record_path(workspace, wake_id)
                    except (ValueError, argparse.ArgumentTypeError) as error:
                        # A reparse point or unsafe filename cannot be written back safely.
                        if _runner_incident(home, "rejected", detail, str(error),
                                            os.path.join(home, "runner-incidents.sqlite3"),
                                            "%s\n%s" % (os.path.normcase(workspace), wake_id)):
                            log["errors"].append(dict(detail, error=str(error)))
                        continue
                    guards.enter_context(_wake_lock(record_path, timeout=0))
                    raw = _runner_read_bytes(record_path)
                    try:
                        record = _validate_wake(json.loads(raw.decode("utf-8")), record_path)
                    except ValueError as error:
                        _runner_reject(home, record_path, detail, error, rejected_prefix=raw[:4096])
                        log["errors"].append(dict(detail, error=str(error)))
                        continue
                    if record["registration"] != "runner":
                        continue
                    state = record["status"]
                    if (mode == "queue" and state in ("pending", "queued", "queuing")
                            and record.get("signature_version") != _RUNNER_SIGNATURE_VERSION):
                        _runner_reject(home, record_path, detail, ValueError(_RUNNER_SIGNATURE_OLD), record)
                        log["errors"].append(dict(detail, error=record["rejection_reason"]))
                        continue
                    if state == "queuing":
                        _runner_queue_result(home, detail, record, "unknown")
                        _runner_fail_queue(home, record_path, record, detail, "排队结果未知")
                        continue
                    if state not in ("pending", "blocked", "queued"):
                        continue
                    blocked = state == "blocked"
                    try:
                        session, limit = _runner_validate_record(record, workspace)
                        if blocked:
                            attempt, deadline = _runner_blocked_timing(record)
                    except ValueError as error:
                        _runner_reject(home, record_path, detail, error, record)
                        log["errors"].append(dict(detail, error=str(error)))
                        continue
                    current = now()
                    late = (current - parse_ts(record["scheduled_at"])).total_seconds()
                    if state == "queued":
                        if mode == "queue":
                            _runner_poll_queue(home, record_path, record, detail, codex_home, session, current)
                        continue
                    if mode == "queue" and blocked:
                        _runner_reject(home, record_path, detail, ValueError("exec 重试记录不能切换到 queue"), record)
                        continue
                    fallback = False
                    claim = uuid.uuid4().hex
                    if blocked:
                        if current >= deadline or record["conflict_attempts"] >= max_attempts:
                            if policy == "notify":
                                if not _runner_claim_exec(home, detail, record, claim):
                                    _runner_reject(home, record_path, detail, ValueError("这条 exec 唤醒已经认领"), record)
                                    log["errors"].append(dict(detail, error=record["rejection_reason"]))
                                    continue
                                _runner_exec_result(home, detail, record, claim, "failed")
                                reason = ("会话被桌面版占用，已达到重试次数上限"
                                          if current < deadline else _RUNNER_CONFLICT_EXPIRED)
                                record.update(status="failed", failed_at=iso(current),
                                              failure_reason=reason)
                                atomic_write_json(record_path, record)
                                _runner_incident(home, "failed", detail, reason, record_path)
                                continue
                            fallback = True
                        elif current < attempt:
                            continue
                    elif late < 0:
                        continue
                    elif late > max_late:
                        record.update(status="missed", missed_at=iso(now()))
                        atomic_write_json(record_path, record)
                        _runner_incident(home, "missed", detail, "超过唤醒容许的迟到时限", record_path)
                        log["missed"].append(detail)
                        continue
                    if mode == "queue":
                        submitted = _runner_submit_queue(home, record_path, record, detail, prefix,
                                                         codex_home, session, late)
                        if submitted:
                            log["triggered"].append(submitted)
                        elif record["status"] == "rejected":
                            log["errors"].append(dict(detail, error=record["rejection_reason"]))
                        continue
                    if not _runner_claim_exec(home, detail, record, claim):
                        _runner_reject(home, record_path, detail, ValueError("这条 exec 唤醒已经认领"), record)
                        log["errors"].append(dict(detail, error=record["rejection_reason"]))
                        continue
                    minutes = int(late // 60)
                    delay = "，迟到 %d 分钟" % minutes if minutes else ""
                    message = (_runner_fallback_message(record, session, workspace, late) if fallback else
                               "[定时唤醒 %s%s] %s" % (wake_id, delay, record["resume"]))
                    packet = dict(detail, claim=claim, owner=record["owner"], template=template, session=session, limit=limit,
                                  fallback=fallback, message=message)
                    if not blocked:
                        for key in ("conflict_since", "conflict_attempts", "next_attempt_at", "conflict_deadline",
                                    "fallback_session"):
                            record.pop(key, None)
                    for key in ("on_wake_exit_code", "on_wake_finished_at", "on_wake_receipt"):
                        record.pop(key, None)
                    record.update(status="fired", fired_at=iso(now()), runner_claim=claim)
                    atomic_write_json(record_path, record)
                    try:
                        proc = _runner_launch(home, packet)
                    except OSError as error:
                        _runner_exec_result(home, detail, record, claim, "failed")
                        record.update(on_wake_exit_code=EXIT_SPAWN_ERROR, on_wake_finished_at=iso(now()), runner_error=str(error))
                        if fallback:
                            record.update(status="failed", failure_reason="无法启动新会话执行进程")
                        atomic_write_json(record_path, record)
                        reason = "无法启动新会话执行进程" if fallback else "无法启动续会话执行进程"
                        _runner_incident(home, "failed", detail, reason, record_path)
                        raise
                    record["wake_pid"] = proc.pid
                    atomic_write_json(record_path, record)
                    log["triggered"].append(dict(detail, pid=proc.pid))
            except (OSError, ValueError, argparse.ArgumentTypeError, sqlite3.Error) as error:
                log["errors"].append(dict(detail, error=str(error)))
    log["seconds"] = round((now() - started).total_seconds(), 3)
    _runner_log(home, log)
    print(json.dumps(log, ensure_ascii=False))
    return 0


def _runner_deliver(home, config):
    packet = json.load(sys.stdin.buffer)
    work, template, wake_id = (packet[key] for key in ("workspace", "template", "id"))
    route = _runner_workspace(config, work)
    if not route or route["template"] != template or route["deliver"] != "exec" or _runner_inside(home, work):
        raise ValueError("runner 交付的工作区或模板已失效")
    prefix, codex_home = _runner_template(config, template)
    retry, wait, policy, max_attempts = _runner_conflict_options(config, template)
    session = _runner_session(packet["session"])
    path = _runner_record_path(work, wake_id)
    fallback = packet.get("fallback") is True
    if fallback and policy != "new_session":
        raise ValueError("runner 新会话兜底策略已变更")
    detail = {"workspace": work, "id": wake_id}

    @contextlib.contextmanager
    def claimed_record():
        _runner_record_path(work, wake_id)
        with _wake_lock(path):
            record = _validate_wake(json.loads(_runner_read_bytes(path).decode("utf-8")), path)
            if (record["registration"] != "runner" or record.get("on_wake") is not None
                    or record["status"] != "fired" or record.get("runner_claim") != packet["claim"]
                    or record.get("owner") != packet["owner"]):
                raise ValueError("runner 记录已不符合本次触发声明")
            yield record

    def set_receipt(file):
        with claimed_record() as record:
            record["on_wake_receipt"] = file
            atomic_write_json(path, record)

    with _runner_stable_dirs(work, "wakes"):
        with claimed_record() as record:
            _runner_exec_result(home, detail, record, packet["claim"], "running")
        receipt_dir = _runner_directory(work, "receipts", create=True)
        command = [*prefix, "-"] if fallback else [*prefix, "resume", session, "-"]
        opts = build_parser().parse_args([
            "run", "--timeout", packet["limit"], "--name", "runner-" + wake_id, "--note", "lt runner",
            "--cwd", work, "--receipts", receipt_dir, "--quiet", "--", *command,
        ])
        result = EXIT_SPAWN_ERROR
        completed = {}
        output = _RunnerOutput(session)

        try:
            with _runner_stable_dirs(work, "receipts"), tempfile.TemporaryFile(dir=home) as message:
                message.write(packet["message"].encode("utf-8"))
                message.seek(0)
                result = cmd_run(opts, receipt_ready=set_receipt,
                                 child_env={"CODEX_HOME": codex_home, "PYTHONUTF8": "1"}, input_stream=message,
                                 receipt_finished=completed.update, observe_line=output.stdout,
                                 observe_stderr=output.stderr)
        finally:
            with claimed_record() as record:
                startup_conflict = completed.get("status") == "failed" and output.conflict and not output.started
                result = _runner_finish(home, path, record, detail, result, completed, fallback, output.session,
                                        startup_conflict, retry, wait, policy, max_attempts)
    return result


def _runner_finish(home, path, record, detail, result, completed, fallback, new_session, startup_conflict,
                   retry, wait, policy, max_attempts):
    finished = now()
    receipt = (os.path.join(detail["workspace"], ".lt", "receipts", completed["id"] + ".json")
               if completed else path)
    incident = None
    if fallback:
        if new_session is not None:
            record["fallback_session"] = new_session
        if result == 0 and new_session is not None:
            incident = ("fallback", "已在新会话中继续 %s" % new_session, None)
        else:
            reason = ("新会话命令退出码 %d" % result if result else "新会话输出缺少有效的会话 ID")
            result = result or 1
            record.update(status="failed", failed_at=iso(finished), failure_reason=reason)
            incident = ("failed", reason, None)
    elif result:
        if startup_conflict:
            count = record.get("conflict_attempts", 0)
            since = parse_ts(record.get("conflict_since")) or finished
            deadline = parse_ts(record.get("conflict_deadline")) or since + dt.timedelta(seconds=wait)
            delay = retry if count + 1 < max_attempts else 0
            attempt = min(finished + dt.timedelta(seconds=delay), deadline)
            record.update(status="blocked", conflict_since=iso(since), conflict_attempts=count + 1,
                          next_attempt_at=iso(attempt), conflict_deadline=iso(deadline))
            if count == 0:
                action = "改开新会话" if policy == "new_session" else "放弃"
                hint = "完全退出，或重启后别打开此会话。下次重试将续上。截止 %s，届时%s。" % (
                    deadline.astimezone().strftime("%m-%d %H:%M"), action)
                incident = ("blocked", _RUNNER_CONFLICT, hint)
        else:
            reason = "续会话退出码 %d" % result
            record.update(status="failed", failed_at=iso(finished), failure_reason=reason)
            incident = ("failed", reason, None)
    record.update(on_wake_exit_code=result, on_wake_finished_at=iso(finished))
    _runner_exec_result(home, detail, record, record["runner_claim"], record["status"])
    try:
        if incident:
            kind, reason, hint = incident
            _runner_incident(home, kind, detail, reason, receipt, hint=hint)
    finally:
        atomic_write_json(path, record)
    return result


def _runner_list_active(home, config):
    for watched in config["workspaces"]:
        workspace = os.path.realpath(watched)
        if _runner_inside(home, workspace):
            continue
        with contextlib.suppress(ValueError, OSError):
            wake_dir = _runner_wake_directory(workspace)
            with _runner_stable_dirs(workspace, "wakes"):
                for candidate in sorted(glob.glob(os.path.join(wake_dir, "*.json"))):
                    wake_id = os.path.splitext(os.path.basename(candidate))[0]
                    with contextlib.suppress(ValueError, OSError, argparse.ArgumentTypeError):
                        record_path = _runner_record_path(workspace, wake_id)
                        record = _validate_wake(json.loads(_runner_read_bytes(record_path).decode("utf-8")), record_path)
                        if record["registration"] != "runner":
                            continue
                        if record["status"] in ("queuing", "queued"):
                            yield {"kind": record["status"], "workspace": workspace, "id": wake_id,
                                   "queue_attempts": record.get("queue_attempts"),
                                   "queued_at": record.get("queued_at")}
                        elif record["status"] == "blocked":
                            _runner_validate_record(record, workspace)
                            attempt, deadline = _runner_blocked_timing(record)
                            yield {"kind": "blocked", "workspace": workspace, "id": wake_id,
                                   "conflict_attempts": record["conflict_attempts"],
                                   "next_attempt_at": iso(attempt), "conflict_deadline": iso(deadline)}


_WINDOWS_RUNNER_TASK = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$data = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__DATA__')) | ConvertFrom-Json
$task = $null
try { $task = Get-ScheduledTask -TaskPath '\' -TaskName 'lt-runner' }
catch { if ($_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound*') { throw } }
if ($data.operation -eq 'status') {
    if ($null -eq $task) { return }
    if ($task.Description -cne $data.owner) { throw 'lt-runner is owned by another runner home' }
    foreach ($action in $task.Actions) {
        if ($action.Execute) { $action.Execute }
    }
} elseif ($data.operation -eq 'install') {
    if ($null -ne $task) { throw 'Task already exists: lt-runner' }
    $action = New-ScheduledTaskAction -Execute $data.exe -Argument $data.args -WorkingDirectory $data.cwd
    $trigger = New-ScheduledTaskTrigger -Once -At ([datetime]::Now.AddMinutes(1)) `
        -RepetitionInterval (New-TimeSpan -Minutes 1)
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
    $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskPath '\' -TaskName 'lt-runner' -Description $data.owner -Action $action `
        -Trigger $trigger -Settings $settings -Principal $principal | Out-Null
} elseif ($data.operation -eq 'uninstall' -and $null -ne $task) {
    if ($task.Description -cne $data.owner) { throw 'lt-runner is owned by another runner home' }
    Unregister-ScheduledTask -TaskPath '\' -TaskName 'lt-runner' -Confirm:$false
}
"""


def _windows_runner_task(home, operation, **data):
    signature = hashlib.sha256(os.path.normcase(os.path.realpath(home)).encode("utf-8")).hexdigest()
    data.update(operation=operation, owner="lt runner home " + signature)
    encoded = base64.b64encode(json.dumps(data).encode("utf-8")).decode("ascii")
    script = _WINDOWS_RUNNER_TASK.replace("__DATA__", encoded)
    script = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                              "WindowsPowerShell", "v1.0", "powershell.exe")
    result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", script],
                            capture_output=True, encoding="utf-8", errors="replace", timeout=25)
    if result.returncode:
        raise OSError((result.stderr or result.stdout).strip() or "PowerShell 退出码 %d" % result.returncode)
    return result.stdout.strip()


def _runner_install(home, install):
    argv = _runner_command(home, "tick")
    if not IS_WIN:
        print("* * * * * " + " ".join(shlex.quote(arg) for arg in argv).replace("%", r"\%"))
        print("[lt] 使用 crontab 手工%s这一行。" % ("添加" if install else "删除"), file=sys.stderr)
        return
    if install:
        directory = os.path.dirname(argv[0])
        pythonw = os.path.join(directory, "pythonw.exe")
        if os.path.isfile(pythonw):
            argv[0] = pythonw
        _windows_runner_task(home, "install", cwd=home, exe=argv[0], args=subprocess.list2cmdline(argv[1:]))
    else:
        _windows_runner_task(home, "uninstall")
    print("[lt] 已%s任务 %s。" % ("登记" if install else "删除", _RUNNER_TASK_NAME))


def _runner_scheduler_status(home):
    try:
        executables = _windows_runner_task(home, "status")
    except (OSError, subprocess.TimeoutExpired) as error:
        print("[lt] 无法查询计划任务 %s 的执行程序：%s" % (_RUNNER_TASK_NAME, error), file=sys.stderr)
        return
    if executables:
        for executable in executables.splitlines():
            print("[lt] 计划任务 %s 的执行程序：%s" % (_RUNNER_TASK_NAME, executable), file=sys.stderr)
    else:
        print("[lt] 计划任务 %s 未登记执行程序。" % _RUNNER_TASK_NAME, file=sys.stderr)


def _runner_queue_status(home, config):
    for name, entry in config["templates"].items():
        if not isinstance(entry, dict) or entry.get("mode") != "queue":
            continue
        try:
            prefix, _ = _runner_template(config, name, "queue")
        except ValueError as error:
            print("[lt] queue 模板 %s：%s" % (name, error), file=sys.stderr)
            continue
        configured = prefix[0]
        exists = os.path.exists(configured)
        try:
            actual = _runner_queue_executable(home, configured, cache_result=False)
            source = "自动查找" if actual != configured else "模板"
            description = "%s（%s）" % (actual, source) if os.path.exists(actual) else "无"
        except _QueueNotStarted as error:
            description = "无（%s）" % error
        print("[lt] queue 模板 %s：%s（%s）；当前实际路径：%s" %
              (name, configured, "存在" if exists else "不存在", description), file=sys.stderr)


def cmd_runner(a):
    try:
        action = a.runner_action
        home = os.path.realpath(a.runner_home or _wake_home())
        if action == "_notify":
            _runner_notify(home, json.load(sys.stdin.buffer))
            return 0
        config = _runner_config(home)
        if action in ("add", "remove"):
            os.makedirs(home, exist_ok=True)
            path = os.path.join(home, "runner.json")
            work = os.path.realpath(a.directory)
            with _wake_lock(path):
                config = _runner_config(home)
                monitored = config["workspaces"]
                original = next((p for p in monitored if _same_wake_path(p, work)), None)
                if action == "add":
                    if not os.path.isdir(work) or _runner_inside(home, work):
                        raise ValueError("工作区必须存在且不能包含 runner 配置目录")
                    template = a.resume_cmd or config.get("default_resume_cmd", "default")
                    if a.tasks and a.deliver != "queue":
                        raise ValueError("--tasks 需要 --deliver queue")
                    _runner_template(config, template, a.deliver)
                    entry = dict(monitored.get(original, {}), template=template, deliver=a.deliver)
                    if a.tasks:
                        entry["tasks"] = True
                    else:
                        entry.pop("tasks", None)
                    if entry.get("tasks"):
                        _runner_task_options(config, entry)
                    monitored[original or work] = entry
                elif original is not None:
                    del monitored[original]
                atomic_write_json(path, config)
            print(json.dumps(config["workspaces"], ensure_ascii=False, indent=2))
        elif action == "list":
            print(json.dumps(config["workspaces"], ensure_ascii=False, indent=2))
        elif action == "status":
            path = os.path.join(home, "runner.log")
            try:
                with open(path, encoding="utf-8") as stream:
                    lines = collections.deque(stream, maxlen=1)
                print(lines[0].strip() if lines else "[lt] 暂无 tick 记录。")
            except FileNotFoundError:
                print("[lt] 暂无 tick 记录。")
            if os.path.isfile(os.path.join(home, "runner-incidents.sqlite3")):
                with contextlib.closing(_runner_incidents(home)) as db:
                    rows = db.execute("""SELECT at, kind, workspace, id, reason, receipt FROM incidents
                                         WHERE at >= ? AND kind != 'blocked' ORDER BY at DESC, rowid DESC""",
                                      (time.time() - 86400,))
                    for row in rows:
                        incident = dict(row)
                        incident["at"] = iso(dt.datetime.fromtimestamp(incident["at"]).astimezone())
                        print(json.dumps(incident, ensure_ascii=False, separators=(",", ":")))
            for active in _runner_list_active(home, config):
                print(json.dumps(active, ensure_ascii=False, separators=(",", ":")))
            if IS_WIN:
                _runner_queue_status(home, config)
                _runner_scheduler_status(home)
        elif action in ("install", "uninstall"):
            os.makedirs(home, exist_ok=True)
            _runner_install(home, action == "install")
        elif action == "tick":
            os.makedirs(home, exist_ok=True)
            return _runner_tick(home, config)
        else:
            return _runner_deliver(home, config)
        return 0
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired, argparse.ArgumentTypeError, sqlite3.Error) as error:
        print("[lt] runner：%s" % error, file=sys.stderr)
        return 2


def _load_task_module(name):
    # Isolated Python omits the script directory. Load siblings from the same installation.
    directory = os.path.dirname(os.path.realpath(__file__))
    if not sys.path or _runner_cwd_path(os.path.abspath(sys.path[0])) != _runner_cwd_path(directory):
        sys.path.insert(0, directory)
    return __import__(name)


def cmd_task(a):
    if IS_WIN:
        # Shell tools capture native process output as UTF-8, including the exact signature line.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure") and not stream.isatty():
                stream.reconfigure(encoding="utf-8")
    try:
        lt_task_records = _load_task_module("lt_task_records")
        return lt_task_records.command(a, core=sys.modules[__name__])
    except (ImportError, OSError, ValueError, argparse.ArgumentTypeError, sqlite3.Error) as error:
        print("[lt] %s" % error, file=sys.stderr)
        return 2


def build_parser():
    ap = argparse.ArgumentParser(prog="lt", description="长期任务辅助工具 v%s" % VERSION)
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="有界执行一条命令并写回执",
                       description="例：lt run --timeout 10m --name ue-probe --evidence 'shots/*.png' -- python probe.py")
    r.add_argument("--timeout", default="30m", help="总时长上限，默认 30m")
    r.add_argument("--idle-timeout", help="连续这么久没有输出就按挂起处理，例：5m")
    r.add_argument("--name", help="回执里的名字，默认取命令名")
    r.add_argument("--note", help="写进回执的备注，例如工单号和子项")
    r.add_argument("--receipts", help="回执目录，默认 ./.lt/receipts，也可用环境变量 LT_RECEIPTS")
    r.add_argument("--evidence", action="append", help="本次产出的证据文件（glob，可重复）")
    r.add_argument("--on-fail", help="失败时写进回执的下一步")
    r.add_argument("--on-ok", help="成功时写进回执的下一步")
    r.add_argument("--tail", type=int, default=40, help="回执保留日志最后几行，默认 40")
    r.add_argument("--grace", type=float, default=3.0, help="先温和结束，等几秒后强杀，默认 3")
    r.add_argument("--heartbeat", type=float, default=15.0, help="运行中每隔几秒刷新回执，默认 15")
    r.add_argument("--quiet", action="store_true", help="不回显命令输出（输出很多时省上下文），失败时打印末尾")
    r.add_argument("--keep-orphans", action="store_true", help="命令结束后保留它留下的后台子进程")
    r.add_argument("--shell", action="store_true", help="通过系统 shell 运行（需要管道、重定向时用）")
    r.add_argument("--cwd", help="工作目录")
    r.add_argument("command", nargs=argparse.REMAINDER, help="-- 之后是要运行的命令")
    r.set_defaults(func=cmd_run)

    w = sub.add_parser("watch", help="在指定时限内等待一个条件")
    w.add_argument("--max", required=True, help="最长等待时间，上限 30m")
    w.add_argument("--interval", default="5s", help="检查间隔，默认 5s，最短 1s")
    w.add_argument("--backoff", action="store_true", help="逐次将检查间隔翻倍，上限 60s")
    w.add_argument("--name", help="回执里的名字")
    w.add_argument("--note", help="写进回执的备注")
    w.add_argument("--receipts", help="回执目录，也可用环境变量 LT_RECEIPTS")
    cond = w.add_mutually_exclusive_group(required=True)
    cond.add_argument("--file", action="append", metavar="PATH", help="等文件出现")
    cond.add_argument("--changed", action="append", metavar="PATH", help="等文件修改时间或大小变化")
    cond.add_argument("--log", action="append", metavar="PATH", help="只检查新增日志，配合 --match")
    cond.add_argument("--pid", action="append", type=int, metavar="N", help="等进程退出")
    cond.add_argument("--probe", action="append", metavar="CMD", help="等 shell 探测命令返回 0")
    w.add_argument("--match", metavar="REGEX", help="匹配新增日志的正则表达式")
    w.add_argument("--probe-timeout", help="单次探测上限，默认 30s，并受剩余总时限约束")
    w.set_defaults(func=cmd_watch)

    l = sub.add_parser("last", help="查看最近的回执")
    l.add_argument("-n", type=int, default=1, help="看几条，默认 1")
    l.add_argument("--receipts", help="回执目录")
    l.add_argument("--tail", type=int, default=10, help="失败时显示日志末尾几行")
    l.add_argument("--json", action="store_true")
    l.set_defaults(func=cmd_last)

    wu = sub.add_parser("wait-until", help="登记远期唤醒，登记完成后立即退出")
    when = wu.add_mutually_exclusive_group(required=True)
    when.add_argument("--at", help="带时区的 ISO 8601 日期，例如 2026-12-03T09:00+08:00")
    when.add_argument("--in", dest="delay", help="相对时长，例如 12h")
    wu.add_argument("--task", required=True, help="工单号")
    wu.add_argument("--resume", required=True, help="唤醒后要做什么")
    wu.add_argument("--on-wake", help="唤醒时通过 lt run 执行的 shell 命令")
    wu.add_argument("--on-wake-timeout", default="10m", help="唤醒命令时限，默认 10m")
    wu.add_argument("--register", choices=("auto", "windows", "cron", "none", "runner"), default="auto")
    wu.add_argument("--id", type=_wake_id, help="指定唤醒 ID，默认自动生成")
    wu.add_argument("--from-receipt", help="创建来源回执路径，默认读取 LT_RECEIPT")
    wu.add_argument("--session", help="创建来源会话 ID，默认读取 CODEX_THREAD_ID 或 LT_SESSION")
    wu.set_defaults(func=cmd_wait_until)

    ws = sub.add_parser("wakes", help="列出唤醒状态")
    ws.add_argument("--json", action="store_true")
    ws.add_argument("--here", action="store_true", help="只列出登记目录为当前目录的唤醒")
    ws.add_argument("--prune", action="store_true", help="清理已结束或过期且所有权匹配的 Windows 计划任务")
    ws.set_defaults(func=cmd_wakes)

    runner = sub.add_parser("runner", help="维护宿主机唤醒执行器")
    runner.add_argument("--runner-home", help=argparse.SUPPRESS)
    actions = runner.add_subparsers(dest="runner_action", required=True)
    add = actions.add_parser("add", help="加入宿主机监视目录")
    add.add_argument("directory")
    add.add_argument("--resume-cmd")
    add.add_argument("--deliver", choices=("exec", "queue"), default="exec")
    add.add_argument("--tasks", action="store_true", help="启用长任务、自动追问和监工，需使用 queue 投递")
    actions.add_parser("remove", help="取消监视").add_argument("directory")
    for action in ("list", "tick", "install", "uninstall", "status", "_deliver", "_notify"):
        actions.add_parser(action)
    runner.set_defaults(func=cmd_runner)

    task = sub.add_parser("task", help="声明、结束长任务或查看进度")
    task_actions = task.add_subparsers(dest="task_action", required=True)
    for action, label in (("start", "声明长任务"), ("done", "登记完成"), ("show", "查看进度")):
        entry = task_actions.add_parser(action, help=label, allow_abbrev=False)
        entry.add_argument("--id", required=True, help="任务 ID")
        entry.set_defaults(func=cmd_task)
    task_actions.choices["start"].add_argument("--goal", required=True, help="一句话任务目标")
    task_actions.choices["done"].add_argument("--summary", required=True, help="一句话任务结果")
    task_actions.choices["show"].add_argument("--json", action="store_true", help="以 JSON 格式输出")

    supervisor = sub.add_parser("supervise", help="登记当前会话为任务监工", allow_abbrev=False)
    supervisor.add_argument("--task", required=True, help="任务 ID")
    supervisor.set_defaults(func=cmd_task)

    nudge = sub.add_parser("nudge", help="监工请求执行器代发一次追问", allow_abbrev=False)
    nudge.add_argument("--task", required=True, help="任务 ID")
    nudge.add_argument("--id", required=True, help="追问 ID")
    nudge.add_argument("--message", required=True, help="追问内容，最多 2000 字")
    nudge.set_defaults(func=cmd_task)

    wk = sub.add_parser("wake", help="触发到期的唤醒或取消登记")
    wk.add_argument("--cancel", action="store_true", help="取消唤醒并移除对应的 Windows 计划任务")
    wk.add_argument("--legacy", action="store_true", help="从当前目录的旧位置读取唤醒记录")
    wk.add_argument("--scheduled-home", help=argparse.SUPPRESS)
    wk.add_argument("--scheduled-owner", help=argparse.SUPPRESS)
    wk.add_argument("id", type=_wake_id, help="唤醒 ID")
    wk.set_defaults(func=cmd_wake)

    au = sub.add_parser("audit", help="体检会话日志中的等待、挂起与派发",
                        description="例：lt audit %%USERPROFILE%%/.codex/sessions/2026/11/28")
    au.add_argument("paths", nargs="*", help="日志文件、目录或 glob")
    au.add_argument("--format", default="auto", help="格式，默认 auto；其他选项见 --list-formats")
    au.add_argument("--list-formats", action="store_true", help="列出日志格式及其可用状态")
    au.add_argument("--sleep-max", type=float, default=300, help="单次休眠超过几秒算长休眠，默认 300")
    au.add_argument("--poll-ms", type=float, default=1000, help="wait 不超过几毫秒算短轮询，默认 1000")
    au.add_argument("--poll-count", type=int, default=10, help="短轮询达到几次才报，默认 10")
    au.add_argument("--poll-window", type=float, default=600, help="统计最密集轮询的窗口秒数，默认 600")
    au.add_argument("--call-max", type=float, default=1800, help="单次工具调用超过几秒算挂起，默认 1800")
    au.add_argument("--tz", type=parse_audit_tz, help="输出时区偏移量，例如 +08:00，默认系统本地时区")
    au.add_argument("--redact", action="store_true", help="隐去消息、任务名、模型名、文件路径和自定义工具名")
    au.add_argument("--json", action="store_true")
    au.add_argument("--strict", action="store_true", help="有发现时返回退出码 1")
    au.set_defaults(func=cmd_audit)

    ev = sub.add_parser("events", help="把会话日志转成 lt-event/1 JSONL")
    ev.add_argument("path", help="单个日志文件")
    ev.add_argument("--format", default="auto", help="格式，默认 auto；其他选项见 audit --list-formats")
    ev.add_argument("--redact", action="store_true", help="隐去消息、参数、输出、调用编号和自定义工具名")
    ev.set_defaults(func=cmd_events)
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not getattr(a, "func", None):
        ap.print_help()
        return 2
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
