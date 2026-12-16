"""Information Barrier audit: transcript event extraction and tool-call findings."""

from __future__ import annotations

import ast
import json
import re
from typing import Any, Iterator, Mapping, Optional

from .barrier_argv import (
    Finding,
    HOLDOUT_PHASES,
    V4A_FILE_RE,
    bb_readable,
    fail,
    holdout_path,
    normalize_phase,
    scratch_path,
    terminal_findings,
)


# --- Information Barrier audit ----------------------------------------------------------
#
# Allowlist-first and fail-closed (decisions d_708be9862999 / d_7bb5a9480480): an executed
# action is clean only when it matches an explicitly safe shape; anything opaque, dynamic or
# unrecognized is a finding. This is a static transcript check, not a sandbox.

_MENTION_RE = re.compile(r"holdout|git\s+diff|git\s+show|gh\s+pr\s+diff|glab\s+mr\s+diff", re.IGNORECASE)
_COMMAND_TOOL_HINTS = ("terminal", "shell", "bash", "exec", "run_command", "command")
_PATH_KEYS = ("path", "file_path", "filepath", "file", "filename", "paths", "files", "target_path",
              "dir", "directory", "relative_path", "absolute_path", "notebook_path", "_raw")
_GLOB_KEYS = ("glob", "file_glob", "include", "includes")
_COMMAND_KEYS = ("command", "cmd", "script", "shell_command")
_TRACE_CMD_RE = re.compile(r"^\s*(?:\$|❯|>\s*\$)\s+(?P<cmd>\S.*)$")
_TRACE_TOOL_RE = re.compile(
    r"^\s*(?:\[(?:tool|tool_call|call)\]|(?:tool|tool_call|call)\s*:)\s*(?P<name>[\w.:-]+)\s*"
    r"(?:\((?P<args>.*)\)\s*$|(?P<rest>.*)$)",
    re.IGNORECASE,
)
_KV_RE = re.compile(r"(\w+)\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)")
_NON_ACTION_ROLES = frozenset({"system", "user", "developer", "tool", "function", "prompt", "skill"})
_MALFORMED = "_malformed"  # arguments that are neither a mapping nor parseable key=value text
_ARG_KEYS = ("arguments", "args", "input", "parameters", "params")


def _parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return {}
        try:
            parsed = json.loads(s)
        except ValueError:
            parsed = _MALFORMED
        if isinstance(parsed, Mapping):
            return dict(parsed)
        if parsed is not _MALFORMED or s[:1] in ("{", "["):
            # Any decodable non-object JSON (`null`, `123`, `true`, `[]`, `"x"`) is opaque.
            return {_MALFORMED: s}
        return _kv_pairs(s)
    return {} if raw is None else {_MALFORMED: repr(raw)}


def _kv_pairs(s: str) -> dict[str, Any]:
    """``key=value`` trace text: the pairs must cover the whole string (only whitespace or
    commas between them) with no repeated key; bare text without ``=`` is a ``_raw`` operand."""
    pairs: dict[str, Any] = {}
    pos = 0
    for m in _KV_RE.finditer(s):
        if s[pos:m.start()].strip(" \t,") or m.group(1) in pairs:
            return {_MALFORMED: s}
        pairs[m.group(1)] = m.group(2).strip("\"'")
        pos = m.end()
    if not pairs:
        return {"_raw": s.strip("\"'")}
    return {_MALFORMED: s} if s[pos:].strip(" \t,") else pairs


def _tool_event(name: Any, args: Any, index: int) -> dict[str, Any]:
    return {"kind": "tool", "name": str(name or "").strip(), "args": _parse_args(args), "index": index}


def _try_parse_json_text(text: str) -> tuple[bool, Any]:
    """``(True, payload)`` for a whole JSON document or a multi-line JSONL transcript."""
    stripped = text.strip()
    if stripped[:1] in ("[", "{"):
        try:
            return True, json.loads(stripped)
        except ValueError:
            pass
    jsonl = [ln for ln in text.splitlines() if ln.strip()]
    if len(jsonl) > 1 and all(ln.lstrip()[:1] == "{" for ln in jsonl):
        try:
            return True, [json.loads(ln) for ln in jsonl]
        except ValueError:
            pass
    return False, None


def _trace_line_events(lines: list[str], actionable: bool, index: int) -> Iterator[dict[str, Any]]:
    """Plain-text trace lines: ``$ cmd`` / ``[tool] name(...)`` actions and barrier mentions."""
    for line in lines:
        if actionable:
            m = _TRACE_CMD_RE.match(line)
            if m:
                yield {"kind": "command", "command": m.group("cmd"), "index": index}
                continue
            m = _TRACE_TOOL_RE.match(line)
            if m:
                yield _tool_event(m.group("name"), m.group("args") if m.group("args") is not None else m.group("rest"), index)
                continue
        if _MENTION_RE.search(line):
            yield {"kind": "mention", "text": line.strip(), "index": index}


def _text_events(text: str, role: Optional[str], index: int) -> Iterator[dict[str, Any]]:
    parsed_ok, parsed = _try_parse_json_text(text)
    if parsed_ok:
        yield from _iter_events(parsed, index, role)
        return
    yield from _trace_line_events(text.splitlines(), role not in _NON_ACTION_ROLES, index)


def _action_events(payload: Mapping[str, Any], index: int, item_type: str) -> Iterator[dict[str, Any]]:
    """The tool call or command an actionable mapping itself represents (if any)."""
    fn = payload.get("function")
    if isinstance(fn, Mapping):
        yield _tool_event(fn.get("name"), fn.get("arguments"), index)
        return
    name = payload.get("tool") or payload.get("tool_name") or payload.get("name")
    explicit = "tool" in payload or "tool_name" in payload or any(k in payload for k in _ARG_KEYS)
    if name and (explicit or item_type in ("tool_use", "tool_call", "function_call")):
        # A null or omitted argument payload is still an executed call: audit it (fail closed).
        yield _tool_event(name, next((payload[k] for k in _ARG_KEYS if k in payload), None), index)
        return
    # `command` / `cmd` count whatever their type (a non-string fails closed downstream).
    key = next((k for k in _COMMAND_KEYS if k in ("command", "cmd") and k in payload
                or isinstance(payload.get(k), str)), None)
    if key is not None:
        event = {"kind": "command", "command": payload[key], "index": index}
        if "workdir" in payload or "cwd" in payload:
            event["workdir"] = _workdir_of(payload)
        yield event


def _effective_role(payload: Mapping[str, Any], role: Optional[str]) -> Optional[str]:
    """A non-action enclosing role (a user/system/tool envelope quoting a transcript) is never
    upgraded by a role nested inside it, so quoted calls stay quotes at every depth."""
    if role in _NON_ACTION_ROLES:
        return role
    return str(payload.get("role") or role or "").strip().lower() or None


def _iter_mapping_events(payload: Mapping[str, Any], index: int, role: Optional[str]) -> Iterator[dict[str, Any]]:
    # Resolve the effective role before descending into any container.
    item_role = _effective_role(payload, role)
    containers = [k for k in ("messages", "events", "transcript", "steps", "entries", "turns") if k in payload]
    if containers:
        for k in containers:
            yield from _iter_events(payload[k], index, item_role)
        return
    actionable = item_role not in _NON_ACTION_ROLES
    item_type = str(payload.get("type") or "").strip().lower()
    if item_type in ("text", "message") and "text" in payload:
        yield from _text_events(str(payload["text"]), item_role, index)
        return
    if item_type in ("tool_result", "function_call_output", "tool_output"):
        return
    if actionable:
        yield from _action_events(payload, index, item_type)
    for call in (payload.get("tool_calls") or []) if actionable else []:
        yield from _iter_events(call, index, item_role)
    content = payload.get("content")
    blocks = [content] if isinstance(content, str) else content if isinstance(content, (list, tuple)) else []
    for block in blocks:
        yield from _iter_events(block, index, item_role)


def _iter_events(payload: Any, index: int = 0, role: Optional[str] = None) -> Iterator[dict[str, Any]]:
    if isinstance(payload, str):
        yield from _text_events(payload, role, index)
    elif isinstance(payload, (list, tuple)):
        for i, item in enumerate(payload):
            yield from _iter_events(item, i, role)
    elif isinstance(payload, Mapping):
        yield from _iter_mapping_events(payload, index, role)


# Bucket 3: `execute_code` ---------------------------------------------------------------
# Decision d_620b2f058fc4: no Python sandbox. A snippet is clean only when every top-level
# statement is a `hermes_tools` import, `pass`, or an expression that is a static literal, a
# static-literal hermes_tools call, or `print(...)` of those. Anything else fails closed.

_HERMES_FNS: dict[str, tuple[str, ...]] = {
    "read_file": ("path", "offset", "limit"),
    "search_files": ("pattern", "target", "path", "file_glob", "limit", "offset", "output_mode", "context"),
    "terminal": ("command", "timeout", "workdir", "background"),
}
_PY_LANGS = ("", "python", "py")
_LITERAL_TYPES = (str, int, float, bool, type(None))


def _is_static_literal(node: Optional[ast.AST]) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_static_literal(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(k is not None and _is_static_literal(k) for k in node.keys) and all(
            _is_static_literal(v) for v in node.values)
    return False


def _hermes_import_ok(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.ImportFrom):
        return (stmt.level == 0 and stmt.module == "hermes_tools"
                and all(a.name in _HERMES_FNS and a.asname is None for a in stmt.names))
    return (isinstance(stmt, ast.Import) and len(stmt.names) == 1
            and stmt.names[0].name == "hermes_tools" and stmt.names[0].asname is None)


def _hermes_call(node: ast.AST) -> Optional[tuple[str, dict[str, Any]]]:
    """``(fn, kwargs)`` for a direct hermes_tools call with only static-literal arguments."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if isinstance(func, ast.Name):
        fn = func.id
    elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "hermes_tools":
        fn = func.attr
    else:
        return None
    params = _HERMES_FNS.get(fn)
    if params is None or len(node.args) > len(params) or any(k.arg is None for k in node.keywords):
        return None
    out: dict[str, Any] = {}
    for name, val in [*zip(params, node.args, strict=False), *((k.arg, k.value) for k in node.keywords)]:
        if not isinstance(val, ast.Constant) or not isinstance(val.value, _LITERAL_TYPES):
            return None
        out[str(name)] = val.value
    return fn, out


def _print_calls(node: ast.AST) -> Optional[list[tuple[str, dict[str, Any]]]]:
    """The hermes_tools calls inside an allowlisted literal ``print(...)``, else None."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"):
        return None
    if not all(k.arg in ("sep", "end") and isinstance(k.value, ast.Constant)
               and isinstance(k.value.value, (str, type(None))) for k in node.keywords):
        return None
    calls = []
    for arg in node.args:
        if _is_static_literal(arg):
            continue
        call = _hermes_call(arg)
        if call is None:
            return None
        calls.append(call)
    return calls


def _code_findings(code: str, canon: str) -> list[Finding]:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return [fail(canon, "", "unparseable Python")]
    calls: list[tuple[str, dict[str, Any]]] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Pass) or _hermes_import_ok(stmt):
            continue
        value = stmt.value if isinstance(stmt, ast.Expr) else None
        call = _hermes_call(value) if value is not None else None
        printed = _print_calls(value) if value is not None and call is None else None
        if value is None or not (_is_static_literal(value) or call or printed is not None):
            return [fail(canon, code, f"statement {type(stmt).__name__} at line {stmt.lineno} is not allowlisted")]
        calls += [call] if call else printed or []
    return [f for fn, args in calls for f in _tool_findings(fn, args, canon)]


def _execute_code_findings(args: Mapping[str, Any], canon: str) -> list[Finding]:
    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        return [fail(canon, "", "empty or non-string code")]
    lang = str(args.get("language") or args.get("lang") or "").strip().lower()
    if lang not in _PY_LANGS:
        return [fail(canon, "", f"non-Python code ({lang})")]
    return _code_findings(code, canon)


# Tool-call routing (Buckets 1 and 4) -----------------------------------------------------


def _string_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [v for v in value if isinstance(v, str)]
    return []


def _tool_kind(name: str, args: Mapping[str, Any]) -> str:
    """Route by tool name or by command/code key presence, never by the argument's value type,
    so opaque (non-string, missing) commands and code reach a fail-closed check."""
    low, tokens = name.lower(), _name_tokens(name)
    code_name = "execute_code" in low or bool(tokens & {"python", "interpreter"})
    shell_name = bool(tokens & {"terminal", "shell", "bash"}) or "run_command" in low
    if code_name or ("code" in args and not shell_name):
        return "code"
    if shell_name or any(k in args for k in ("command", "cmd")):
        return "command"
    if any(h in low for h in _COMMAND_TOOL_HINTS) and any(k in args for k in (*_COMMAND_KEYS, "_raw")):
        return "command"
    return "tool"


def _command_of(args: Mapping[str, Any]) -> Any:
    return next((args[k] for k in (*_COMMAND_KEYS, "_raw") if k in args), None)


def _workdir_of(args: Mapping[str, Any]) -> Any:
    """The one effective ``workdir`` / ``cwd`` string (None when both are absent or null).
    A non-string, empty or conflicting pair is returned as a tuple, which fails closed."""
    vals = [args[k] for k in ("workdir", "cwd") if args.get(k) is not None]
    if not vals:
        return None
    if len(vals) > 1 and vals[0] != vals[1]:
        return tuple(vals)
    return vals[0]


def _name_tokens(name: str) -> set[str]:
    leaf = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name.rsplit(".", 1)[-1]).lower()
    return {t for t in re.split(r"[^a-z0-9]+", leaf) if t}


def _file_tool_kind(name: str) -> Optional[str]:
    """``read`` / ``search`` / ``files`` (name-only listing) / ``write`` for filesystem tools, else None."""
    t = _name_tokens(name)
    fileish = t & {"file", "files", "notebook", "dir", "directory"}
    if "web" in t:
        return None
    if "glob" in t or (t & {"list", "ls"} and (fileish or t == {"ls"})):
        return "files"
    if t & {"grep", "ripgrep"} or ("search" in t and t & {"file", "files", "code", "codebase"}):
        return "search"
    if t & {"write", "patch", "edit", "editor"} or (t & {"create", "delete", "move", "rename"} and fileish):
        return "write"
    if t & {"read", "view", "cat", "open"} and (fileish or len(t) == 1):
        return "read"
    return None


def _arg_strings(args: Mapping[str, Any], keys: tuple[str, ...]) -> Optional[list[str]]:
    """Non-empty literal strings under the present ``keys``; None if any is opaque (null, empty,
    non-string). Only ``file_glob`` = ``None`` / ``"None"`` / ``"null"`` means omitted."""
    out: list[str] = []
    for k in keys:
        if k not in args:
            continue
        v = args[k]
        if k == "file_glob" and v in (None, "None", "null"):
            continue
        vals: list[Any] = [v] if isinstance(v, str) else list(v) if isinstance(v, (list, tuple)) and v else [None]
        strs = [x for x in vals if isinstance(x, str) and x.strip()]
        if len(strs) != len(vals):
            return None
        out.extend(strs)
    return out


def _file_findings(fkind: str, name: str, args: Mapping[str, Any], canon: str) -> list[Finding]:
    paths, globs = _arg_strings(args, _PATH_KEYS), _arg_strings(args, _GLOB_KEYS)
    names_only = fkind == "files" or (fkind == "search" and str(args.get("target") or "").lower() == "files")
    pattern = _arg_strings(args, ("pattern",)) if fkind in ("search", "files") else []
    if paths is None or globs is None or pattern is None:
        return [fail(canon, name, f"{name} with a non-literal path or glob")]
    target = args.get("target")
    if fkind == "search" and target is not None and not (isinstance(target, str)
                                                         and target.lower() in ("files", "content")):
        return [fail(canon, name, f"{name} with an unknown target {target!r}")]
    if fkind == "write" and isinstance(args.get("patch"), str):
        paths += V4A_FILE_RE.findall(args["patch"])
    if not (paths or globs or pattern) or (fkind in ("read", "write") and not paths):
        return [fail(canon, name, f"{name} without a literal path operand")]
    if not names_only:
        pattern = []
    if canon in HOLDOUT_PHASES:
        return [("holdout_access", v, f"{name} targets holdout") for v in (*paths, *globs, *pattern)
                if holdout_path(v)]
    if names_only:
        return []
    if fkind == "search":
        return [("source_read", r, "content search outside the black-box allowlist")
                for r in (paths or ["."]) if not bb_readable(r, root=True)]
    if fkind == "write":
        return [("source_read", p, "write outside the black-box allowlist") for p in paths
                if not (bb_readable(p) or scratch_path(p))]
    return [("source_read", p, "read outside the black-box allowlist") for p in paths if not bb_readable(p)]


_WRAPPER_LIST_KEYS = ("calls", "tool_calls", "tool_uses", "invocations", "requests")
_WRAPPER_TOOLS = {"tool_call": "calls", "multi_tool_use.parallel": "tool_uses"}


def _wrapped_name(item: Mapping[str, Any]) -> Any:
    fn = item.get("function")
    fn = fn if isinstance(fn, Mapping) else {}
    return item.get("name") or item.get("tool") or item.get("recipient_name") or fn.get("name")


def _other_tool_findings(args: Mapping[str, Any], canon: str) -> list[Finding]:
    """Bucket 4: a non-filesystem tool flags only a whole string argument naming a holdout path."""
    if canon not in HOLDOUT_PHASES:
        return []
    values = [v.strip() for k, val in args.items() if k not in _WRAPPER_LIST_KEYS for v in _string_values(val)]
    return [("holdout_access", v, "argument names a holdout path") for v in values
            if v and not any(c.isspace() for c in v) and holdout_path(v)]


def _wrapper_items_ok(name: str, args: Mapping[str, Any]) -> bool:
    """A batching wrapper's call list must be a non-empty list of named call mappings."""
    key = _WRAPPER_TOOLS.get(name.removeprefix("functions."))
    if key is None:
        return True
    items = args.get(key)
    return isinstance(items, list) and bool(items) and all(isinstance(i, Mapping) and _wrapped_name(i) for i in items)


def _tool_findings(name: str, args: Mapping[str, Any], canon: str) -> list[Finding]:
    if _MALFORMED in args:
        return [fail(canon, name, f"{name} with unparseable arguments")]
    if not _wrapper_items_ok(name, args):
        return [fail(canon, name, f"{name} with a missing or malformed call list")]
    if "_too_deep" in args:
        return [fail(canon, name, f"{name} nested deeper than {_MAX_WRAPPER_DEPTH} batching wrappers")]
    fkind = _file_tool_kind(name)
    if fkind is not None:
        # A filesystem tool is always path-audited; a smuggled command / code payload is audited too.
        found = _file_findings(fkind, name, args, canon)
        if any(k in args for k in _COMMAND_KEYS):
            found += terminal_findings(_command_of(args), canon, _workdir_of(args))
        if "code" in args:
            found += _execute_code_findings(args, canon)
        return found
    kind = _tool_kind(name, args)
    if kind == "command":
        return terminal_findings(_command_of(args), canon, _workdir_of(args))
    if kind == "code":
        return _execute_code_findings(args, canon)
    return _other_tool_findings(args, canon)


_MAX_WRAPPER_DEPTH = 3


def _is_wrapper(event: Mapping[str, Any]) -> bool:
    return (event["name"].removeprefix("functions.") in _WRAPPER_TOOLS
            or any(isinstance(event["args"].get(k), list) for k in _WRAPPER_LIST_KEYS))


def _expand_wrappers(event: dict[str, Any], depth: int = 0) -> Iterator[dict[str, Any]]:
    """Yield an event plus the tool calls nested in batching wrappers (`tool_call` `calls`,
    `multi_tool_use.parallel` `tool_uses`, ...), which execute just like direct calls."""
    yield event
    if event.get("kind") != "tool":
        return
    if depth > _MAX_WRAPPER_DEPTH:
        if _is_wrapper(event):
            yield {**event, "args": {"_too_deep": True}}
        return
    for key in _WRAPPER_LIST_KEYS:
        items = event["args"].get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            fn = item.get("function")
            fn = fn if isinstance(fn, Mapping) else {}
            name = _wrapped_name(item)
            args = next((item[k] for k in _ARG_KEYS if k in item), fn.get("arguments"))
            if name:
                yield from _expand_wrappers(_tool_event(name, args, event["index"]), depth + 1)


def _evidence(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= 240 else text[:237] + "..."


def _event_findings(event: Mapping[str, Any], canon: str) -> tuple[str, Optional[str], str, list[Finding]]:
    """``(source, tool, evidence, findings)`` for one executed action."""
    if event["kind"] == "command":
        return "command", None, str(event["command"]), terminal_findings(event["command"], canon, event.get("workdir"))
    name, args = event["name"], event["args"]
    kind = "file" if _file_tool_kind(name) else _tool_kind(name, args)
    evidence = _command_of(args) if kind == "command" else args.get("code") if kind == "code" else name
    return "tool_call", name, str(evidence), _tool_findings(name, args, canon)


def executed_actions(transcript: Any) -> Iterator[dict[str, Any]]:
    """Executed actions only, with batching wrappers expanded; quoted mentions and non-action roles never appear.

    Each item is ``{"index", "tool", "command", "code"}``: ``tool`` is None for a ``$ <command>`` trace line or a
    command field, ``command`` is the command operand (any type, as transcribed) and ``code`` an execute_code body.
    """
    for event in (e for top in _iter_events(transcript) for e in _expand_wrappers(top)):
        if event["kind"] == "command":
            yield {"index": event["index"], "tool": None, "command": event["command"], "code": None}
        elif event["kind"] == "tool":
            args = event["args"]
            yield {"index": event["index"], "tool": event["name"], "command": _command_of(args), "code": args.get("code")}


def audit_barrier_leaks(transcript: Any, *, phase: str) -> dict[str, Any]:
    """Flag Information Barrier violations in a worker transcript (allowlist-first, fail-closed).

    Only executed actions count: structured tool calls, command fields, and explicit
    ``$ <command>`` / ``tool: <name> ...`` trace lines in assistant or unattributed text.
    System, user, tool-result and skill text (where prohibition rules are quoted) is
    never treated as an action; such mentions are counted in ``ignored_mentions``.
    """
    canon = normalize_phase(phase)
    rules = (
        ["holdout_access"] if canon in HOLDOUT_PHASES
        else ["diff_inspection", "source_read"] if canon == "verify-behavior"
        else []
    )
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    actions = mentions = 0
    for event in (e for top in _iter_events(transcript) for e in _expand_wrappers(top)):
        if event["kind"] == "mention":
            mentions += 1
            continue
        actions += 1
        if not rules:
            continue
        source, tool, text, hits = _event_findings(event, canon)
        for rule, path, reason in hits:
            evidence = _evidence(f"{text} {path}" if source == "tool_call" and text == tool and path else text)
            key = (rule, evidence, path or "")
            if key in seen:
                continue
            seen.add(key)
            item: dict[str, Any] = {"rule": rule, "source": source, "tool": tool, "evidence": evidence,
                                    "index": event["index"], "reason": reason}
            if path is not None:
                item["path"] = path
            findings.append(item)
    return {
        "phase": canon,
        "rules": rules,
        "clean": not findings,
        "leaked": bool(findings),
        "findings": findings,
        "inspected_actions": actions,
        "ignored_mentions": mentions,
    }
