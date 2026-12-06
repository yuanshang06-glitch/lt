"""Write task requests and verify them against the shell invocation in a Codex rollout."""

import datetime as dt
import hashlib
import json
import os
import re
import tempfile
from urllib.parse import unquote, urlsplit


RECORD_KINDS = {
    "task": ("tasks", ("goal",)),
    "done": ("task-done", ("task", "summary")),
    "supervise": ("supervisors", ("task",)),
    "nudge": ("nudges", ("task", "message")),
}
SCHEMA = "lt-task-record/1"
SIGNATURE_VERSION = "lt-task-sig/1"
SIGNATURE_PREFIX = "[lt] 任务签名 " + SIGNATURE_VERSION + " "
_SIGNED_FIELDS = ("schema", "kind", "id", "thread_id", "cwd", "created_at", "signature_version")
_MAX_RECORD_BYTES = 512 * 1024
_CLOCK_TOLERANCE = dt.timedelta(seconds=2)
_RETRY_FILENAME = re.compile(r"([a-z0-9-]+)\.([0-9a-f]{64})\.json")


class OriginMissing(ValueError):
    """A matching command output is absent from the rollout."""


class OriginPending(OriginMissing):
    """The CLI just wrote the record and its command output may still be flushing."""


class OriginCommandStyle(OriginMissing):
    """A completed, attributable registration only failed the strict command check."""

    def __init__(self, reason, started_at):
        super().__init__(reason)
        self.started_at = started_at


def _core(core):
    if core is None:
        import lt as core
    return core


def _id(value, core):
    if not isinstance(value, str):
        raise ValueError("任务相关 ID 必须是字符串")
    try:
        return core._wake_id(value)
    except core.argparse.ArgumentTypeError:
        raise ValueError("任务相关 ID 必须包含 1–64 个小写字母、数字或连字符，且不能是设备名") from None


def record_path(workspace, kind, record_id, core=None):
    return os.path.join(workspace, ".lt", RECORD_KINDS[kind][0], _id(record_id, _core(core)) + ".json")


def signature(record):
    fields = _SIGNED_FIELDS + RECORD_KINDS[record["kind"]][1]
    raw = json.dumps({key: record[key] for key in fields}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _validate(workspace, kind, record, core):
    fields = _SIGNED_FIELDS + RECORD_KINDS[kind][1] + ("signature",)
    if not isinstance(record, dict) or not all(isinstance(record.get(key), str) for key in fields):
        raise ValueError("任务记录缺少必填字符串字段")
    if record["schema"] != SCHEMA or record["kind"] != kind or record["signature_version"] != SIGNATURE_VERSION:
        raise ValueError("任务记录类型或签名版本不符")
    _id(record["id"], core)
    if "task" in RECORD_KINDS[kind][1]:
        _id(record["task"], core)
    core._runner_session(record["thread_id"])
    if core._runner_cwd_path(record["cwd"]) != core._runner_cwd_path(workspace):
        raise ValueError("任务记录的工作区不符")
    created = core.parse_ts(record["created_at"])
    if created is None:
        raise ValueError("任务记录缺少有效的创建时间")
    text_key = {"task": "goal", "done": "summary", "nudge": "message"}.get(kind)
    if text_key:
        value = record[text_key]
        if not value.strip() or "\x00" in value:
            raise ValueError("%s 不能为空或包含 NUL" % text_key)
        if kind in ("task", "done") and len(value.splitlines()) != 1:
            raise ValueError("%s 需要写成一行" % text_key)
        if kind == "nudge" and len(value) > 2000:
            raise ValueError("追问内容超过 2000 字")
    return created


def read_records(workspace, kind, core=None):
    """Yield (id, path, record, error, raw) for files directly under the record directory."""
    core = _core(core)
    leaf = RECORD_KINDS[kind][0]
    root = os.path.join(workspace, ".lt", leaf)
    try:
        with core._runner_stable_dirs(workspace, leaf):
            names = sorted(name for name in os.listdir(root) if name.endswith(".json"))
            for name in names:
                retry = _RETRY_FILENAME.fullmatch(name) if kind == "task" else None
                record_id, path = retry[1] if retry else name[:-5], os.path.join(root, name)
                raw = None
                try:
                    _id(record_id, core)
                    with core._runner_open_regular(path) as stream:
                        raw = stream.read(_MAX_RECORD_BYTES + 1)
                    if len(raw) > _MAX_RECORD_BYTES:
                        raw = None
                        raise ValueError("任务记录超过读取上限")
                    record = json.loads(raw)
                    _validate(workspace, kind, record, core)
                    if record["id"] != record_id:
                        raise ValueError("任务记录 ID 与文件名不符")
                except (OSError, ValueError, OverflowError, RecursionError) as error:
                    yield record_id, path, None, str(error), raw
                else:
                    yield record_id, path, record, None, raw
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        yield leaf, root, None, str(error), None


def mark_rejected(workspace, kind, record_id, raw, reason, core=None, *, path=None):
    """Mirror a host rejection into the same unchanged ordinary record, if possible."""
    if raw is None:
        return None
    core = _core(core)
    try:
        record = json.loads(raw)
        if not isinstance(record, dict):
            return None
        record.update(status="rejected", rejection_reason=reason)
        encoded = json.dumps(record, ensure_ascii=True, indent=2).encode("utf-8")
        if len(encoded) > _MAX_RECORD_BYTES:
            return None
        if path is None:
            path = record_path(workspace, kind, record_id, core)
        with core._runner_stable_dirs(workspace, RECORD_KINDS[kind][0]):
            with core._runner_open_regular(path, writable=True) as stream:
                if stream.read(_MAX_RECORD_BYTES + 1) != raw:
                    return None
                status = os.fstat(stream.fileno())
                core._runner_path_check(path, status=status)
                if not core.IS_WIN and not os.path.samestat(status, os.lstat(path)):
                    return None
                stream.seek(0)
                stream.write(encoded)
                stream.truncate()
                stream.flush()
    except (OSError, ValueError, RecursionError):
        return None
    return encoded


_SHELL_NAMES = {"powershell", "powershell.exe", "pwsh", "pwsh.exe", "bash", "sh", "zsh",
                "bash.exe", "sh.exe", "zsh.exe"}
_SHELL_FLAGS = {"-command", "-c", "-lc", "-noprofile", "-noninteractive", "-nologo", "-l"}
_ASSIGNMENT_NAMES = r"(?:LT_HOME|PYTHONIOENCODING|PYTHONUTF8)"
_PS_SINGLE = r"'(?:(?:'')|[^'‘’])*'"
_PS_DOUBLE = r'"(?:`["`$]|[^"“”`$])*"'
_PS_LITERAL = r"(?:" + _PS_SINGLE + "|" + _PS_DOUBLE + ")"
_PS_CASE = re.IGNORECASE | re.ASCII
_PS_END = re.compile(r"[ \t]*(?:;|\r?\n)")
_POSIX_END = re.compile(r"[ \t]*[;\n]")
_PS_ENCODING = (r"(?:\[(?:System\.)?Text\.Encoding\]::UTF8"
                r"|New-Object[ \t]+System\.Text\.UTF8Encoding(?:[ \t]+\$false|\(\$false\))"
                r"|\[System\.Text\.UTF8Encoding\]::new\(\$false\))")
_PS_SETUP = re.compile(
    r"(?:\$env:" + _ASSIGNMENT_NAMES + r"[ \t]*=[ \t]*" + _PS_LITERAL
    + r"|(?:\[Console\]::(?:OutputEncoding|InputEncoding)|\$OutputEncoding)[ \t]*=[ \t]*" + _PS_ENCODING
    + r"|chcp[ \t]+65001(?:[ \t]*(?:>[ \t]*\$null|\|[ \t]*Out-Null))?)" + _PS_END.pattern,
    _PS_CASE,
)
_PS_LOCATION = re.compile(r"(?:Set-Location(?:[ \t]+(?P<literal>-LiteralPath))?|cd)[ \t]+", _PS_CASE)
_POSIX_LOCATION = re.compile(r"cd[ \t]+")
_POSIX_EXPORT = re.compile(r"export[ \t]+" + _ASSIGNMENT_NAMES + "=")
_PS_TOKEN = re.compile(r"(?P<single>" + _PS_SINGLE + r")|(?P<double>" + _PS_DOUBLE
                       + r''')|(?P<bare>[^\s'"‘’“”`$;|&<>(){}@#*?\[\]]+)''')
_POSIX_TOKEN = re.compile(r"""(?P<single>'[^']*')|(?P<double>"(?:\\["\\$`]|[^"\\$`!])*")|(?P<escape>\\[^\n])|(?P<bare>[^\s'"\\`$;|&<>(){}#*?\[\]~!]+)""")
_POSIX_ASSIGNMENT = re.compile(_ASSIGNMENT_NAMES +
                               r"""=(?:'[^']*'|"[^"$`\\!]*"|[^\s'"\\`$;|&<>(){}#*?\[\]~!]*)[ \t]+""")
# Recognize a complete argv word with one leading home reference. Quoting and
# separators here are specific to the shell that would actually expand it.
_PS_HOME_PREFIX = r"(?:\$HOME|\$env:USERPROFILE)"
_PS_HOME_WORD = re.compile(r'(?i)(?:"(?P<quoted>' + _PS_HOME_PREFIX + r'[/\\][^"‘’“”`$\r\n]*)"|'
                           r'(?P<bare>' + _PS_HOME_PREFIX + r'''[/\\][^\s'"‘’“”`$;|&<>(){}@#*?\[\],]*))(?=[ \t]|$)''')
_POSIX_HOME_WORD = re.compile(r'''(?:"(?P<quoted>\$HOME/[^"\\$`!\r\n]*)"|'''
                              r'''(?P<bare>(?:\$HOME|~)/[^\s'"\\`$;|&<>(){}#*?\[\]~!]*))(?=[ \t]|$)''')


def _runner_account_home():
    return os.path.expanduser("~")


def _expand_home_word(match, powershell):
    word = match["quoted"] or match["bare"]
    prefix, path = re.split(r"(?=[/\\])", word, maxsplit=1)
    home = _runner_account_home()
    if not os.path.isabs(home):
        return None
    if prefix.lower().startswith("$env:"):
        profile = os.environ.get(prefix[5:])
        if not profile or os.path.normcase(os.path.normpath(profile)) != os.path.normcase(os.path.normpath(home)):
            return None
    if not powershell and prefix == "$HOME" and match["bare"] and re.search(r"[ \t\n*?\[\]]", home):
        # Unquoted parameter expansion can split into several arguments or glob.
        return None
    return home + path


def _literal_text(part, powershell):
    text = part.group()
    if part.lastgroup == "single":
        return text[1:-1].replace("''", "'") if powershell else text[1:-1]
    if part.lastgroup == "double":
        escape = "`" if powershell else "\\"
        return re.sub(re.escape(escape) + "(.)", r"\1", text[1:-1])
    return text[1:] if part.lastgroup == "escape" else text


def _literal_word(script, offset, token, powershell, delimiters):
    pieces = []
    while offset < len(script) and script[offset] not in delimiters:
        part = token.match(script, offset)
        if not part:
            return None, offset
        pieces.append(_literal_text(part, powershell))
        offset = part.end()
    return "".join(pieces), offset


def _workspace_location(path, workspace, core, powershell, literal_path):
    # Without -LiteralPath, PowerShell resolves globs even inside quotes.
    if not path or path.startswith("-") or (powershell and not literal_path and re.search(r"[*?\[\]]", path)):
        return False
    if not os.path.isabs(path):
        if os.path.splitdrive(path)[0]:
            return False  # A drive-relative path can use a separate per-drive cwd.
        if not powershell and path.split("/", 1)[0] not in (".", ".."):
            return False  # Other relative POSIX operands can use CDPATH.
    target = os.path.join(workspace, path)
    if core._runner_cwd_path(target) != core._runner_cwd_path(workspace):
        return False
    try:
        # A link followed by '..' can normalize to the workspace lexically.
        return os.path.samefile(target, workspace)
    except (OSError, ValueError):
        return False


def _shell_prefix_end(script, powershell, workspace, core):
    if powershell:
        setup = _PS_SETUP.match(script)
        if setup:
            return setup.end()
        location = _PS_LOCATION.match(script)
        if not location:
            return None
        part = _PS_TOKEN.match(script, location.end())
        # In PowerShell a bare comma creates an array of arguments.
        if not part or (part.lastgroup == "bare" and "," in part.group()):
            return None
        end = _PS_END.match(script, part.end())
        path = _literal_text(part, True)
        literal_path = bool(location["literal"])
    else:
        export = _POSIX_EXPORT.match(script)
        if export:
            value, offset = _literal_word(script, export.end(), _POSIX_TOKEN, False, " \t;\n")
            end = _POSIX_END.match(script, offset) if value is not None else None
            return end.end() if end else None
        location = _POSIX_LOCATION.match(script)
        if not location:
            return None
        path, offset = _literal_word(script, location.end(), _POSIX_TOKEN, False, " \t;\n")
        end = _POSIX_END.match(script, offset) if path is not None else None
        literal_path = True
    if end and _workspace_location(path, workspace, core, powershell, literal_path):
        return end.end()
    return None


def _shell_words(script, powershell, workspace, core):
    if "\x00" in script:
        return [], None
    whitespace = " \t\r\n" if powershell else " \t\n"
    script = script.strip(whitespace)
    remaining_prefixes = 6
    while remaining_prefixes:
        end = _shell_prefix_end(script, powershell, workspace, core)
        if end is None:
            break
        script = script[end:].lstrip(whitespace)
        remaining_prefixes -= 1
    if powershell:
        if script.startswith("&"):
            script = script[1:].lstrip(" \t")
        token = _PS_TOKEN
        home_word = _PS_HOME_WORD
    else:
        for _ in range(min(3, remaining_prefixes)):
            assignment = _POSIX_ASSIGNMENT.match(script)
            if not assignment:
                break
            script = script[assignment.end():].lstrip(" \t")
        if _POSIX_ASSIGNMENT.match(script):
            return [], None
        token = _POSIX_TOKEN
        home_word = _POSIX_HOME_WORD
    words = []
    home_index = None
    while script:
        match = home_word.match(script)
        if match:
            expanded = _expand_home_word(match, powershell)
            if home_index is not None or expanded is None:
                return [], None
            home_index = len(words)
            words.append(expanded)
            script = script[match.end():].lstrip(" \t")
            continue
        word, end = _literal_word(script, 0, token, powershell, " \t")
        if word is None:
            return [], None
        words.append(word)
        script = script[end:].lstrip(" \t")
    return words, home_index


def _basename(name):
    return re.split(r"[/\\]", name)[-1].lower()


def _registration_args(command, kind, record, workspace, core):
    if not isinstance(command, list) or not command or not all(isinstance(part, str) for part in command):
        return False
    exe = _basename(command[0])
    home_index = None
    if exe in _SHELL_NAMES:
        flags = [word.lower() for word in command[1:-1]]
        if not flags or flags[-1] not in ("-command", "-c", "-lc") or any(f not in _SHELL_FLAGS for f in flags):
            return False
        command, home_index = _shell_words(command[-1], exe.startswith(("powershell", "pwsh")), workspace, core)
        if not command:
            return False
        exe = _basename(command[0])
    if command[0] in ("lt", "lt.exe"):
        if home_index is not None:
            return False
        args = command[1:]
    elif re.fullmatch(r"(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?", exe):
        offset = 1
        while offset < len(command) and command[offset] in ("-B", "-E", "-I", "-s", "-S", "-u", "-X"):
            offset += 2 if command[offset] == "-X" else 1
        if offset >= len(command) or (home_index is not None and home_index != offset):
            return False
        script = os.path.abspath(os.path.join(workspace, command[offset]))
        if core._runner_cwd_path(script) != core._runner_cwd_path(os.path.realpath(core.__file__)):
            return False
        args = command[offset + 1:]
    else:
        return False
    prefixes = {"task": ["task", "start"], "done": ["task", "done"], "supervise": ["supervise"], "nudge": ["nudge"]}
    prefix = prefixes[kind]
    if args[:len(prefix)] != prefix:
        return False
    expected = {"--" + key: record[key] for key in RECORD_KINDS[kind][1]}
    if kind in ("task", "nudge"):
        expected["--id"] = record["id"]
    elif kind == "done":
        expected["--id"] = expected.pop("--task")
    options = iter(args[len(prefix):])
    for arg in options:
        flag, equal, value = arg.partition("=")
        if flag not in expected or (value if equal else next(options, None)) != expected.pop(flag):
            return False
    return not expected


_CORRECTION_CONTROL = re.compile(
    r"(?i)^(?:if|then|elif|else|fi|case|esac|for|foreach|while|until|do|done|switch|"
    r"function|filter|trap|try|catch|finally|exit|return|break|continue|"
    r"push-location|pop-location|pushd|popd|chdir|sl)(?=\s|[;({]|$)"
)
_CORRECTION_LOCATION = re.compile(r"(?i)^(?:set-location|cd)(?=\s|$)")
_CORRECTION_GOAL_VALUE = "lt-correction-goal"


def _simple_goal_operand(name):
    variable = r"\$(?:" + name + r"|\{" + name + r"\})"
    return re.compile(r'--goal(?:=|[ \t]+)(?P<operand>' + variable + r'|"' + variable + r'")'
                      r"(?=[ \t;\r\n|<>&]|$)")


_GOAL_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_PS_SIMPLE_GOAL = _simple_goal_operand(r"(?:(?i:env):)?" + _GOAL_NAME)
_POSIX_SIMPLE_GOAL = _simple_goal_operand(_GOAL_NAME)


def _correction_fragments(script, powershell):
    """Find simple top-level commands without treating quoted or grouped text as commands."""
    if "\x00" in script or powershell and any(char in script for char in "‘’“”"):
        return ()
    fragments = []
    groups = []
    quote = None
    escape = "`" if powershell else "\\"
    separators = ";\r\n" if powershell else ";\n"
    simple_goal = _PS_SIMPLE_GOAL if powershell else _POSIX_SIMPLE_GOAL
    start = 0
    end = None
    goal_span = None

    def append_fragment(stop):
        if goal_span is None:
            fragments.append((script[start:stop].strip(), False))
        else:
            left, right = goal_span
            fragment = script[start:left] + _CORRECTION_GOAL_VALUE + script[right:stop]
            fragments.append((fragment.strip(), True))

    i = 0
    while i < len(script):
        char = script[i]
        if char == escape and quote != "'":
            i += 3 if powershell and script.startswith("\r\n", i + 1) else 2
            continue
        elif quote:
            if char == quote:
                if powershell and i + 1 < len(script) and script[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            elif powershell and script.startswith("$(", i):
                return ()
        elif char in "'\"":
            quote = char
        elif (powershell and script.startswith(("<#", "@'", '@"'), i)
              or not powershell and (char == "`" or script.startswith("<<", i))):
            # Block comments and multiline string bodies need shell-specific parsing.
            return ()
        elif char == "#" and (i == start or script[i - 1].isspace() or script[i - 1] in "|&;()<>"):
            end = i if end is None else end
            line_end = script.find("\n", i)
            i = len(script) if line_end < 0 else line_end
            continue
        elif char in "([{":
            groups.append(char)
        elif char in ")]}":
            if not groups or "([{".index(groups.pop()) != ")]}".index(char):
                return ()
        elif not groups and end is None and (char in "|<>" or script.startswith("&&", i)):
            # A redirection target or a conditional command is not a separate proof.
            end = i
        elif not groups and char in separators:
            append_fragment(end if end is not None else i)
            start, end, goal_span = i + 1, None, None
        elif not groups and end is None and char == "-" and (i == start or script[i - 1] in " \t"):
            match = simple_goal.match(script, i)
            if match and goal_span is None:
                goal_span = match.span("operand")
                i = match.end()
                continue
        i += 1
    if quote or groups:
        return ()
    append_fragment(end)
    return fragments


def _attributable_registration(command, kind, record, workspace, core):
    if kind not in ("task", "supervise"):
        return False
    if not isinstance(command, list) or not command or not all(isinstance(part, str) for part in command):
        return False
    exe = _basename(command[0])
    if exe not in _SHELL_NAMES or len(command) < 3 or record["signature"] in command[-1]:
        return False
    powershell = exe.startswith(("powershell", "pwsh"))
    for fragment, variable_goal in _correction_fragments(command[-1], powershell):
        if (_CORRECTION_CONTROL.match(fragment)
                or _CORRECTION_LOCATION.match(fragment)
                and _shell_prefix_end(fragment + ";", powershell, workspace, core) is None):
            return False
        if not fragment or powershell and fragment[0] in "'\"":
            continue
        # Only attribution maps a whole goal variable to a literal placeholder.
        # The original command already failed strict verification and cannot be accepted here.
        expected = dict(record, goal=_CORRECTION_GOAL_VALUE) if variable_goal and kind == "task" else record
        if _registration_args([*command[:-1], fragment], kind, expected, workspace, core):
            return True
    return False


def _cwd(value, core):
    if not isinstance(value, str):
        return None
    if value.startswith("file://"):
        uri = urlsplit(value)
        if uri.query or uri.fragment:
            return None
        value = unquote(uri.path)
        if uri.netloc not in ("", "localhost"):
            if not core.IS_WIN:
                return None
            value = "//" + uri.netloc + value
        elif core.IS_WIN and re.match(r"^/[A-Za-z]:/", value):
            value = value[1:]
    return core._runner_cwd_path(value) if os.path.isabs(value) else None


def _event_time(payload, key, fallback, core):
    value = payload.get(key)
    if value is None:
        return core.parse_ts(fallback)
    if type(value) is not int:
        return None
    return dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc)


def verify_origin(codex_home, workspace, kind, record, core=None):
    core = _core(core)
    created = _validate(workspace, kind, record, core)
    digest = signature(record)
    if record["signature"] != digest:
        raise ValueError("任务签名与记录内容不一致")
    session = record["thread_id"]
    work = core._runner_cwd_path(workspace)
    signed = SIGNATURE_PREFIX + digest
    saw_signature = False
    saw_rejected_args = False
    attributable_start = None
    with core._runner_open_rollout(codex_home, workspace, session) as stream:
        for at, payload in core._runner_rollout_events(stream):
            if payload.get("type") != "item_completed" or payload.get("thread_id") != session:
                continue
            item = payload.get("item")
            if (not isinstance(item, dict) or item.get("type") != "CommandExecution"
                    or item.get("status") != "completed" or type(item.get("exit_code")) is not int
                    or item["exit_code"] != 0):
                continue
            output = item.get("aggregated_output")
            if not isinstance(output, str) or signed not in output.splitlines():
                continue
            saw_signature = True
            try:
                if _cwd(item.get("cwd"), core) != work:
                    continue
                started = _event_time(payload, "started_at_ms", at, core)
                completed = _event_time(payload, "completed_at_ms", at, core)
                if (started is None or completed is None or completed < started
                        or not started - _CLOCK_TOLERANCE <= created <= completed + _CLOCK_TOLERANCE):
                    continue
                command = item.get("command")
                turn_id, item_id = payload.get("turn_id"), item.get("id")
                has_identity = all(isinstance(value, str) and value for value in (turn_id, item_id))
                if not _registration_args(command, kind, record, workspace, core):
                    saw_rejected_args = True
                    if has_identity and _attributable_registration(command, kind, record, workspace, core):
                        if attributable_start is None or started > attributable_start:
                            attributable_start = started
                    continue
            except (OSError, ValueError, OverflowError):
                continue
            if not has_identity:
                continue
            return {"started_at": started, "completed_at": completed, "turn_id": turn_id, "item_id": item_id}
    reason = ("来源 rollout 的任务调用命令或参数不符合核验要求" if saw_rejected_args
              else "来源 rollout 缺少同一次、工作区及时间相符的任务调用和签名输出")
    if not saw_signature and 0 <= (core.now() - created).total_seconds() < 3:
        raise OriginPending(reason)
    if attributable_start is not None:
        raise OriginCommandStyle(reason, attributable_start)
    raise OriginMissing(reason)


def retry_signature(path):
    match = _RETRY_FILENAME.fullmatch(os.path.basename(path))
    return match[2] if match else None


def _write_new(workspace, kind, record, core, *, home=None, codex_home=None):
    leaf = RECORD_KINDS[kind][0]
    path = record_path(workspace, kind, record["id"], core)
    with core._runner_stable_directories([workspace]):
        root = core._runner_directory(workspace, leaf, create=True)
    with core._runner_stable_dirs(workspace, leaf):
        fd, tmp = tempfile.mkstemp(prefix=".lt-", suffix=".tmp", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=False, indent=2)
            # Windows rename and POSIX link both publish without overwriting an existing entry.
            publish = os.rename if core.IS_WIN else os.link
            try:
                publish(tmp, path)
            except FileExistsError:
                if kind != "task" or home is None or codex_home is None:
                    raise ValueError("任务记录 ID 已存在：%s" % record["id"]) from None
                import lt_task_runner
                prior = lt_task_runner.registration_retry(home, workspace, codex_home, record, core)
                if prior is None:
                    raise ValueError("任务记录 ID 已存在：%s" % record["id"]) from None
                path = os.path.join(root, "%s.%s.json" % (record["id"], prior))
                try:
                    publish(tmp, path)
                except FileExistsError:
                    raise ValueError("此任务记录已重试：%s" % record["id"]) from None
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)
    return path


def command(a, core=None):
    core = _core(core)
    if os.environ.get("LT_HOME_REQUIRED") == "1" and not os.environ.get("LT_HOME"):
        raise ValueError("已要求隔离 LT_HOME，请先设置专用执行器配置目录")
    home = core._wake_home()
    workspace = os.path.realpath(os.getcwd())
    config = core._runner_config(home)
    route = core._runner_workspace(config, workspace)
    if not route or not route.get("tasks"):
        raise ValueError('此工作区未启用长任务。请主人运行 lt runner add "%s" --deliver queue --tasks' % workspace)
    if core._runner_inside(home, workspace):
        raise ValueError("runner 配置必须位于被监视目录之外")
    _, codex_home = core._runner_template(config, route["template"], "queue")
    if a.cmd == "task" and a.task_action == "show":
        import lt_task_runner
        summary = lt_task_runner.show(home, workspace, _id(a.id, core), core=core)
        rejections = summary.get("rejections", [])
        if rejections:
            hint = "只用一条命令，前面最多加 LT_HOME / PYTHONIOENCODING / PYTHONUTF8 字面量赋值。"
            if summary["status"] == "rejected" and any(row["kind"] == "task" for row in rejections):
                hint += "收到 [lt 登记未生效] 时用原 ID 和参数重试，其他情况改用尚未占用的 ID。"
            summary["rejection_hint"] = hint
        if a.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            for row in rejections:
                print("被拒绝：%s" % row["reason"])
            if rejections:
                print("改法：%s" % summary["rejection_hint"])
            if summary["status"] != "rejected":
                _print_summary(summary, core)
        return 2 if rejections else 0
    session = core._runner_session(os.environ.get("CODEX_THREAD_ID"))
    created = core.iso(core.now())
    record = {"schema": SCHEMA, "thread_id": session, "cwd": workspace,
              "created_at": created, "signature_version": SIGNATURE_VERSION}
    if a.cmd == "task":
        if a.task_action == "start":
            record.update(kind="task", id=a.id, goal=a.goal)
        else:
            record.update(kind="done", id=core.uuid.uuid4().hex, task=a.id, summary=a.summary)
    elif a.cmd == "supervise":
        record.update(kind="supervise", id=core.uuid.uuid4().hex, task=a.task)
    else:
        record.update(kind="nudge", id=a.id, task=a.task, message=a.message)
    record["signature"] = signature(record)
    _validate(workspace, record["kind"], record, core)
    path = _write_new(workspace, record["kind"], record, core, home=home, codex_home=codex_home)
    print("[lt] 已写入待核验的任务记录 %s" % path)
    print(SIGNATURE_PREFIX + record["signature"], flush=True)
    return 0


def _print_summary(summary, core):
    status = {"done": "已完成", "archived": "已归档"}.get(summary["status"], "进行中")
    print("%s  %s" % (summary["id"], status))
    print("目标  %s" % summary["goal"])
    print("开始时间  %s" % summary["started_at"])
    print("追问次数  %d/%d" % (summary["nudge_count"], summary["nudge_max"]))
    for nudge in summary.get("superseded_nudges", []):
        print("  %s  %s  %s" % (nudge["id"], nudge["status"], nudge["reason"]))
    elapsed = summary["seconds_since_last_turn_end"]
    print("最近一轮结束  %s" % ("%s前" % core.fmt_secs(elapsed) if elapsed is not None else "暂无记录"))
    if summary["summary"]:
        print("完成结果  %s" % summary["summary"])
    if summary.get("final_report"):
        print("监工最终汇报")
        print(summary["final_report"])
    print("最近的代理回复")
    for reply in summary["recent_replies"]:
        print("  %s" % reply)
    print("最近的回执")
    for receipt in summary["receipts"]:
        print("  %s  %s" % (receipt["id"], receipt["status"]))
    print("唤醒")
    for wake in summary["wakes"]:
        print("  %s  %s" % (wake["id"], wake["status"]))
