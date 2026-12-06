"""Host state and delivery for runner-opted-in long tasks."""

import argparse
from collections import deque
from contextlib import closing, suppress
from dataclasses import dataclass, field
import datetime as dt
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import unicodedata
import uuid

import lt_task_records as records


_DB_NAME = "runner-tasks.sqlite3"
_OPEN_WAKE = {"pending", "queuing", "queued"}
_WORKER_KINDS = ("worker-auto", "worker-nudge")
_IN_FLIGHT = {"sending", "queued", "unknown"}
_MAX_QUEUE_ATTEMPTS = 3
_NUDGE_SUPERSEDED = "同一次停顿已有追问在送达或处理中"
_CORRECTION_KIND = "registration-correction"
_CORRECTION_COMMANDS = {"task": "task start", "supervise": "supervise"}
_CORRECTION_MESSAGE = (
    "[lt 登记未生效 %s] 你刚才那条 lt %s 命令里多了 lt 不认的语句，登记没有生效。"
    "请把 lt 命令单独再运行一次，前面最多加 $env:LT_HOME 这类赋值，不要加别的语句，参数不变。"
)
_MARKDOWN_CONTAINER = re.compile(r"^[ \t]{0,3}(?:>[ \t]?|(?:[-+*]|\d{1,9}[.)])[ \t]+)")
_MARKDOWN_FENCE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_OWNER_DECISION_LINE = re.compile(r"^(?:\*\*|__)*需要主人决定(?:\*\*|__)*\s*[：:]")
_OWNER_HELP = re.compile(r"^(?:\*\*|__)*需要主人出面(?:\*\*|__)*\s*[：:]")
_OWNER_HELP_QUESTION = re.compile(r"^(?:\*\*|__)*(?:需不|是否)需要主人出面(?:\*\*|__)*\s*[：:]")
_OWNER_HELP_NEGATIVE_REPLY = re.compile(r"^(?:否(?:[。；，,.]|$)|不需要|无需|不用)")
_OWNER_DECISION_NEGATIVE_REPLY = re.compile(r"^(?:不需要|无需|不用|没有|无|否)")
_AFFIRMATIVE_REPLY = re.compile(r"^(?:需要|是(?:[，。；,.]|$))")
_TOOL_ITEMS = {
    "CommandExecution", "McpToolCall", "DynamicToolCall", "WebSearch", "FileChange",
    "ImageGeneration", "CollabAgentToolCall",
}
_TOOL_CALLS = {"function_call", "custom_tool_call", "web_search_call", "computer_call"}
_SUMMARY_TAIL = 2 * 1024 * 1024


class _NudgeLimit(ValueError):
    """A verified supervisor nudge was rejected solely by the existing limit."""


def _core(core):
    if core is None:
        import lt
        return lt
    return core


def _database(home, readonly=False):
    path = Path(home, _DB_NAME)
    if readonly:
        db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
    else:
        db = sqlite3.connect(str(path), timeout=5)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                workspace TEXT NOT NULL, id TEXT NOT NULL, codex_home TEXT NOT NULL,
                worker TEXT NOT NULL, goal TEXT NOT NULL, started REAL NOT NULL,
                supervisor TEXT, supervised REAL, done REAL, summary TEXT,
                empty_runs INTEGER NOT NULL DEFAULT 0, snapshot TEXT, archived REAL,
                PRIMARY KEY (workspace, id)
            );
            CREATE TABLE IF NOT EXISTS task_records (
                workspace TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL,
                instance TEXT NOT NULL, task TEXT NOT NULL, sender TEXT,
                status TEXT NOT NULL, reason TEXT, observed REAL NOT NULL, mirror_instance TEXT,
                PRIMARY KEY (workspace, kind, id, instance)
            );
            CREATE TABLE IF NOT EXISTS task_deliveries (
                delivery_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, task TEXT NOT NULL,
                kind TEXT NOT NULL, event_key TEXT NOT NULL, recipient TEXT NOT NULL,
                message TEXT NOT NULL, claimed REAL NOT NULL, status TEXT NOT NULL,
                turn_id TEXT, message_item TEXT, ended REAL, receipt TEXT NOT NULL, final_reply TEXT,
                UNIQUE (workspace, task, kind, event_key),
                UNIQUE (workspace, recipient, message_item)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS supervisor_nudge_id
                ON task_deliveries(event_key) WHERE kind = 'worker-nudge';
            CREATE INDEX IF NOT EXISTS registration_correction_limit
                ON task_deliveries(recipient, claimed) WHERE kind = 'registration-correction';
        """)
        with db:
            # The runner lock serializes these additive migrations with other ticks.
            if "archived" not in {column[1] for column in db.execute("PRAGMA table_info(tasks)")}:
                db.execute("ALTER TABLE tasks ADD COLUMN archived REAL")
            delivery_columns = {column[1] for column in db.execute("PRAGMA table_info(task_deliveries)")}
            for name, definition in (("final_reply", "TEXT"), ("queue_attempts", "INTEGER NOT NULL DEFAULT 1"),
                                     ("attempted_at", "REAL"), ("launch_error", "TEXT"), ("codex_home", "TEXT")):
                if name not in delivery_columns:
                    db.execute("ALTER TABLE task_deliveries ADD COLUMN %s %s" % (name, definition))
            db.execute("""CREATE INDEX IF NOT EXISTS active_tasks
                ON tasks(workspace, codex_home, id) WHERE archived IS NULL""")
    db.row_factory = sqlite3.Row
    return db


def _prose_lines(text):
    fence = None
    indented_code = False
    after_blank = True
    for line in (text or "").splitlines():
        content = line
        marker = _MARKDOWN_CONTAINER.match(content)
        while marker:
            content = content[marker.end():]
            marker = _MARKDOWN_CONTAINER.match(content)
        indented = content.startswith(("    ", "\t"))
        if fence is None and indented and (after_blank or indented_code):
            indented_code = True
            continue
        content = content.strip()
        indented_code = indented_code and not content
        after_blank = not content
        marker = _MARKDOWN_FENCE.match(content)
        if fence is not None:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            continue
        yield line.strip(), content


def _is_negative_reply(answer, *, decision=False):
    if not decision:
        return _OWNER_HELP_NEGATIVE_REPLY.match(answer) is not None
    match = _OWNER_DECISION_NEGATIVE_REPLY.match(answer)
    if not match:
        return False
    # Closing Markdown emphasis can appear between the answer and its punctuation.
    suffix = answer[match.end():].lstrip("*_")
    return not suffix or unicodedata.category(suffix[0]).startswith("P")


def _decision_line(text):
    for line, content in _prose_lines(text):
        heading = _OWNER_DECISION_LINE.match(content)
        if heading and not _is_negative_reply(content[heading.end():].lstrip(" \t*_"), decision=True):
            return line[:400]
    return None


def _owner_help_line(text):
    for line, content in _prose_lines(text):
        heading = _OWNER_HELP.match(content)
        question = _OWNER_HELP_QUESTION.match(content)
        if heading or question:
            answer = content[(heading or question).end():].lstrip(" \t*_")
            if (heading and not _is_negative_reply(answer)) or (question and _AFFIRMATIVE_REPLY.match(answer)):
                return line[:400]
    return None


def _text(item):
    content = item.get("content")
    if isinstance(content, list):
        return "".join(part["text"] for part in content
                       if isinstance(part, dict) and isinstance(part.get("text"), str))
    if isinstance(item.get("text"), str):
        return item["text"]
    return ""


@dataclass
class _Turn:
    id: str
    trigger: str
    ended: float = None
    reply: str = ""
    messages: list = field(default_factory=list)
    tool_calls: bool = False


@dataclass
class _Activity:
    latest: _Turn = None
    last_end: float = None
    owner_at: float = None
    owner_request: tuple = None
    replies: list = field(default_factory=list)
    queue_turns: list = field(default_factory=list)
    tool_times: list = field(default_factory=list)
    partial: bool = False


def _activity(core, codex_home, workspace, session, since, tail_bytes=None):
    result = _Activity()
    replies = deque(maxlen=5)
    with core._runner_open_rollout(codex_home, workspace, session, tail_bytes=tail_bytes) as stream:
        for raw in stream:
            # A partial append is not yet a complete event.
            if not raw.endswith(b"\n"):
                result.partial = True
                break
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            payload = row.get("payload") if isinstance(row, dict) else None
            if not isinstance(payload, dict):
                continue
            timestamp = core.parse_ts(row.get("timestamp"))
            if timestamp is None:
                continue
            at = timestamp.timestamp()
            kind = payload.get("type")
            turn = result.latest
            if row.get("type") == "response_item":
                if kind in _TOOL_CALLS and at >= since and turn and turn.ended is None:
                    result.tool_times.append(at)
                    turn.tool_calls = True
                continue
            if row.get("type") != "event_msg" or payload.get("thread_id", session) != session:
                continue
            turn_id = payload.get("turn_id")
            if not isinstance(turn_id, str) or not turn_id:
                continue
            if kind == "task_started":
                attribution = payload.get("turn_attribution")
                trigger = attribution.get("turn_trigger") if isinstance(attribution, dict) else None
                result.latest = _Turn(turn_id, trigger)
                if trigger == "queue" and at >= since:
                    result.queue_turns.append(result.latest)
                continue
            if kind == "task_complete":
                if turn and turn.id == turn_id:
                    turn.ended = at
                    if isinstance(payload.get("last_agent_message"), str):
                        turn.reply = payload["last_agent_message"]
                    reply = turn.reply
                elif tail_bytes is not None and isinstance(payload.get("last_agent_message"), str):
                    reply = payload["last_agent_message"]
                else:
                    continue
                result.last_end = at
                if reply.strip():
                    replies.append((turn_id, reply[:300]))
                decision = _decision_line(reply)
                if decision:
                    result.owner_request = (at, turn_id, decision)
                continue
            if turn is None or turn.id != turn_id:
                continue
            item = payload.get("item")
            if kind not in ("item_started", "item_completed") or not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if at >= since and item_type in _TOOL_ITEMS:
                result.tool_times.append(at)
                turn.tool_calls = True
            if kind != "item_completed":
                continue
            if item_type == "UserMessage":
                if turn.trigger == "queue":
                    if at >= since:
                        item_id = item.get("id") or "%s/%d" % (turn.id, len(turn.messages))
                        if isinstance(item_id, str):
                            turn.messages.append((at, item_id, _text(item)))
                else:
                    result.owner_at = at
            elif item_type == "AgentMessage" and item.get("phase") in ("final_answer", None):
                turn.reply = _text(item)
    result.replies = list(replies)
    result.tool_times.sort()
    return result


def _workspace_json(core, workspace, leaf):
    try:
        directory = core._runner_directory(workspace, leaf)
        with core._runner_stable_dirs(workspace, leaf):
            for candidate in sorted(glob.glob(os.path.join(directory, "*.json"))):
                with suppress(OSError, ValueError, RecursionError):
                    with core._runner_open_regular(candidate) as stream:
                        raw = stream.read(1024 * 1024 + 1)
                    if len(raw) <= 1024 * 1024:
                        value = json.loads(raw)
                        if isinstance(value, dict):
                            yield candidate, value
    except FileNotFoundError:
        return


def _worker_wakes(core, workspace, codex_home, worker, wake_records, verify_open=True):
    wakes = []
    for path, record in wake_records:
        with suppress(OSError, ValueError, KeyError, argparse.ArgumentTypeError):
            core._wake_id(Path(path).stem)
            core._validate_wake(record, path)
            if record["registration"] != "runner":
                continue
            session, _ = core._runner_validate_record(record, workspace)
            if session != worker:
                continue
            if verify_open and record["status"] in _OPEN_WAKE:
                core._runner_verify_origin(codex_home, workspace, worker, record)
            wakes.append({"id": record["id"], "status": record["status"],
                          "scheduled_at": record["scheduled_at"]})
    return wakes


def _pending_decision(task, activity):
    if activity and activity.owner_request:
        at, turn_id, line = activity.owner_request
        if at >= task["started"] and (activity.owner_at is None or activity.owner_at <= at):
            return turn_id, line
    return None


def _delivery_pending(delivery):
    return (delivery["status"] in _IN_FLIGHT
            or delivery["status"] == "delivered" and delivery["ended"] is None)


def _receipt_rows(core, workspace):
    result = []
    for path, receipt in _workspace_json(core, workspace, "receipts"):
        at = core.parse_ts(receipt.get("ended_at") or receipt.get("started_at") or receipt.get("at"))
        status = receipt.get("status")
        cwd = receipt.get("cwd")
        if (receipt.get("schema") == core.RECEIPT_SCHEMA and isinstance(status, str)
                and (cwd is None or isinstance(cwd, str)
                     and core._runner_cwd_path(cwd) == core._runner_cwd_path(workspace))):
            result.append((at.timestamp() if at else 0, {
                "id": Path(path).stem, "status": status, "exit_code": receipt.get("exit_code"),
            }, True))
        elif Path(path).name.startswith("queue-") and "exit_code" in receipt:
            code = receipt["exit_code"]
            if code is not None and type(code) is not int:
                continue
            task_queue = receipt.get("schema") == "lt-task-queue/1"
            if not task_queue or status not in ("queued", "failed", "unknown"):
                status = "queued" if code == 0 else "failed"
            with suppress(OSError):
                result.append((at.timestamp() if at else os.lstat(path).st_mtime, {
                    "id": Path(path).stem, "status": status, "exit_code": code,
                }, not task_queue))
    return sorted(result, key=lambda row: (row[0], row[1]["id"]), reverse=True)


def _instance(path, raw, error=None):
    try:
        st = os.lstat(path)
        stamp = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = ()
    digest = hashlib.sha256(repr(stamp).encode("ascii"))
    digest.update(raw if raw is not None else str(error).encode("utf-8", errors="replace"))
    return digest.hexdigest()


def _retry_scope(record, codex_key):
    fields = (codex_key, record["thread_id"], record["goal"])
    return hashlib.sha256(json.dumps(fields, ensure_ascii=True).encode("ascii")).hexdigest()


def registration_retry(home, workspace, codex_home, record, core):
    """Find the prior signature that may be retried with these exact task parameters."""
    if not Path(home, _DB_NAME).is_file():
        return None
    workspace_key = core._runner_cwd_path(workspace)
    codex_key = core._runner_cwd_path(os.path.realpath(codex_home))
    with closing(_database(home, readonly=True)) as db:
        row = db.execute("""SELECT substr(event_key, 6, 64) FROM task_deliveries
            WHERE workspace=? AND task=? AND kind='registration-correction' AND recipient=?
              AND event_key GLOB ? AND NOT EXISTS (SELECT 1 FROM tasks WHERE workspace=? AND id=?)
            ORDER BY claimed DESC, rowid DESC LIMIT 1""",
            (workspace_key, record["id"], record["thread_id"], "task:*:" + _retry_scope(record, codex_key),
             workspace_key, record["id"])).fetchone()
    if row and row[0] != record["signature"] and re.fullmatch(r"[0-9a-f]{64}", row[0]):
        return row[0]
    return None


class _WorkspaceTick:
    def __init__(self, core, db, home, workspace, prefix, codex_home, options, current, log):
        self.core = core
        self.db = db
        self.home = home
        self.workspace = workspace
        self.prefix = prefix
        self.codex_home = codex_home
        self.options = options
        self.current = current
        self.at = current.timestamp()
        self.log = log
        self.key = core._runner_cwd_path(workspace)
        self.codex_key = core._runner_cwd_path(os.path.realpath(codex_home))
        self.activities = {}
        self.claimed_nudge_tasks = set()

    def notify(self, kind, task, key, reason):
        self.core._runner_incident(
            self.home, kind, {"workspace": self.workspace, "id": task}, reason,
            os.path.join(self.home, _DB_NAME),
            dedup=json.dumps([self.key, "task", task, kind, key], ensure_ascii=True),
        )

    def get_task(self, task_id):
        return self.db.execute("SELECT * FROM tasks WHERE workspace=? AND id=?",
                               (self.key, task_id)).fetchone()

    def activity(self, session):
        if session not in self.activities:
            try:
                since = self.db.execute("""SELECT MIN(started) FROM tasks
                    WHERE workspace=? AND codex_home=? AND archived IS NULL
                        AND (worker=? OR supervisor=?)""",
                    (self.key, self.codex_key, session, session)).fetchone()[0]
                self.activities[session] = _activity(self.core, self.codex_home, self.workspace,
                                                      session, since if since is not None else self.at)
            except (OSError, ValueError) as error:
                self.activities[session] = None
                self.log["errors"].append({"workspace": self.workspace, "thread_id": session, "error": str(error)})
        return self.activities[session]

    def handle_records(self, *kinds):
        inputs = [
            (kind, *row) for kind in kinds
            for row in records.read_records(self.workspace, kind, core=self.core)
        ]
        # created_at is signed and verified within the command's observed execution window.
        def created_at(candidate):
            record = candidate[3]
            at = self.core.parse_ts(record.get("created_at")) if record else None
            return at.timestamp() if at else 0

        for kind, record_id, path, record, error, raw in sorted(inputs, key=created_at):
            instance = _instance(path, raw, error)
            if self.db.execute("""SELECT 1 FROM task_records
                WHERE workspace=? AND kind=? AND id=? AND (instance=? OR mirror_instance=?)""",
                (self.key, kind, record_id, instance, instance)).fetchone():
                continue
            task_id = record_id
            sender = None
            dispatch = None
            try:
                if error:
                    raise ValueError(str(error))
                sender = record["thread_id"]
                task_id = record_id if kind == "task" else record["task"]
                task = self.get_task(task_id)
                if task is not None and task["archived"] is not None:
                    raise ValueError("任务已归档")
                retry = records.retry_signature(path) if kind == "task" else None
                if retry and not self.valid_retry(record, retry):
                    raise ValueError("没有核验到对应会话和参数的任务登记重试")
                origin = records.verify_origin(self.codex_home, self.workspace, kind, record, core=self.core)
                issued = origin["started_at"].timestamp()
                completed = origin["completed_at"].timestamp()
                with self.db:
                    dispatch, superseded_reason = self.apply_record(kind, task_id, record_id, sender, record,
                                                                    issued, completed)
                    status = "superseded" if superseded_reason else "accepted"
                    self.db.execute("INSERT INTO task_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                                    (self.key, kind, record_id, instance, task_id, sender,
                                     status, superseded_reason, self.at))
            except (OSError, ValueError, KeyError, argparse.ArgumentTypeError) as error:
                if isinstance(error, records.OriginPending):
                    continue
                # Only typed, validated identifiers are stored as SQLite values or shown in notifications.
                if not isinstance(task_id, str):
                    task_id = record_id
                if not isinstance(sender, str):
                    sender = None
                correctable = isinstance(error, records.OriginCommandStyle)
                if correctable:
                    blocker = self.registration_blocker(kind, task, sender, error.started_at.timestamp())
                    if blocker:
                        error = ValueError(blocker)
                        correctable = False
                reason = str(error)[:500]
                with self.db:
                    self.db.execute("INSERT INTO task_records VALUES (?, ?, ?, ?, ?, ?, 'rejected', ?, ?, NULL)",
                                    (self.key, kind, record_id, instance, task_id, sender, reason, self.at))
                    if correctable:
                        dispatch = self.claim_correction(kind, task_id, record)
                mirror = records.mark_rejected(self.workspace, kind, record_id, raw, reason, core=self.core,
                                               path=path)
                if mirror is not None:
                    with self.db:
                        self.db.execute("""UPDATE task_records SET mirror_instance=?
                            WHERE workspace=? AND kind=? AND id=? AND instance=?""",
                            (_instance(path, mirror), self.key, kind, record_id, instance))
                self.log["rejected"].append({"workspace": self.workspace, "kind": kind, "id": record_id,
                                             "task": task_id, "status": "rejected", "reason": reason})
                if isinstance(error, _NudgeLimit):
                    self.notify_limit(task, self.activity(task["worker"]))
                else:
                    self.notify("rejected", record_id, instance, reason)
                if dispatch:
                    self.send(dispatch)
                continue
            if superseded_reason:
                self.log["superseded"].append({"workspace": self.workspace, "kind": kind, "id": record_id,
                                               "task": task_id, "status": status, "reason": superseded_reason})
                continue
            self.log["registered"].append({"workspace": self.workspace, "kind": kind, "id": record_id,
                                           "task": task_id, "thread_id": sender})
            if dispatch:
                # A failed queue call still used this scan's attempt for the task.
                self.claimed_nudge_tasks.add(task_id)
                self.send(dispatch)

    def valid_retry(self, record, prior):
        if prior == record["signature"]:
            return False
        event_key = "task:%s:%s" % (prior, _retry_scope(record, self.codex_key))
        return self.db.execute("""SELECT 1 FROM task_deliveries
            WHERE workspace=? AND task=? AND kind='registration-correction' AND recipient=? AND event_key=?""",
            (self.key, record["id"], record["thread_id"], event_key)).fetchone() is not None

    def claim_correction(self, kind, task_id, record):
        sender = record["thread_id"]
        count = self.db.execute("""SELECT COUNT(*) FROM task_deliveries
            WHERE kind='registration-correction' AND recipient=? AND claimed>?""",
            (sender, self.at - 86400)).fetchone()[0]
        if count >= 3:
            return None
        suffix = ":" + _retry_scope(record, self.codex_key) if kind == "task" else ""
        key = kind + ":" + record["signature"] + suffix
        message = _CORRECTION_MESSAGE % (task_id, _CORRECTION_COMMANDS[kind])
        return self.claim({"id": task_id}, _CORRECTION_KIND, key, sender, message)

    def registration_blocker(self, kind, task, sender, issued):
        if kind == "task":
            if task:
                return "这个任务 ID 已在宿主登记"
            return None
        if not task or task["codex_home"] != self.codex_key or issued < task["started"]:
            return "没有在本工作区核验到对应任务"
        if task["done"] is not None:
            return "任务已完成"
        if kind == "supervise" and (sender == task["worker"] or task["supervisor"]):
            return "这个任务只能登记一个独立的监工会话"
        return None

    def apply_record(self, kind, task_id, record_id, sender, record, issued, completed):
        task = self.get_task(task_id)
        blocker = self.registration_blocker(kind, task, sender, issued)
        if blocker:
            raise ValueError(blocker)
        if kind == "task":
            self.db.execute("""INSERT INTO tasks (workspace, id, codex_home, worker, goal, started)
                VALUES (?, ?, ?, ?, ?, ?)""", (self.key, task_id, self.codex_key, sender, record["goal"], issued))
            return None, None
        if kind == "done":
            if sender != task["worker"]:
                raise ValueError("只有已登记的干活会话可以结束任务")
            self.db.execute("UPDATE tasks SET done=?, summary=? WHERE workspace=? AND id=?",
                            (completed, record["summary"], self.key, task_id))
        elif kind == "supervise":
            self.db.execute("UPDATE tasks SET supervisor=?, supervised=? WHERE workspace=? AND id=?",
                            (sender, completed, self.key, task_id))
        elif kind == "nudge":
            if sender != task["supervisor"] or issued < task["supervised"]:
                raise ValueError("这个会话不是为任务核验登记的监工")
            if self.db.execute("SELECT 1 FROM task_deliveries WHERE kind='worker-nudge' AND event_key=?",
                               (record_id,)).fetchone():
                raise ValueError("这条追问 ID 已经排过")
            if self.db.execute("""SELECT 1 FROM task_records
                WHERE workspace=? AND kind='nudge' AND id=? AND task=? AND status='superseded'""",
                (self.key, record_id, task_id)).fetchone():
                return None, _NUDGE_SUPERSEDED
            pending = task_id in self.claimed_nudge_tasks or any(
                _delivery_pending(delivery) for delivery in self.deliveries(task)
                if delivery["kind"] in _WORKER_KINDS)
            if not pending and self.at_limit(task):
                raise _NudgeLimit("任务追问已到上限")
            worker = self.activity(task["worker"])
            if worker is None or worker.partial:
                raise ValueError("无法读取干活会话，不生成追问")
            if _pending_decision(task, worker):
                raise ValueError("干活的会话需要主人决定")
            if pending:
                return None, _NUDGE_SUPERSEDED
            dispatch = self.claim(task, "worker-nudge", record_id, task["worker"],
                                  "[监工追问 %s] %s" % (task_id, record["message"]))
            return dispatch, None
        return None, None

    def deliveries(self, task):
        return self.db.execute("""SELECT * FROM task_deliveries
            WHERE workspace=? AND task=? AND kind<>? ORDER BY claimed, rowid""",
            (self.key, task["id"], _CORRECTION_KIND)).fetchall()

    def count(self, task):
        return self.db.execute("""SELECT COUNT(*) FROM task_deliveries WHERE workspace=? AND task=?
            AND kind IN ('worker-auto', 'worker-nudge')""", (self.key, task["id"])).fetchone()[0]

    def at_limit(self, task):
        return self.count(task) >= self.options["nudge_max"] or task["empty_runs"] >= 2

    def notify_limit(self, task, worker):
        stopped = worker.latest.reply.strip()[:300] if worker and worker.latest else ""
        self.notify("task_nudge_limit", task["id"], "limit",
                    "任务 %s 追问已到上限。目标：%s。停在：%s" %
                    (task["id"], task["goal"], stopped or "暂无代理回复"))

    def claim(self, task, kind, key, recipient, message):
        delivery_id = uuid.uuid4().hex
        receipt = os.path.join(self.workspace, ".lt", "receipts", "queue-task-%s.json" % delivery_id)
        inserted = self.db.execute("""INSERT OR IGNORE INTO task_deliveries
            (delivery_id, workspace, task, kind, event_key, recipient, message, claimed, attempted_at,
             status, receipt, codex_home)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'sending', ?, ?)""",
            (delivery_id, self.key, task["id"], kind, key, recipient, message, self.at, self.at,
             receipt, self.codex_key)).rowcount
        if inserted:
            return delivery_id
        return None

    def send(self, delivery_id):
        dispatch = self.db.execute("SELECT * FROM task_deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
        attempts = dispatch["queue_attempts"]
        exit_code = None
        status = "unknown"
        error = None
        launch_error = None
        receipt = {
            "schema": "lt-task-queue/1", "at": self.core.iso(self.current), "argv": None,
            "kind": dispatch["kind"], "id": dispatch["task"], "verified_origin": True,
            "configured_path": self.prefix[0], "actual_path": None, "attempt": attempts, "exit_code": None,
        }
        try:
            self.core._runner_directory(self.workspace, "receipts", create=True)
            with self.core._runner_stable_dirs(self.workspace, "receipts"):
                flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if self.core.IS_WIN else {}
                try:
                    executable = self.core._runner_queue_executable(self.home, self.prefix[0])
                    argv = [executable, *self.prefix[1:], "--thread", dispatch["recipient"],
                            "--message=" + dispatch["message"]]
                    receipt.update(actual_path=executable, argv=argv)
                    result = self.core._runner_task_queue_process(
                        argv, cwd=self.workspace, env=dict(os.environ, CODEX_HOME=self.codex_home),
                        shell=False, capture_output=True, timeout=10, **flags)
                    exit_code = result.returncode
                    status = "queued" if exit_code == 0 else "failed"
                    receipt.update(exit_code=exit_code, stdout=self.core._decode(result.stdout),
                                   stderr=self.core._decode(result.stderr))
                except self.core._QueueNotStarted as exc:
                    launch_error = str(exc)
                    error = "未启动：" + launch_error
                    status = "failed"
                except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    error = str(exc)
                receipt["status"] = status
                if error:
                    receipt["error"] = error
                self.core.atomic_write_json(dispatch["receipt"], receipt)
        except (OSError, ValueError) as exc:
            error = error or str(exc)
        # Only a confirmed pre-launch failure makes the committed claim retryable.
        with self.db:
            self.db.execute("UPDATE task_deliveries SET status=?, launch_error=? WHERE delivery_id=?",
                            (status, launch_error, delivery_id))
        self.log["queued"].append({"workspace": self.workspace, "task": dispatch["task"],
                                    "thread_id": dispatch["recipient"], "kind": dispatch["kind"],
                                    "status": status, "receipt": dispatch["receipt"],
                                    "exit_code": exit_code, "attempt": attempts,
                                    "configured_path": receipt["configured_path"], "actual_path": receipt["actual_path"],
                                    "error": error})
        if launch_error is not None:
            if attempts >= _MAX_QUEUE_ATTEMPTS:
                self.notify("task_queue_failed", dispatch["task"], delivery_id,
                            "lt 连续 3 次没能启动 codex：%s。请确认 Codex 桌面版已安装，或运行 lt runner status 查看"
                            % launch_error)
        elif status != "queued" or error:
            self.notify("task_queue_failed", dispatch["task"], delivery_id,
                        error or "queue 退出码 %d" % exit_code)

    def retry_failed(self, retries, wake_records):
        for dispatch in retries:
            task = self.get_task(dispatch["task"])
            kind = dispatch["kind"]
            if kind == _CORRECTION_KIND:
                if task and (dispatch["event_key"].startswith("task:") or task["supervisor"] or task["done"] is not None):
                    continue
            else:
                if not task or task["archived"] is not None or (task["done"] is not None and kind != "monitor-done"):
                    continue
                if kind in _WORKER_KINDS or kind == "monitor-stall":
                    worker = self.activity(task["worker"])
                    if worker is None or worker.partial or _pending_decision(task, worker):
                        continue
                    if task["id"] in self.claimed_nudge_tasks or any(
                            _delivery_pending(row) and row["kind"] in _WORKER_KINDS for row in self.deliveries(task)):
                        continue
                    if kind != "worker-nudge":
                        active_kind = "monitor-stall" if task["supervisor"] else "worker-auto"
                        wakes = _worker_wakes(self.core, self.workspace, self.codex_home, task["worker"], wake_records)
                        turn = self.stall_turn(task, worker, wakes)
                        if kind != active_kind or turn is None or turn.id != dispatch["event_key"]:
                            continue
            delivery_id = dispatch["delivery_id"]
            with self.db:
                claimed = self.db.execute("""UPDATE task_deliveries SET status='sending', launch_error=NULL,
                    queue_attempts=queue_attempts+1, attempted_at=? WHERE delivery_id=? AND status='failed'
                    AND launch_error IS NOT NULL AND queue_attempts<?""",
                    (self.at, delivery_id, _MAX_QUEUE_ATTEMPTS)).rowcount
            if claimed:
                if kind == "worker-nudge":
                    self.claimed_nudge_tasks.add(task["id"])
                self.send(delivery_id)

    def queue_once(self, task, kind, key, recipient, message):
        with self.db:
            dispatch = self.claim(task, kind, key, recipient, message)
        if dispatch:
            self.send(dispatch)

    def reconcile(self, task):
        deliveries = self.deliveries(task)
        previous_end = max((row["ended"] for row in deliveries
                            if row["kind"] in _WORKER_KINDS and row["ended"] is not None), default=None)
        for dispatch in deliveries:
            final = dispatch["kind"] == "monitor-done"
            if (dispatch["launch_error"] is not None
                    or dispatch["ended"] is not None and (not final or dispatch["final_reply"] is not None)):
                continue
            activity = self.activity(dispatch["recipient"])
            if activity is None:
                continue
            consumed = self.find_queued_item(dispatch, activity)
            if consumed is None:
                if dispatch["status"] == "sending":
                    with self.db:
                        self.db.execute("UPDATE task_deliveries SET status='unknown' WHERE delivery_id=?",
                                        (dispatch["delivery_id"],))
                    self.notify("task_queue_failed", task["id"], dispatch["delivery_id"],
                                "上次 tick 在排队确认前中断，排队结果未知")
                continue
            turn, item_id = consumed
            if dispatch["ended"] is not None and turn.ended != dispatch["ended"]:
                continue
            with self.db:
                self.db.execute("""UPDATE task_deliveries
                    SET status='delivered', turn_id=?, message_item=?, ended=?, final_reply=?
                    WHERE delivery_id=?""",
                    (turn.id, item_id, turn.ended, turn.reply if final and turn.ended is not None else None,
                     dispatch["delivery_id"]))
                if (turn.ended is not None and dispatch["kind"] in _WORKER_KINDS
                        and (previous_end is None or turn.ended > previous_end)):
                    independent_progress = previous_end is not None and any(
                        previous_end < at <= turn.ended for at in activity.tool_times)
                    self.db.execute("""UPDATE tasks SET empty_runs=CASE WHEN ? THEN 0
                        WHEN ? THEN 1 ELSE empty_runs + 1 END WHERE workspace=? AND id=? AND empty_runs<2""",
                        (turn.tool_calls, independent_progress, self.key, task["id"]))
                    previous_end = turn.ended
            if (turn.ended is not None and dispatch["ended"] is None
                    and dispatch["kind"] not in _WORKER_KINDS):
                self.monitor_reply(task, turn)
        # Independent work between nudges breaks the run of no-progress responses.
        activity = self.activity(task["worker"])
        if activity and previous_end is not None and activity.tool_times and activity.tool_times[-1] > previous_end:
            with self.db:
                self.db.execute("UPDATE tasks SET empty_runs=0 WHERE workspace=? AND id=? AND empty_runs<2",
                                (self.key, task["id"]))

    def find_queued_item(self, dispatch, activity):
        attempted = dispatch["attempted_at"] if dispatch["attempted_at"] is not None else dispatch["claimed"]
        for turn in activity.queue_turns:
            if dispatch["turn_id"] is not None and turn.id != dispatch["turn_id"]:
                continue
            for at, item_id, text in turn.messages:
                if at < attempted or text != dispatch["message"]:
                    continue
                if dispatch["turn_id"] is not None and item_id == dispatch["message_item"]:
                    return turn, item_id
                if dispatch["turn_id"] is not None:
                    continue
                used = self.db.execute("""SELECT 1 FROM task_deliveries
                    WHERE workspace=? AND recipient=? AND message_item=?""",
                    (self.key, dispatch["recipient"], item_id)).fetchone()
                if not used:
                    return turn, item_id
        return None

    def monitor_reply(self, task, turn):
        line = _owner_help_line(turn.reply)
        if line:
            self.notify("task_monitor_owner", task["id"], turn.id, line)

    def stall_turn(self, task, worker, wakes):
        if worker is None or worker.partial or worker.latest is None or worker.latest.ended is None:
            return None
        turn = worker.latest
        if turn.ended < task["started"]:
            return None
        if (self.at - turn.ended < self.options["stall_after"]
                or any(wake["status"] in _OPEN_WAKE for wake in wakes)
                or worker.owner_at is not None and self.at - worker.owner_at < self.options["owner_quiet"]):
            return None
        return turn

    def worker_stall(self, task, worker, wakes):
        decision = _pending_decision(task, worker)
        if decision:
            turn_id, line = decision
            self.notify("task_owner_decision", task["id"], turn_id, line)
            return
        turn = self.stall_turn(task, worker, wakes)
        if turn is None:
            return
        deliveries = self.deliveries(task)
        worker_deliveries = [d for d in deliveries if d["kind"] in _WORKER_KINDS]
        if any(_delivery_pending(d) for d in worker_deliveries):
            return
        kind = "monitor-stall" if task["supervisor"] else "worker-auto"
        if any(d["kind"] == kind and d["event_key"] == turn.id for d in deliveries):
            return
        if self.at_limit(task):
            if all(d["claimed"] <= turn.ended for d in worker_deliveries):
                self.notify_limit(task, worker)
            return
        task_id = task["id"]
        if task["supervisor"]:
            message = ("[监工事件 %s] 干活的会话停下了。运行 lt task show --id %s 看进度，"
                       "确认无需主人决定时，用 lt nudge 写一句具体的追问。") % (task_id, task_id)
            self.queue_once(task, kind, turn.id, task["supervisor"], message)
        else:
            message = ('[自动追问 %s] 上一轮结束时没有登记唤醒，也没有写完成。按 AGENTS.md 规则继续：'
                       '能做的直接做；要等外部的事就登记唤醒；真需要主人决定，就写"需要主人决定：<问题>"'
                       '再结束本轮。全部做完就运行 lt task done。') % task_id
            self.queue_once(task, kind, turn.id, task["worker"], message)

    def monitor_events(self, task, receipts):
        task_id, supervisor = task["id"], task["supervisor"]
        if not supervisor:
            return
        for at, receipt, event in receipts:
            if event and task["started"] <= at <= self.at and receipt["status"] in ("failed", "timeout", "idle_timeout"):
                status = receipt["status"]
                message = ("[监工事件 %s] lt 回执出现 %s。运行 lt task show --id %s，"
                           "检查失败情况并汇报。") % (task_id, status, task_id)
                self.queue_once(task, "monitor-receipt", receipt["id"], supervisor, message)
        latest = {d["kind"]: d for d in self.deliveries(task) if d["kind"] in ("monitor-report", "monitor-stall")}
        report = latest.get("monitor-report")
        if report and report["status"] in _IN_FLIGHT:
            if self.at - report["claimed"] >= 900:
                self.notify("task_monitor_stalled", task_id, report["delivery_id"], "监工检查排队后 15 分钟仍未执行")
            return
        stall = latest.get("monitor-stall")
        if stall and _delivery_pending(stall):
            return
        baseline = max((d["claimed"] for d in latest.values()), default=task["supervised"])
        if self.at - baseline >= self.options["report_every"]:
            message = ("[监工检查 %s] 运行 lt task show --id %s，用四行汇报：做到哪了；有没有卡住、"
                       "卡在哪；预计还要多久；需不需要主人出面。干活的会话停下了而且不需要主人决定，"
                       "就用 lt nudge 追问一句具体的话。汇报完结束本轮。") % (task_id, task_id)
            self.queue_once(task, "monitor-report", str(baseline), supervisor, message)

    def finish_task(self, task, worker, wakes, receipts):
        task_id, supervisor = task["id"], task["supervisor"]
        final = None
        if supervisor:
            final = self.db.execute("""SELECT * FROM task_deliveries
                WHERE workspace=? AND task=? AND kind='monitor-done' AND event_key='done'""",
                (self.key, task_id)).fetchone()
            if final is None:
                message = ("[监工事件 %s] 任务 done。运行 lt task show --id %s，用四行做最终汇报："
                           "做到哪了、有没有卡住、还需多久、需不需要主人出面。然后结束本轮。") % (task_id, task_id)
                self.queue_once(task, "monitor-done", "done", supervisor, message)
                return
            if final["status"] != "delivered" or final["ended"] is None or not (final["final_reply"] or "").strip():
                return
        self.notify("task_done", task_id, "done", "任务完成：%s" % task["summary"])
        self.save_summary(task, worker, wakes, receipts, archived=self.at, final=final)

    def save_summary(self, task, worker, wakes, receipts, archived=None, final=None):
        last_end = worker.last_end if worker else None
        replies = worker.replies if worker else []
        summary = {
            "id": task["id"], "status": "done" if task["done"] is not None else "active",
            "goal": task["goal"], "started_at": self.format_time(task["started"]),
            "worker_session": task["worker"], "supervisor_session": task["supervisor"],
            "summary": task["summary"], "recent_replies": [reply for _, reply in replies],
            "reply_ids": [turn_id for turn_id, _ in replies],
            "receipts": [data for _, data, _ in receipts[:10]], "wakes": wakes,
            "nudge_count": self.count(task), "nudge_max": self.options["nudge_max"],
            "at_limit": self.at_limit(task), "last_turn_end": self.format_time(last_end),
            "seconds_since_last_turn_end": max(0, self.at - last_end) if last_end is not None else None,
            "observed_at": self.core.iso(self.current),
        }
        if archived is not None:
            summary.update(status="archived", archived_at=self.format_time(archived))
        if final is not None:
            summary.update(final_report=final["final_reply"], final_report_ended_at=self.format_time(final["ended"]))
        with self.db:
            self.db.execute("UPDATE tasks SET snapshot=?, archived=? WHERE workspace=? AND id=? AND archived IS NULL",
                            (json.dumps(summary, ensure_ascii=False), archived, self.key, task["id"]))

    def format_time(self, value):
        return (self.core.iso(dt.datetime.fromtimestamp(value, tz=self.current.tzinfo))
                if value is not None else None)

    def run(self):
        retries = self.db.execute("""SELECT * FROM task_deliveries WHERE workspace=? AND codex_home=?
            AND status='failed' AND launch_error IS NOT NULL AND queue_attempts<? ORDER BY claimed, rowid""",
            (self.key, self.codex_key, _MAX_QUEUE_ATTEMPTS)).fetchall()
        self.handle_records("task")
        self.handle_records("supervise", "done")
        tasks = self.db.execute("""SELECT * FROM tasks
            WHERE workspace=? AND codex_home=? AND archived IS NULL ORDER BY id""",
            (self.key, self.codex_key)).fetchall()
        for task in tasks:
            self.reconcile(task)
        wake_records = list(_workspace_json(self.core, self.workspace, "wakes")) if tasks else []
        self.retry_failed(retries, wake_records)
        self.handle_records("nudge")
        receipts = _receipt_rows(self.core, self.workspace) if tasks else []
        for saved in tasks:
            task = self.get_task(saved["id"])
            worker = self.activity(task["worker"])
            wakes = _worker_wakes(self.core, self.workspace, self.codex_home, task["worker"], wake_records)
            self.save_summary(task, worker, wakes, receipts)
            if task["done"] is not None:
                self.finish_task(task, worker, wakes, receipts)
                continue
            self.worker_stall(task, worker, wakes)
            self.save_summary(task, worker, wakes, receipts)
            self.monitor_events(task, receipts)


def tick(home, config, current=None, core=None):
    core = _core(core)
    current = current if current is not None else core.now()
    log = {"registered": [], "rejected": [], "superseded": [], "queued": [], "errors": []}
    enabled = [(path, route) for path, route in config["workspaces"].items()
               if route.get("deliver") == "queue" and route.get("tasks") is True]
    if not enabled:
        return log
    # The lock spans the send, but SQLite write transactions never span external queue calls.
    with core._wake_lock(os.path.join(home, _DB_NAME), timeout=0), closing(_database(home)) as db:
        for path, route in enabled:
            workspace = os.path.realpath(path)
            try:
                if any(core._runner_inside(home, watched) for watched in config["workspaces"]):
                    raise ValueError("runner 配置和任务状态必须位于被监视目录之外")
                prefix, codex_home = core._runner_template(config, route["template"], "queue")
                if any(core._runner_inside(codex_home, watched) for watched in config["workspaces"]):
                    raise ValueError("来源 CODEX_HOME 必须位于被监视目录之外")
                options = core._runner_task_options(config, route)
                _WorkspaceTick(core, db, home, workspace, prefix, codex_home, options, current, log).run()
            except (OSError, ValueError, sqlite3.Error) as error:
                log["errors"].append({"workspace": workspace, "error": str(error)})
    return log


def _show_rejections(db, workspace, task_id, task, session):
    rejections = []
    for kind in ("task", "supervise"):
        # Keep the verified task visible after later declaration replays.
        if kind == "task" and task:
            continue
        registered = task and task["supervisor"]
        if registered and not session:
            continue
        sender = session if registered else None
        record = db.execute("""SELECT kind, id, status, reason FROM task_records
            WHERE workspace=? AND task=? AND kind=? AND (? IS NULL OR sender=?)
            ORDER BY observed DESC, rowid DESC LIMIT 1""",
            (workspace, task_id, kind, sender, sender)).fetchone()
        if record and record["status"] == "rejected":
            rejections.append({key: record[key] for key in ("kind", "id", "reason")})
    return rejections


def show(home, workspace, task_id, core=None):
    core = _core(core)
    if not Path(home, _DB_NAME).is_file():
        raise ValueError("任务尚未由 runner 核验登记")
    workspace_key = core._runner_cwd_path(os.path.realpath(workspace))
    with closing(_database(home, readonly=True)) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT * FROM tasks WHERE workspace=? AND id=?",
                         (workspace_key, task_id)).fetchone()
        rejections = _show_rejections(db, workspace_key, task_id, row, os.environ.get("CODEX_THREAD_ID"))
        superseded = db.execute("""SELECT id, status, reason FROM task_records
            WHERE workspace=? AND task=? AND kind='nudge' AND status='superseded'
            GROUP BY id, status, reason ORDER BY MIN(observed), id""", (workspace_key, task_id)).fetchall()
    if not row or not row["snapshot"]:
        if rejections:
            return {"id": task_id, "status": "rejected", "rejections": rejections}
        raise ValueError("任务尚未由 runner 核验登记")
    summary = json.loads(row["snapshot"])
    cached_replies = list(zip(summary.pop("reply_ids", []), summary["recent_replies"]))
    if rejections:
        summary["rejections"] = rejections
    if superseded:
        summary["superseded_nudges"] = [dict(record) for record in superseded]
    if summary["status"] == "archived":
        return summary
    config = core._runner_config(home)
    route = core._runner_workspace(config, workspace)
    if route and route.get("tasks") is True and route.get("deliver") == "queue":
        _, codex_home = core._runner_template(config, route["template"], "queue")
        if core._runner_cwd_path(os.path.realpath(codex_home)) == row["codex_home"]:
            with suppress(OSError, ValueError):
                activity = _activity(core, codex_home, workspace, row["worker"], row["started"], _SUMMARY_TAIL)
                if activity.last_end is not None:
                    summary["last_turn_end"] = core.iso(dt.datetime.fromtimestamp(activity.last_end, tz=dt.timezone.utc))
                replies = dict(cached_replies)
                replies.update(activity.replies)
                summary["recent_replies"] = list(replies.values())[-5:]
            with suppress(OSError, ValueError):
                summary["receipts"] = [data for _, data, _ in _receipt_rows(core, workspace)[:10]]
            with suppress(OSError, ValueError):
                wakes = _workspace_json(core, workspace, "wakes")
                summary["wakes"] = _worker_wakes(core, workspace, codex_home, row["worker"], wakes, verify_open=False)
    started = core.parse_ts(summary["last_turn_end"])
    if started is not None:
        summary["seconds_since_last_turn_end"] = max(0, (core.now() - started).total_seconds())
    return summary
