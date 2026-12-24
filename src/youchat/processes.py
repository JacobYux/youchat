"""Inspect CLI processes on the host where a member will be opened. Also runs standalone over SSH."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import stat
from typing import List, Set

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

LSOF_SESSION_RE = re.compile(
    r"(?:/presence/|/conversations/|/sessions/\d{4}/\d{2}/\d{2}/rollout-[^/\n]*-)("
    + UUID_RE.pattern + r")(?:\.lock|\.db|\.jsonl)"
)


def _rollout_parent(path: str, sid: str) -> str:
    """Return the verified parent, or an empty string for a top-level session."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a rollout file")
        meta = json.loads(f.readline(1024 * 1024))
    payload = meta["payload"]
    if meta["type"] != "session_meta" or payload["id"] != sid:
        raise ValueError("rollout identity mismatch")
    source = payload["source"]
    if isinstance(source, str) and source and source != "subagent":
        return ""
    parent = source["subagent"]["thread_spawn"]["parent_thread_id"]
    if not UUID_RE.fullmatch(parent):
        raise ValueError("invalid parent")
    return parent


def _codex_roots(txt: str, ids: List[str]) -> List[str]:
    """Reduce a single PID's rollouts only when every chain ends at one open root."""
    parents = {}
    base = os.path.realpath(os.path.join(os.environ.get("CODEX_HOME") or
                                         os.path.expanduser("~/.codex"), "sessions"))
    try:
        for line in txt.splitlines():
            match = LSOF_SESSION_RE.search(line)
            if not match:
                continue
            sid = match.group(1)
            path = line[1:]
            if (not line.startswith("n/") or not line.endswith(".jsonl") or
                    match.end() != len(line) or sid in parents or
                    not os.path.realpath(path).startswith(base + os.sep)):
                return ids
            parents[sid] = _rollout_parent(path, sid)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return ids
    roots = [sid for sid in ids if parents.get(sid) == ""]
    if len(roots) != 1:
        return ids
    verified = set(roots)
    for sid in ids:
        chain = set()
        while sid not in verified:
            if sid in chain or sid not in parents:
                return ids
            chain.add(sid)
            sid = parents[sid]
        verified.update(chain)
    return roots


def lsof_session_ids(pids: List[int], *, codex_identity: bool = False) -> List[str]:
    """Find session UUIDs held open by specific `agy` / `codex` PIDs (e.g. presence/*.lock or rollout-*.jsonl)."""
    pids = [p for p in pids if p > 1]
    if not pids:
        return []
    out: List[str] = []
    for i in range(0, len(pids), 32):
        chunk = pids[i:i + 32]
        try:
            txt = subprocess.run(
                ["lsof", "-Fn", "-p", ",".join(str(p) for p in chunk)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4,
            ).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            continue
        for u in LSOF_SESSION_RE.findall(txt):
            if u not in out:
                out.append(u)
    # Occupancy checks must keep every ID, including active subagents.
    if codex_identity and len(pids) == 1 and len(out) > 1:
        return _codex_roots(txt, out)
    return out


def process_argv(pid: int) -> List[str]:
    if sys.platform == "darwin":
        import ctypes
        # KERN_PROCARGS2 contains argc, the exec path, padding, then the NUL-delimited argv.
        mib = (ctypes.c_int * 3)(1, 49, pid)
        buffer = ctypes.create_string_buffer(os.sysconf("SC_ARG_MAX"))
        size = ctypes.c_size_t(len(buffer))
        if ctypes.CDLL(None).sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) != 0:
            return []
        data = buffer.raw[:size.value]
        argc = int.from_bytes(data[:4], sys.byteorder)
        end = data.find(b"\0", 4)
        if end < 0 or argc < 1:
            return []
        argv = data[end + 1:].lstrip(b"\0").split(b"\0", argc)[:argc]
    elif sys.platform.startswith("linux"):
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                argv = f.read().split(b"\0")
        except OSError:
            return []
    else:
        return []
    return [os.fsdecode(arg) for arg in argv]


def _cli_kind(executable: str) -> str:
    name = os.path.basename(executable)
    if "/claude/versions/" in executable or executable.endswith("/@anthropic-ai/claude-code/cli.js"):
        return "claude"
    return {"claude": "claude", "codex": "codex", "agy": "agy",
            "codex-bin": "codex", "agy-bin": "agy", "claude-bin": "claude"}.get(name, "")


def occupied_session_ids() -> Set[str]:
    """IDs owned by actual CLI processes. A tmux server can retain a complete stale launch command."""
    table = subprocess.check_output(["ps", "-U", str(os.getuid()), "-o", "pid=,stat=,comm="], timeout=10)
    ids: Set[str] = set()
    file_pids: List[int] = []
    for line in table.decode("utf-8", "replace").splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) != 3 or not fields[0].isdigit() or fields[1].startswith("Z"):
            continue
        pid, executable = int(fields[0]), fields[2]
        if sys.platform.startswith("linux"):
            try:
                executable = os.readlink("/proc/%d/exe" % pid)
            except OSError:
                pass
        kind = _cli_kind(executable)
        interpreter = os.path.basename(executable).lower()
        if not kind and not (interpreter.startswith("python") or interpreter in ("node", "nodejs", "bun")):
            continue
        argv = process_argv(pid)
        if not kind and len(argv) >= 2:
            kind = _cli_kind(argv[1])
            argv = argv[1:]
        if not kind or (kind == "codex" and any(a in ("app-server", "exec-server", "mcp-server") for a in argv[1:])):
            continue
        flags = {"claude": {"-r", "--resume", "--session-id"}, "codex": {"resume"},
                 "agy": {"--conversation"}}[kind]
        for i, arg in enumerate(argv[1:], 1):
            flag, sep, value = arg.partition("=")
            if flag in flags:
                sid = value if sep else (argv[i + 1] if i + 1 < len(argv) else "")
                if UUID_RE.fullmatch(sid):
                    ids.add(sid)
        if kind == "claude":
            try:
                with open(os.path.expanduser("~/.claude/sessions/%d.json" % pid), encoding="utf-8") as f:
                    record = json.load(f)
                if isinstance(record, dict) and record.get("pid") == pid and isinstance(record.get("sessionId"), str):
                    ids.add(record["sessionId"])
            except (OSError, ValueError):
                pass
        else:
            file_pids.append(pid)
    ids.update(lsof_session_ids(file_pids))
    return ids


if __name__ == "__main__":
    print("\n".join(sorted(occupied_session_ids())))
