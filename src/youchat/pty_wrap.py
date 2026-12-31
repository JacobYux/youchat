"""Transparent PTY wrapper for interactive `agy` and `codex` TUI sessions.

While the user has an `agy` or `codex` window open in Ghostty/Terminal, neither CLI natively
supports Claude Code's MCP channel push when sitting idle at the `>` prompt. This wrapper passes
all terminal I/O and window-resize signals through untouched, watches the youchat hub in a
background thread, and — when unread messages arrive and both the user and the agent session are
idle — injects a single-line wake prompt + Enter directly into the PTY master.
"""
from __future__ import annotations

import errno
import fcntl
import glob
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
from typing import Any, Dict, List, Optional, Tuple

from youchat.common import HubClient, HubError
from youchat.protocol import WAKE_REMINDER
from youchat.runner import codex_install, EXTRA_PATH, VERSIONED_INSTALLS, _agy_transcript_incomplete, newest_runnable
from youchat.sessions import HOME, SESSION_ARG_RE, claude_running, codex_resume_ids, process_session_ids

HEAVY_KINDS = {"task", "handoff", "review_request", "review"}
NON_INTERACTIVE_AGY = {"-p", "--print", "mcp", "--help", "-h", "--version", "-v"}
NON_INTERACTIVE_CLAUDE_SUB = {
    "accept-program", "agents", "attach", "auth", "auto-mode", "config", "doctor", "gateway",
    "import", "install", "kill", "logs", "mcp", "plugin", "plugins", "purge", "respawn", "rm",
    "setup-token", "stop", "ultrareview", "update", "upgrade",
}
NON_INTERACTIVE_CODEX_SUB = {"exec", "e", "mcp", "login", "logout", "completion", "help", "review", "cloud"}
NON_INTERACTIVE_FLAGS = {"--help", "-h", "--version", "-V"}


def _is_youchat_wrapper(path: str) -> bool:
    try:
        if os.path.isfile(path) and os.path.getsize(path) < 512:
            with open(path, "rb") as f:
                return b"youchat-pty-wrapper" in f.read(512)
    except OSError:
        pass
    return False


def _real_which(exe: str) -> str:
    if os.path.sep in exe and not _is_youchat_wrapper(exe):
        return exe
    base = os.path.basename(exe)
    parts = os.environ.get("PATH", "").split(os.pathsep)
    for d in parts + [p for p in EXTRA_PATH if p not in parts]:
        for name in (base, base + "-bin"):
            cand = os.path.join(d, name)
            if os.path.isfile(cand) and os.access(cand, os.X_OK) and not _is_youchat_wrapper(cand):
                return codex_install(cand) if base == "codex" else cand
    if base in VERSIONED_INSTALLS:
        found = newest_runnable(VERSIONED_INSTALLS[base])
        if found:
            return codex_install(found) if base == "codex" else found
    return shutil.which(exe) or exe


def _cli_kind(exe: str) -> str:
    low = exe.lower()
    base = os.path.basename(low)
    if "codex" in base or "/codex/" in low:
        return "codex"
    if "agy" in base or "antigravity" in base or "/antigravity" in low:
        return "antigravity"
    if "claude" in base or "/claude/" in low:
        return "claude"
    return "agent"


def should_wrap(cli_kind: str, args: List[str]) -> bool:
    if os.environ.get("YOUCHAT_IN_PTY") == "1" or os.environ.get("YOUCHAT_PTY") == "0":
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    if cli_kind == "antigravity":
        return not any(a in NON_INTERACTIVE_AGY or a.startswith("--output-format") for a in args)
    if cli_kind == "claude":
        if any(a in NON_INTERACTIVE_AGY or a.startswith("--output-format") for a in args):
            return False
        first_pos = next((a for a in args if not a.startswith("-")), "")
        return first_pos not in NON_INTERACTIVE_CLAUDE_SUB
    if cli_kind == "codex":
        if any(a in NON_INTERACTIVE_FLAGS for a in args):
            return False
        first_pos = next((a for a in args if not a.startswith("-")), "")
        return first_pos not in NON_INTERACTIVE_CODEX_SUB
    return False


def _codex_rollout_path(sid: str) -> Optional[str]:
    if not sid:
        return None
    matches = glob.glob(os.path.join(HOME, ".codex", "sessions", "*", "*", "*", "rollout-*%s.jsonl" % sid))
    return max(matches, key=os.path.getmtime) if matches else None


def _claude_session_path(sid: str) -> Optional[str]:
    if not sid:
        return None
    matches = glob.glob(os.path.join(HOME, ".claude", "projects", "*", "%s.jsonl" % sid))
    return max(matches, key=os.path.getmtime) if matches else None


def _tail_lines(path: str, n: int = 20) -> List[str]:
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 65536))
        return f.read().decode("utf-8", errors="replace").splitlines()[-n:]


# Terminal output that changes nothing readable: OSC / DCS strings, CSI and other escapes, control characters, blanks.
_INVISIBLE_RE = re.compile(rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P_^X][^\x1b]*\x1b\\|\x1b\[[0-?]*[ -/]*[@-~]"
                           rb"|\x1b[ -/]*[0-~]|[\x00-\x20\x7f]")
CHANNEL_GRACE = 20.0  # s Claude's channel gets to deliver before the same messages are typed into the window
AGY_STOPPED_AFTER = 15.0  # s without any visible change before a turn that ended in an error counts as over


def has_visible_text(out: bytes) -> bool:
    return bool(_INVISIBLE_RE.sub(b"", out))


def is_session_idle(cli_kind: str, sid: str, still: float = 0.0) -> bool:
    """True when the agent's on-disk session log shows no turn is currently in flight.
    still: seconds since the terminal last showed a visible change, if the caller knows."""
    if not sid:
        return True
    now = time.time()
    if cli_kind == "antigravity":
        path = os.path.join(HOME, ".gemini", "antigravity-cli", "brain", sid,
                            ".system_generated", "logs", "transcript.jsonl")
        if not os.path.isfile(path):
            return True
        try:
            if now - os.path.getmtime(path) < 2.0:
                return False
        except OSError:
            return True
        end = _agy_transcript_incomplete(sid) or ""
        if end == "OK":
            return True
        # An interrupted turn (Esc, a closed window, a dead connection) leaves an error as its last step, but so does
        # one that agy is about to retry. Only the retrying one keeps its spinner moving. A turn that ends in pending
        # tool calls stays busy: its still screen may be a permission question that Enter would answer.
        failed = "ERROR_MESSAGE" in end or end.endswith(("(ERROR)", "(CANCELED)", "(CANCELLED)"))
        return failed and still >= AGY_STOPPED_AFTER and now - os.path.getmtime(path) >= AGY_STOPPED_AFTER
    if cli_kind == "codex":
        path = _codex_rollout_path(sid)
        if not path:
            return True
        try:
            if now - os.path.getmtime(path) < 2.0:
                return False
            lines = _tail_lines(path, 20)
        except OSError:
            return True
        for line in reversed(lines):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "event_msg":
                ev = (d.get("payload") or {}).get("type") or ""
                if ev in ("task_complete", "turn_aborted", "error"):
                    return True
                if ev in ("task_started", "agent_reasoning", "exec_command_begin", "mcp_tool_call_begin"):
                    return False
        return True
    if cli_kind == "claude":
        path = _claude_session_path(sid)
        if not path:
            return True
        try:
            mtime = os.path.getmtime(path)
            if now - mtime < 10.0:
                return False
            lines = _tail_lines(path, 20)
        except OSError:
            return True
        for line in reversed(lines):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            tp = d.get("type")
            if tp == "system" and d.get("subtype") == "turn_duration":
                return True
            if tp == "assistant":
                sr = (d.get("message") or {}).get("stop_reason")
                if sr == "end_turn":
                    return True
                if sr == "tool_use" and now - mtime < 180.0:
                    return False
            if tp in ("api-request", "api-request-blob") and now - mtime < 180.0:
                return False
            if tp == "user":
                c = str((d.get("message") or {}).get("content") or "")
                if "<local-command-" in c or "<command-name>" in c:
                    continue
                if now - mtime < 180.0:
                    return False
        return True
    return True


def _session_mtime(cli_kind: str, sid: str) -> float:
    if not sid:
        return 0.0
    if cli_kind == "antigravity":
        p = os.path.join(HOME, ".gemini", "antigravity-cli", "brain", sid,
                         ".system_generated", "logs", "transcript.jsonl")
    elif cli_kind == "claude":
        p = _claude_session_path(sid) or ""
    else:
        p = _codex_rollout_path(sid) or ""
    try:
        return os.path.getmtime(p) if p and os.path.isfile(p) else 0.0
    except OSError:
        return 0.0


def wake_line(agent: str, count: int, senders: str = "", boost: bool = False) -> str:
    """The wake prompt typed into an open session. One line: a newline would submit it early."""
    return ("%s[youchat] 你（%s）有 %d 条新消息%s。"
            "请先调用 check_inbox 读取全部未读消息，然后按你的职责和小组章程处理。%s"
            % ("/boost " if boost else "", agent, count, "（来自 %s）" % senders if senders else "", WAKE_REMINDER))


def _is_mouse_or_focus(data: bytes) -> bool:
    return data.startswith((b"\x1b[<", b"\x1b[M", b"\x1b[I", b"\x1b[O"))


def _copy_winsize(src_fd: int, dst_fd: int) -> None:
    try:
        ws = fcntl.ioctl(src_fd, termios.TIOCGWINSZ, b"\x00" * 8)
        fcntl.ioctl(dst_fd, termios.TIOCSWINSZ, ws)
    except OSError:
        pass


def _resolve_identity(hub: HubClient, pid: int, cli_kind: str, args: List[str]) -> Tuple[str, str, bool]:
    if cli_kind == "codex":
        argument_ids = codex_resume_ids(args)
    else:
        argument_ids = SESSION_ARG_RE.findall(" ".join(args))
    registry_id = claude_running().get(pid, "") if cli_kind == "claude" else ""
    sids = process_session_ids(pid, argument_ids, registry_id, codex=cli_kind == "codex")
    if len(sids) > 1:
        return "", "", False
    sid = next(iter(sids), "")
    agent = os.environ.get("YOUCHAT_NAME") or ""
    boost = False
    try:
        if sid:
            who = hub.call("whois_session", {"session_ids": [sid]}, timeout=5)
            owner = who.get("agent")
            if agent and who.get("team") and owner != agent:
                return "", "", False
            agent = agent or owner or ""
        if agent:
            for t in hub.call("teams", timeout=5):
                for m in t.get("members") or []:
                    if m.get("agent") == agent:
                        if m.get("session_id") and sid != m["session_id"]:
                            return "", "", False
                        elif sid and not m.get("session_id"):
                            hub.call("bind_session", {"agent": agent, "session_id": sid}, timeout=5)
                        opts = m.get("options") or {}
                        if opts.get("boost", cli_kind == "antigravity"):
                            boost = True
    except HubError:
        return "", "", False
    return agent, sid, boost


def _watcher_loop(master_fd: int, proc: subprocess.Popen, cli_kind: str,
                  args: List[str], state: Dict[str, Any]) -> None:
    hub = HubClient()
    watcher = HubClient()
    watching = ("", "")
    last_seq = 0
    last_inject = 0.0
    first_seen: Dict[str, float] = {}
    started_at = state.get("started_at") or time.time()

    while proc.poll() is None and not state["stop"]:
        agent, sid, boost = _resolve_identity(hub, proc.pid, cli_kind, args)
        if (agent, sid) != watching:
            watcher.close()
            last_seq = 0
            watching = (agent, sid)
        if not agent:
            time.sleep(2.0)
            continue
        try:
            msgs = watcher.call("watch", {"agent": agent, "after_seq": last_seq,
                                          "timeout": 10, "pty": True}, timeout=20)
        except HubError:
            time.sleep(3.0)
            continue
        if not msgs:
            continue
        if max(int(m["seq"]) for m in msgs) < last_seq:
            last_seq = 0

        now = time.time()
        if cli_kind == "claude":
            # The channel has already pushed these. Typing them as well costs a second turn, so the typed line is
            # only the fallback for messages the channel left unread.
            first_seen = {m["id"]: first_seen.get(m["id"], now) for m in msgs}
            msgs = [m for m in msgs if now - first_seen[m["id"]] >= CHANNEL_GRACE]
            if not msgs:
                time.sleep(0.8)
                continue
        if state["line_dirty"] and now - state["last_key"] > 45.0:
            state["line_dirty"] = False
        min_boot = 9.0 if cli_kind == "antigravity" else (6.0 if cli_kind == "claude" else 3.5)
        tui_ready = bool(state.get("tui_ready")) or (now - started_at >= min_boot)
        user_idle = (now - state["last_key"] >= 3.0) and not state["line_dirty"]
        out_idle = (now - state["last_out"] >= 1.2)
        cooldown_ok = (now - last_inject >= 25.0)
        if not (tui_ready and user_idle and out_idle and cooldown_ok
                and is_session_idle(cli_kind, sid, still=now - state.get("last_visible", now))):
            time.sleep(0.8)
            continue

        if proc.poll() is not None or state["stop"]:
            break

        # The child may have switched sessions while we waited for its terminal to become idle.
        current_agent, current_sid, boost = _resolve_identity(hub, proc.pid, cli_kind, args)
        if (current_agent, current_sid) != watching:
            continue

        # Claim atomically across terminals and reconnects; a lost reply must not burn a second turn.
        try:
            still_unread = watcher.call("pty_claim", {"agent": agent, "session_id": sid,
                                                       "ids": [m["id"] for m in msgs]}, timeout=5)
        except HubError:
            time.sleep(3.0)
            continue
        last_seq = max(int(m["seq"]) for m in msgs)
        if not still_unread:
            continue
        heavy = any(m.get("kind") in HEAVY_KINDS for m in still_unread)
        senders = ", ".join(sorted({m.get("sender") or "?" for m in still_unread}))
        prompt = wake_line(agent, len(still_unread), senders, boost=cli_kind == "antigravity" and boost and heavy)
        before_mtime = _session_mtime(cli_kind, sid)
        try:
            os.write(master_fd, prompt.encode("utf-8"))
            time.sleep(0.15)
            os.write(master_fd, b"\r")
            last_inject = time.time()
            last_seq = max(last_seq, max(int(m["seq"]) for m in still_unread))
            # If a slash-command popup (e.g. /boost) absorbed the first Enter without submitting, press Enter once more
            time.sleep(1.2)
            if (proc.poll() is None and not state["stop"] and _session_mtime(cli_kind, sid) <= before_mtime
                    and is_session_idle(cli_kind, sid)
                    and _resolve_identity(hub, proc.pid, cli_kind, args)[:2] == watching):
                os.write(master_fd, b"\r")
        except OSError:
            break


def unidentified_member_hint(cli_kind: str, args: List[str], hub: Optional[HubClient] = None) -> str:
    """A member window (`youchat open` sets YOUCHAT_NAME) whose Codex / Antigravity CLI was started without the
    member's session id, e.g. `codex --yolo` and then picking the conversation from the list. Their sessions
    are held by a shared daemon, so this wrapper cannot tell which conversation the window shows and never
    delivers youchat messages there. Returns the warning to show, or "" when the start is fine."""
    name = os.environ.get("YOUCHAT_NAME") or ""
    if not name or cli_kind not in ("codex", "antigravity"):
        return ""
    ids = codex_resume_ids(args) if cli_kind == "codex" else SESSION_ARG_RE.findall(" ".join(args))
    if ids:
        return ""
    client = hub or HubClient()
    try:
        teams = client.call("teams", timeout=5)
    except HubError:
        return ""
    finally:
        if hub is None:
            client.close()
    member = next((m for t in teams for m in t.get("members") or [] if m.get("agent") == name), None)
    sid = (member or {}).get("session_id") or ""
    if not sid:  # a member without a session yet: a fresh start is how it gets one
        return ""
    team = next(t["name"] for t in teams if member in (t.get("members") or []))
    resume = "codex resume %s" % sid if cli_kind == "codex" else "agy --conversation %s" % sid
    return ("[youchat] 这个窗口属于 %s，但这次启动没有带它的会话 ID（比如 `codex --yolo` 后在列表里挑对话）。\n"
            "[youchat] youchat 认不出这个窗口是哪个对话，新消息不会推送到这里，消息会一直堆着。\n"
            "[youchat] 请退出后运行 `youchat open %s`，或在这里用 `%s` 启动。\n" % (name, team, resume))


def codex_member_args(args: List[str], env: Dict[str, str]) -> List[str]:
    """A shared app-server cannot safely inherit a single member's MCP identity."""
    if sys.platform != "darwin" or any(a == "--remote" or a.startswith("--remote=") for a in args):
        return args
    ids = codex_resume_ids(args)
    if len(ids) == 1:
        hub = HubClient()
        try:
            owner = hub.call("whois_session", {"session_ids": ids}, timeout=3)
        except HubError:
            owner = {}
        finally:
            hub.close()
        if owner.get("team") and owner.get("agent"):
            if env.get("YOUCHAT_NAME") and env["YOUCHAT_NAME"] != owner["agent"]:
                raise SystemExit("youchat: conflicting Codex session owner; check the team binding")
            env["YOUCHAT_NAME"] = owner["agent"]
    if env.get("YOUCHAT_NAME") and "--no-daemon" not in args:
        return ["--no-daemon"] + args
    return args


def run_pty(argv: List[str]) -> int:
    if not argv:
        raise SystemExit("usage: youchat pty <agy|codex|claude> [args...]")
    exe = _real_which(argv[0])
    args = list(argv[1:])
    cli_kind = _cli_kind(exe)
    if not should_wrap(cli_kind, args):
        os.execvp(exe, [exe] + args)
    hint = unidentified_member_hint(cli_kind, args)
    if hint:
        sys.stderr.write(hint)
        sys.stderr.flush()
        time.sleep(6)  # the TUI clears the screen when it starts
    if cli_kind == "claude" and "--dangerously-load-development-channels" not in args:
        args = ["--dangerously-load-development-channels", "server:youchat"] + args

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    orig_termios = termios.tcgetattr(stdin_fd)
    env = dict(os.environ, YOUCHAT_IN_PTY="1")
    if cli_kind == "codex":
        args = codex_member_args(args, env)
    master_fd, slave_fd = pty.openpty()
    _copy_winsize(stdin_fd, master_fd)
    proc = subprocess.Popen([exe] + args, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                            env=env, close_fds=True)
    os.close(slave_fd)

    def _on_sigwinch(_sig: int, _frame: Any) -> None:
        _copy_winsize(stdin_fd, master_fd)
        try:
            proc.send_signal(signal.SIGWINCH)
        except OSError:
            pass

    old_winch = signal.signal(signal.SIGWINCH, _on_sigwinch)
    state: Dict[str, Any] = {
        "started_at": time.time(),
        "last_key": 0.0,
        "last_out": time.time(),
        "last_visible": time.time(),
        "line_dirty": False,
        "tui_ready": False,
        "stop": False,
    }
    t = threading.Thread(target=_watcher_loop, args=(master_fd, proc, cli_kind, args, state), daemon=True)
    t.start()

    try:
        tty.setraw(stdin_fd)
        while True:
            try:
                rlist, _, _ = select.select([stdin_fd, master_fd], [], [], 1.0)
            except select.error as e:
                if e.args and e.args[0] == errno.EINTR:
                    continue
                break
            if stdin_fd in rlist:
                try:
                    data = os.read(stdin_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                if not _is_mouse_or_focus(data):
                    state["last_key"] = time.time()
                    if any(b in data for b in (b"\r", b"\n", b"\x03", b"\x15")):
                        state["line_dirty"] = False
                    elif not data.startswith(b"\x1b"):
                        state["line_dirty"] = True
                try:
                    os.write(master_fd, data)
                except OSError:
                    break
            if master_fd in rlist:
                try:
                    out = os.read(master_fd, 16384)
                except OSError:
                    break
                if not out:
                    break
                if b"Quota:" in out and b"sync /usage" not in out and b"Idle" in out:
                    state["tui_ready"] = True
                is_tip_only = (b"\xf0\x9f\x92\xa1" in out and len(out) < 220
                               and b"Working" not in out and b"Generating" not in out)
                if not is_tip_only:
                    state["last_out"] = time.time()
                    if has_visible_text(out):
                        state["last_visible"] = time.time()
                try:
                    os.write(stdout_fd, out)
                except OSError:
                    break
            if proc.poll() is not None and not rlist:
                break
    finally:
        state["stop"] = True
        try:
            termios.tcsetattr(stdin_fd, termios.TCSAFLUSH, orig_termios)
        except termios.error:
            pass
        signal.signal(signal.SIGWINCH, old_winch)
        try:
            os.close(master_fd)
        except OSError:
            pass

    return proc.wait()
