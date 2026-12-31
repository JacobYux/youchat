"""youchat hub: asyncio Unix-socket server + SQLite message store.

Security model: listens ONLY on a Unix socket inside a 0700 directory, socket mode 0600,
and additionally verifies the peer UID (same user or root). No TCP listener at all.
Remote machines reach it through `ssh -L local.sock:remote.sock`, in which case the peer
is the user's own sshd process, so the UID check still passes.
"""
from __future__ import annotations

import asyncio
import difflib
import json
import os
import re
import signal
import socket
import sqlite3
import struct
import sys
import time
import uuid
from typing import Any, Dict, List, Optional, Set

from youchat.common import ensure_home, ensure_sock_dir, home_dir, sock_path
from youchat.protocol import WAKE_REMINDER

NAME_RE = re.compile(r"^[A-Za-z0-9_.@:+-]{1,64}$")
AUTO_NAME_RE = re.compile(r"^[a-z]+@[A-Za-z0-9_.-]+-[0-9a-f]{4}$")
MAX_BODY = 256 * 1024
MAX_WAIT = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    name        TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    host        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    last_seen   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    id         TEXT UNIQUE NOT NULL,
    thread_id  TEXT NOT NULL,
    sender     TEXT NOT NULL,
    recipient  TEXT NOT NULL,      -- as addressed: an agent name, a comma list, or '*'
    cc         TEXT NOT NULL DEFAULT '',
    body       TEXT NOT NULL,
    hop        INTEGER NOT NULL,   -- position in thread
    created_at REAL NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'chat'
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, seq);
CREATE TABLE IF NOT EXISTS deliveries (
    message_id TEXT NOT NULL,
    recipient  TEXT NOT NULL,
    read_at    REAL,
    held       INTEGER NOT NULL DEFAULT 0,  -- 1 = stored without waking (cc, quiet, wake policy, or loop guard)
    cc         INTEGER NOT NULL DEFAULT 0,  -- 1 = silent copy / FYI (digest in check_inbox unless include_cc=true)
    wake_after REAL NOT NULL DEFAULT 0,     -- epoch timestamp before which wake is deferred (min_wake_interval)
    PRIMARY KEY (message_id, recipient)
);
CREATE INDEX IF NOT EXISTS deliveries_unread ON deliveries(recipient, read_at);
CREATE TABLE IF NOT EXISTS pty_notices (
    recipient TEXT NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY (recipient, message_id)
);
CREATE TABLE IF NOT EXISTS teams (
    name       TEXT PRIMARY KEY,
    charter    TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'active',   -- active | paused
    created_by TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
    team       TEXT NOT NULL,
    agent      TEXT NOT NULL,
    role       TEXT NOT NULL DEFAULT '',
    host       TEXT NOT NULL DEFAULT '',
    cli        TEXT NOT NULL DEFAULT '',        -- claude | codex | antigravity | human
    session_id TEXT NOT NULL DEFAULT '',        -- existing session to resume ('' = unknown / new)
    cwd        TEXT NOT NULL DEFAULT '',
    model      TEXT NOT NULL DEFAULT '',
    effort     TEXT NOT NULL DEFAULT '',
    options    TEXT NOT NULL DEFAULT '{}',      -- JSON: ultra / boost / permission_mode ...
    joined_at  REAL NOT NULL,
    PRIMARY KEY (team, agent)
);
CREATE TABLE IF NOT EXISTS wakes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    agent       TEXT NOT NULL,
    team        TEXT NOT NULL,
    host        TEXT NOT NULL,
    started_at  REAL NOT NULL,
    finished_at REAL,
    exit_code   INTEGER,
    note        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS wakes_team ON wakes(team, started_at);
CREATE TABLE IF NOT EXISTS wake_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    agent     TEXT NOT NULL,
    team      TEXT NOT NULL DEFAULT '',
    source    TEXT NOT NULL,   -- pty | agy_stop | channel | runner
    msg_count INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS wake_events_ts ON wake_events(ts);
CREATE INDEX IF NOT EXISTS wake_events_team ON wake_events(team, ts);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

MESSAGE_KINDS = ("chat", "status", "task", "handoff", "question", "result", "review_request", "review", "ask_human")
SILENT_KINDS = {"status"}  # hard-enforced non-waking breadcrumbs (stored quietly, never wakes agents)
MEMBER_FIELDS = ("role", "host", "cli", "session_id", "cwd", "model", "effort")
TEAM_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
WAKEABLE_CLIS = ("claude", "codex", "antigravity")
WAKE_COOLDOWN = float(os.environ.get("YOUCHAT_WAKE_COOLDOWN", "20"))       # s between wakes of one agent
WAKE_BUDGET = int(os.environ.get("YOUCHAT_WAKE_BUDGET", "30"))             # wakes per team per hour
WAKE_ALERT_TEAM = int(os.environ.get("YOUCHAT_WAKE_ALERT_TEAM", "60"))     # real wakes/team/hr alert threshold (0=off)
WAKE_ALERT_AGENT = int(os.environ.get("YOUCHAT_WAKE_ALERT_AGENT", "25"))   # real wakes/agent/hr alert threshold (0=off)
WAKE_ALERT_COOLDOWN = float(os.environ.get("YOUCHAT_WAKE_ALERT_COOLDOWN", "3600"))
IMMEDIATE_KINDS = {"ask_human", "question"}
REVIEW_BURST_COUNT = 3
REVIEW_BURST_WINDOW = 900.0
WAKE_LEASE = float(os.environ.get("YOUCHAT_WAKE_LEASE", str(3 * 3600)))   # max runtime of one wake
NOPROGRESS_LIMIT = 3                                                       # wakes that read nothing
# A wake that finds the session open in a window youchat cannot deliver to ("busy") is retried after 1, 2, 4,
# 8 then 15 minutes, not every 80 s: each retry may pop a desktop notice, and the moment that window closes the
# runner grabs the session in the background, which locks it against the user reopening it.
BUSY_BACKOFF_FIRST = 60.0
BUSY_BACKOFF_MAX = float(os.environ.get("YOUCHAT_BUSY_BACKOFF_MAX", "900"))
HUMAN = "human"
HEAVY_KINDS = {"task", "handoff", "review_request", "review"}  # wakes that deserve boost / ultra modes
# Loop guard: two agents acknowledging each other's acknowledgements would otherwise wake each other forever.
# Once a pair has exchanged LOOP_RUN short messages in one thread within LOOP_WINDOW, a further short message that
# nearly repeats what its sender just said is stored without waking the recipient. Kinds that ask for something
# (task, question, review...) always get through.
LOOP_RUN = 6
LOOP_WINDOW = 900.0
LOOP_MAX_CHARS = 200
LOOP_SIMILARITY = 0.6
LOOP_KINDS = {"chat", "result", "handoff"}
MSG_ID_RE = re.compile(r"\bm-[0-9a-f]{10}\b")


def _migrate(db: sqlite3.Connection) -> None:
    cols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
    if "kind" not in cols:
        db.execute("ALTER TABLE messages ADD COLUMN kind TEXT NOT NULL DEFAULT 'chat'")
    if "cc" not in cols:
        db.execute("ALTER TABLE messages ADD COLUMN cc TEXT NOT NULL DEFAULT ''")
    cols = {r[1] for r in db.execute("PRAGMA table_info(deliveries)")}
    if "held" not in cols:
        db.execute("ALTER TABLE deliveries ADD COLUMN held INTEGER NOT NULL DEFAULT 0")
    if "cc" not in cols:
        db.execute("ALTER TABLE deliveries ADD COLUMN cc INTEGER NOT NULL DEFAULT 0")
    if "wake_after" not in cols:
        db.execute("ALTER TABLE deliveries ADD COLUMN wake_after REAL NOT NULL DEFAULT 0")


def log(*a: Any) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, file=sys.stderr, flush=True)


def peer_uid(sock: Any) -> Optional[int]:
    """Best-effort peer UID of a connected Unix socket (Linux SO_PEERCRED, macOS LOCAL_PEERCRED)."""
    try:
        if hasattr(socket, "SO_PEERCRED"):
            raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.unpack("3i", raw)[1]
        if sys.platform == "darwin":
            raw = sock.getsockopt(0, 0x001, 256)  # SOL_LOCAL, LOCAL_PEERCRED -> struct xucred
            return struct.unpack_from("=II", raw)[1]
    except (OSError, struct.error):
        pass
    return None


class Conn:
    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer
        self.name: Optional[str] = None
        self.kind: str = ""
        self.watching: Optional[str] = None
        self.stale_seq: Optional[int] = None
        self.stale_hwm: int = 0


CLI_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "antigravity": {"model": "gemini-4-argon-high", "effort": "high",
                    "options": {"boost": True, "permission_mode": "bypass"}},
    "codex": {"model": "gpt-6.1-sol", "effort": "xhigh", "options": {"permission_mode": "bypass"}},
    "claude": {"model": "claude-opus-5-5", "effort": "high", "options": {"permission_mode": "bypass"}},
}


class Hub:
    def __init__(self, db_path: str):
        self.db = sqlite3.connect(db_path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        # No WAL: WAL needs shared memory and is unsafe on network filesystems (GPFS/NFS $HOME).
        self.db.executescript(SCHEMA)
        _migrate(self.db)
        # wakes left open by a previous hub process can no longer be tracked: close them out
        self.db.execute("UPDATE wakes SET finished_at=?, note='hub restarted' WHERE finished_at IS NULL",
                        (time.time(),))
        os.chmod(db_path, 0o600)
        # Global silence: while set, nothing is pushed to or wakes any agent. Kept in the database so that a hub
        # restart cannot lift it. Messages are stored as usual and go out once it is lifted.
        row = self.db.execute("SELECT value FROM settings WHERE key='frozen'").fetchone()
        self.frozen: Optional[Dict[str, Any]] = json.loads(row[0]) if row else None
        self.online: Dict[str, Set[Conn]] = {}
        self.session_owner: Dict[str, str] = {}      # session_id -> agent name (including non-team agents)
        self.waiters: Dict[str, Set["asyncio.Future[None]"]] = {}
        self.last_watch: Dict[str, float] = {}
        self.watch_conns: Dict[str, Set[Conn]] = {}  # agent -> open connections that watch it (live push)
        # wake scheduling (phase 2b)
        self.runner_waiters: Set["asyncio.Future[None]"] = set()
        self.leases: Dict[str, Dict[str, Any]] = {}   # agent -> {expires, wake_id, unread, host}
        self.last_wake: Dict[str, float] = {}        # agent -> when its last wake finished
        self.noprogress: Dict[str, int] = {}         # agent -> consecutive wakes that consumed nothing
        self.busy_streak: Dict[str, int] = {}        # agent -> consecutive wakes that found its session busy
        self.human_cursor: Dict[str, int] = {}       # runner name -> last message seq notified
        self.next_due = float("inf")                  # earliest time a cooling-down agent becomes wakeable
        self.last_real_wake: Dict[str, float] = {
            r[0]: float(r[1]) for r in self.db.execute("SELECT agent, MAX(ts) FROM wake_events GROUP BY agent")
        }
        self.alert_sent: Dict[Any, float] = {}        # (scope, name) -> last high-rate alert timestamp
        self._defer_timers: Dict[str, Any] = {}       # agent -> asyncio.TimerHandle for wake_after

    # -- connection loop -----------------------------------------------------------
    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        uid = peer_uid(writer.get_extra_info("socket"))
        if uid is not None and uid not in (os.getuid(), 0):
            log("rejected connection from uid", uid)
            writer.close()
            return
        conn = Conn(writer)
        tasks: Set["asyncio.Task[None]"] = set()
        try:
            while True:
                try:
                    line = await reader.readline()
                except (ConnectionError, ValueError):
                    break
                if not line:
                    break
                t = asyncio.ensure_future(self._dispatch(conn, line))
                tasks.add(t)
                t.add_done_callback(tasks.discard)
        finally:
            for t in tasks:
                t.cancel()
            self._set_offline(conn)
            try:
                writer.close()
            except Exception:
                pass

    async def _dispatch(self, conn: Conn, line: bytes) -> None:
        rid = None
        try:
            req = json.loads(line)
            rid = req.get("id")
            op = req.get("op", "")
            fn = getattr(self, "op_" + op, None)
            if fn is None:
                raise ValueError("unknown op %r" % op)
            args = req.get("args") or {}
            result = fn(conn, **args)
            if asyncio.iscoroutine(result):
                result = await result
            resp: Dict[str, Any] = {"id": rid, "ok": True, "result": result}
        except asyncio.CancelledError:
            return
        except TypeError as e:
            resp = {"id": rid, "ok": False, "error": "bad arguments: %s" % e}
        except Exception as e:  # noqa: BLE001 - report every failure to the client
            resp = {"id": rid, "ok": False, "error": str(e)}
        if conn.name:
            # clients prompt the agent with this
            resp["unread"] = 0 if self.frozen else self._unread_count(conn.name, held=False)
        try:
            conn.writer.write((json.dumps(resp) + "\n").encode())
            await conn.writer.drain()
        except (ConnectionError, RuntimeError):
            pass

    def _set_offline(self, conn: Conn) -> None:
        if conn.watching:
            self.watch_conns.get(conn.watching, set()).discard(conn)
            self.last_watch.pop(conn.watching, None)
            self._poke_runners()
        if conn.name and conn.name in self.online:
            self.online[conn.name].discard(conn)
            if not self.online[conn.name]:
                del self.online[conn.name]
                log("offline:", conn.name)
                self._poke_runners()  # it may have unread messages that now need a wake

    # -- helpers -----------------------------------------------------------------------
    def _require(self, conn: Conn) -> str:
        if not conn.name:
            raise ValueError("not registered: call hello first")
        return conn.name

    def _unread_count(self, name: str, held: bool = True, now: Optional[float] = None) -> int:
        """Unread messages of `name`; held=False leaves out silent CC, muted, loop-held, and deferred rows."""
        if held:
            row = self.db.execute(
                "SELECT COUNT(*) FROM deliveries WHERE recipient=? AND read_at IS NULL", (name,)).fetchone()
        else:
            t = time.time() if now is None else now
            row = self.db.execute(
                "SELECT COUNT(*) FROM deliveries WHERE recipient=? AND read_at IS NULL AND held=0 AND wake_after<=?",
                (name, t)).fetchone()
        return int(row[0])

    def _earliest_wake_after(self, name: str, now: float) -> Optional[float]:
        row = self.db.execute(
            "SELECT MIN(wake_after) FROM deliveries WHERE recipient=? AND read_at IS NULL AND held=0 AND wake_after>?",
            (name, now)).fetchone()
        return float(row[0]) if (row and row[0] is not None) else None

    def _schedule_deferred_notify(self, name: str, when: float) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        old = self._defer_timers.get(name)
        if old is not None and not old.cancelled():
            old.cancel()
        delay = max(0.05, when - time.time() + 0.05)
        self._defer_timers[name] = loop.call_later(delay, self._notify, name)

    def _member_min_wake_interval(self, agent: str) -> float:
        rows = self.db.execute(
            "SELECT m.options FROM members m JOIN teams t ON t.name=m.team WHERE m.agent=? AND t.status='active'",
            (agent,)).fetchall()
        best = 0.0
        for r in rows:
            val = json.loads(r["options"] or "{}").get("min_wake_interval")
            if val:
                best = max(best, float(val))
        return best

    def _cc_unread_count(self, name: str) -> int:
        row = self.db.execute(
            "SELECT COUNT(*) FROM deliveries WHERE recipient=? AND read_at IS NULL AND cc=1", (name,)).fetchone()
        return int(row[0])

    def _agent_names(self) -> List[str]:
        return [r[0] for r in self.db.execute("SELECT name FROM agents ORDER BY name")]

    def _fetch_unread(self, name: str, limit: int, mark: bool, include_cc: bool = False) -> Dict[str, Any]:
        lim = max(1, min(int(limit), 200))
        if include_cc:
            rows = self.db.execute(
                """SELECT m.*, d.cc AS delivery_cc FROM deliveries d JOIN messages m ON m.id = d.message_id
                   WHERE d.recipient=? AND d.read_at IS NULL ORDER BY d.cc ASC, m.seq ASC LIMIT ?""",
                (name, lim)).fetchall()
            msgs = [dict(r) for r in rows]
            if mark and msgs:
                now = time.time()
                self.db.executemany("UPDATE deliveries SET read_at=? WHERE message_id=? AND recipient=?",
                                    [(now, m["id"], name) for m in msgs])
            return {"messages": msgs, "remaining": self._unread_count(name)}
        rows = self.db.execute(
            """SELECT m.*, d.cc AS delivery_cc FROM deliveries d JOIN messages m ON m.id = d.message_id
               WHERE d.recipient=? AND d.read_at IS NULL AND d.cc=0 ORDER BY m.seq LIMIT ?""",
            (name, lim)).fetchall()
        msgs = [dict(r) for r in rows]
        cc_rows = self.db.execute(
            """SELECT m.id, m.thread_id, m.sender, m.kind, m.body, m.created_at
               FROM deliveries d JOIN messages m ON m.id = d.message_id
               WHERE d.recipient=? AND d.read_at IS NULL AND d.cc=1 ORDER BY m.seq""",
            (name,)).fetchall()
        if mark and (msgs or cc_rows):
            now = time.time()
            ids = [(now, m["id"], name) for m in msgs] + [(now, r["id"], name) for r in cc_rows]
            self.db.executemany("UPDATE deliveries SET read_at=? WHERE message_id=? AND recipient=?", ids)
        rem = int(self.db.execute(
            "SELECT COUNT(*) FROM deliveries WHERE recipient=? AND read_at IS NULL AND cc=0", (name,)).fetchone()[0])
        out: Dict[str, Any] = {"messages": msgs, "remaining": rem}
        if cc_rows:
            out["cc_messages"] = [{
                "id": r["id"], "thread_id": r["thread_id"], "sender": r["sender"], "kind": r["kind"],
                "created_at": r["created_at"],
                "preview": ((r["body"] or "").strip().splitlines() or [""])[0][:100],
            } for r in cc_rows[-10:]]
            if len(cc_rows) > 10:
                out["cc_omitted"] = len(cc_rows) - 10
        return out

    def _notify(self, name: str) -> None:
        for fut in list(self.waiters.get(name, ())):
            if not fut.done():
                fut.set_result(None)
        self._poke_runners()

    def _poke_runners(self) -> None:
        for fut in list(self.runner_waiters):
            if not fut.done():
                fut.set_result(None)

    # -- ops -------------------------------------------------------------------------
    def op_ping(self, conn: Conn) -> Dict[str, Any]:
        return {"pong": True, "time": time.time()}

    def op_hello(self, conn: Conn, kind: str, host: str, name: Optional[str] = None,
                 description: Optional[str] = None, force: bool = False,
                 session_id: Optional[str] = None) -> Dict[str, Any]:
        kind = (kind or "agent").lower()
        if name:
            if not NAME_RE.match(name):
                raise ValueError("invalid name %r (allowed: letters, digits, _.@:+-; max 64)" % name)
        else:
            base = "%s@%s" % (kind, host)
            while True:
                name = "%s-%s" % (base, uuid.uuid4().hex[:4])
                if not self.db.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone():
                    break
        # Names are exclusive unless force=True (used when re-attaching/waking the same session).
        others = [c for c in self.online.get(name, ()) if c is not conn]
        if others and not (kind == "human" and all(c.kind == "human" for c in others)):
            if not force:
                raise ValueError("name %r is already in use by another live session. Pick another name, or "
                                 "close that session first (or register with force=true to take it over)." % name)
        now = time.time()
        # Portable upsert (no ON CONFLICT: old distro SQLite builds lack it).
        if self.db.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone():
            self.db.execute("UPDATE agents SET kind=?, host=?, last_seen=? WHERE name=?", (kind, host, now, name))
            if description:
                self.db.execute("UPDATE agents SET description=? WHERE name=?", (description, name))
        else:
            self.db.execute(
                "INSERT INTO agents(name, kind, host, description, created_at, last_seen) VALUES(?,?,?,?,?,?)",
                (name, kind, host, description or "", now, now))
        # Members added by a coordinator may lack host/cli/session_id: learn them from the session itself.
        self.db.execute("UPDATE members SET host=? WHERE agent=? AND host=''", (host, name))
        if kind in WAKEABLE_CLIS:
            self.db.execute("UPDATE members SET cli=? WHERE agent=? AND cli=''", (kind, name))
        if session_id:
            self._bind_session(name, session_id)
        conn.kind = kind
        if kind == "runner":  # a (re)started runner: jobs leased by its previous incarnation are gone
            for a, lease in list(self.leases.items()):
                if lease.get("runner") == name:
                    del self.leases[a]
                    self.db.execute("UPDATE wakes SET finished_at=?, note='runner restarted' "
                                    "WHERE id=? AND finished_at IS NULL", (now, lease["wake_id"]))
                    log("released stale wake lease of %s (runner %s restarted)" % (a, name))
        if conn.name != name:
            old = conn.name
            self._set_offline(conn)
            conn.name = name
            self.online.setdefault(name, set()).add(conn)
            log("online:", name)
            if old and AUTO_NAME_RE.match(old) and old not in self.online and not self.db.execute(
                    "SELECT 1 FROM messages WHERE sender=? UNION SELECT 1 FROM deliveries WHERE recipient=? "
                    "UNION SELECT 1 FROM members WHERE agent=?", (old, old, old)).fetchone():
                self.db.execute("DELETE FROM agents WHERE name=?", (old,))  # unused throwaway identity
        return {"name": name, "unread": self._unread_count(name, held=False), "teams": self._teams_of(name)}

    def op_agents(self, conn: Conn) -> List[Dict[str, Any]]:
        out = []
        for r in self.db.execute("SELECT * FROM agents ORDER BY last_seen DESC"):
            d = dict(r)
            d["online"] = d["name"] in self.online
            d["unread"] = self._unread_count(d["name"], held=False)
            d["unread_cc"] = self._cc_unread_count(d["name"])
            d["teams"] = [m["team"] for m in self.db.execute("SELECT team FROM members WHERE agent=?", (d["name"],))]
            out.append(d)
        return out

    def _ensure_human(self) -> None:
        if not self.db.execute("SELECT 1 FROM agents WHERE name=?", (HUMAN,)).fetchone():
            now = time.time()
            self.db.execute("INSERT INTO agents(name, kind, host, description, created_at, last_seen) "
                            "VALUES(?,?,?,?,?,?)", (HUMAN, "human", "", "the user", now, now))

    def _resolve_recipients(self, sender: str, targets: List[str]) -> List[str]:
        if HUMAN in targets:
            self._ensure_human()
        known = self._agent_names()
        recipients: List[str] = []
        for t in targets:
            if t == "*":
                recipients += [n for n in known if n != sender]
            elif t.startswith("team:"):
                team = t[5:]
                self._team_row(team)
                recipients += [r[0] for r in self.db.execute(
                    "SELECT agent FROM members WHERE team=? AND agent!=? ORDER BY joined_at", (team, sender))]
            elif t in known:
                recipients.append(t)
            else:
                raise ValueError("unknown recipient %r; known agents: %s; teams: %s" % (
                    t, ", ".join(known) or "(none)",
                    ", ".join("team:" + r[0] for r in self.db.execute("SELECT name FROM teams")) or "(none)"))
        recipients = list(dict.fromkeys(recipients))
        if not recipients:
            raise ValueError("no recipients (nobody else in that audience yet)")
        return recipients

    @staticmethod
    def _parse_targets(raw: Any) -> List[str]:
        if raw is None:
            return []
        items = raw if isinstance(raw, list) else [t.strip() for t in str(raw).split(",")]
        return [t for t in items if t]

    def _wake_policy_holds(self, sender: str, recipient: str, kind: str) -> bool:
        """True when recipient's active team member policy silences wakes for this message kind."""
        if recipient == HUMAN or sender == "youchat" or kind == "ask_human":
            return False
        if self.db.execute("SELECT 1 FROM agents WHERE name=? AND kind='human'", (sender,)).fetchone():
            return False
        rows = self.db.execute(
            "SELECT m.options FROM members m JOIN teams t ON t.name=m.team WHERE m.agent=? AND t.status='active'",
            (recipient,)).fetchall()
        if not rows:
            return False
        for r in rows:
            opts = json.loads(r["options"] or "{}")
            wk = [str(k).lower() for k in (opts.get("wake_kinds") or [])]
            mk = [str(k).lower() for k in (opts.get("mute_kinds") or [])]
            if not ((wk and kind not in wk) or (kind in mk)):
                return False
        return True

    def op_send(self, conn: Conn, to: Any = "", body: str = "", thread_id: Optional[str] = None,
                kind: str = "chat", cc: Any = None, quiet: bool = False) -> Dict[str, Any]:
        sender = self._require(conn)
        if not isinstance(body, str) or not body.strip():
            raise ValueError("body must be a non-empty string")
        if len(body.encode()) > MAX_BODY:
            raise ValueError("body too large (max %d bytes)" % MAX_BODY)
        kind = (kind or "chat").lower()
        if kind not in MESSAGE_KINDS:
            raise ValueError("invalid kind %r; use one of: %s" % (kind, ", ".join(MESSAGE_KINDS)))
        targets = self._parse_targets(to)
        cc_targets = self._parse_targets(cc)
        if not targets and not cc_targets:
            raise ValueError("specify at least one recipient in 'to' or 'cc'")
        return self._post(sender, targets, body, thread_id, kind, quiet=bool(quiet), cc_targets=cc_targets)

    def _is_ack_loop(self, sender: str, recipient: str, body: str, thread_id: str, kind: str, now: float) -> bool:
        def light(k: str, text: str) -> bool:
            return k in LOOP_KINDS and len(text) <= LOOP_MAX_CHARS

        if not light(kind, body):
            return False
        if self.db.execute("SELECT 1 FROM agents WHERE name=? AND kind='human'", (sender,)).fetchone():
            return False  # the user may repeat a short nudge as often as they like
        prev = self.db.execute(
            "SELECT m.sender, m.body, m.kind, m.created_at FROM messages m "
            "JOIN deliveries d ON d.message_id=m.id AND d.recipient=m.recipient WHERE m.thread_id=? AND d.held=0 "
            "AND ((m.sender=? AND m.recipient=?) OR (m.sender=? AND m.recipient=?)) ORDER BY m.seq DESC LIMIT ?",
            (thread_id, sender, recipient, recipient, sender, LOOP_RUN)).fetchall()
        if (len(prev) < LOOP_RUN or now - prev[-1]["created_at"] > LOOP_WINDOW
                or not all(light(m["kind"], m["body"]) for m in prev)):
            return False
        own = [MSG_ID_RE.sub("", m["body"]) for m in prev if m["sender"] == sender]
        if len(own) * 2 != LOOP_RUN:  # not a back-and-forth
            return False
        text = MSG_ID_RE.sub("", body)
        return any(difflib.SequenceMatcher(None, text, o, autojunk=False).ratio() >= LOOP_SIMILARITY for o in own)

    def _post(self, sender: str, targets: List[str], body: str, thread_id: Optional[str],
              kind: str, quiet: bool = False, cc_targets: Optional[List[str]] = None) -> Dict[str, Any]:
        cc_targets = cc_targets or []
        to_recips = self._resolve_recipients(sender, targets) if targets else []
        cc_recips = [r for r in (self._resolve_recipients(sender, cc_targets) if cc_targets else [])
                     if r not in to_recips]
        if not to_recips and not cc_recips:
            raise ValueError("no recipients (nobody else in that audience yet)")
        hop = 0
        if thread_id:
            row = self.db.execute("SELECT MAX(hop) FROM messages WHERE thread_id=?", (thread_id,)).fetchone()
            hop = 0 if row[0] is None else row[0] + 1
        else:
            thread_id = "t-" + uuid.uuid4().hex[:8]
        msg_id, now = "m-" + uuid.uuid4().hex[:10], time.time()
        silent_kind = kind in SILENT_KINDS
        loop_held, first_held = False, False
        if (not quiet and not silent_kind and len(to_recips) == 1 and targets == to_recips
                and not cc_recips and to_recips[0] != HUMAN):
            loop_held = self._is_ack_loop(sender, to_recips[0], body, thread_id, kind, now)
            first_held = loop_held and not self.db.execute(
                "SELECT 1 FROM deliveries d JOIN messages m ON m.id=d.message_id WHERE m.thread_id=? AND d.held=1 "
                "AND m.created_at>? AND m.sender IN (?,?) AND d.recipient IN (?,?) LIMIT 1",
                (thread_id, now - LOOP_WINDOW, sender, to_recips[0], sender, to_recips[0])).fetchone()
        is_human = (sender == HUMAN) or bool(
            self.db.execute("SELECT 1 FROM agents WHERE name=? AND kind='human'", (sender,)).fetchone())
        woken, muted, deferred, rows = [], [], {}, []
        for r in to_recips:
            if quiet or (silent_kind and r != HUMAN):
                rows.append((msg_id, r, 1, 0 if sender == "youchat" else 1, 0.0))
            elif loop_held:
                rows.append((msg_id, r, 1, 0, 0.0))
            elif self._wake_policy_holds(sender, r, kind):
                muted.append(r)
                rows.append((msg_id, r, 1, 1, 0.0))
            else:
                iv = 0.0 if (r == HUMAN or sender in ("youchat", "watch-slurm") or is_human
                             or kind in IMMEDIATE_KINDS) else self._member_min_wake_interval(r)
                due = (self.last_real_wake.get(r, 0.0) + iv) if iv > 0 else 0.0
                if due > now:
                    deferred[r] = due
                    rows.append((msg_id, r, 0, 0, due))
                else:
                    woken.append(r)
                    rows.append((msg_id, r, 0, 0, 0.0))
        rows.extend((msg_id, r, 1, 1, 0.0) for r in cc_recips)
        has_teams = sender != "youchat" and bool(self.db.execute("SELECT 1 FROM teams LIMIT 1").fetchone())
        non_members = [r for r in to_recips + cc_recips if has_teams and r != HUMAN and r not in self.online
                       and not self.db.execute("SELECT 1 FROM members WHERE agent=?", (r,)).fetchone()]
        self.db.execute("BEGIN")
        self.db.execute(
            "INSERT INTO messages(id, thread_id, sender, recipient, cc, body, hop, created_at, kind) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (msg_id, thread_id, sender, ",".join(targets), ",".join(cc_targets), body, hop, now, kind))
        self.db.executemany("INSERT INTO deliveries(message_id, recipient, held, cc, wake_after) VALUES(?,?,?,?,?)", rows)
        self.db.execute("COMMIT")
        for r in woken:
            self._notify(r)
        for r, due in deferred.items():
            self._schedule_deferred_notify(r, due)
        review_burst = 0
        if kind == "review_request" and not quiet:
            cnt = int(self.db.execute(
                "SELECT COUNT(*) FROM messages WHERE sender=? AND thread_id=? AND kind='review_request' "
                "AND created_at>?", (sender, thread_id, now - REVIEW_BURST_WINDOW)).fetchone()[0])
            if cnt >= REVIEW_BURST_COUNT:
                review_burst = cnt
        tags = (["quiet"] if quiet else []) + (["silent-kind"] if silent_kind else []) + (
            ["held: acknowledgement loop"] if loop_held else []) + (
            ["muted=%s" % ",".join(muted)] if muted else []) + (
            ["deferred=%s" % ",".join(deferred)] if deferred else [])
        log("msg %s [%s] %s -> %s%s (thread %s)%s" % (
            msg_id, kind, sender, ",".join(to_recips) or "-",
            (" cc=" + ",".join(cc_recips)) if cc_recips else "", thread_id,
            (" " + " ".join(tags)) if tags else ""))
        if first_held:
            self._system_notice(
                "%s and %s kept sending each other near-identical short messages in thread %s, so youchat stopped "
                "waking %s for them. Nothing is lost: the messages stay in its inbox, and a task, a question or a "
                "message with new content still wakes it." % (sender, to_recips[0], thread_id, to_recips[0]))
        return {"id": msg_id, "thread_id": thread_id, "recipients": to_recips, "cc": cc_recips, "woken": woken,
                "muted": muted, "deferred": deferred, "non_members": non_members, "kind": kind, "quiet": bool(quiet),
                "silent_kind": bool(silent_kind), "review_burst": review_burst,
                "held": bool(loop_held or (bool(quiet) and sender != "youchat") or (silent_kind and bool(to_recips) and not woken)),
                "loop_held": bool(loop_held),
                "frozen": (self.frozen or {}).get("reason", ""),
                "offline": [r for r in to_recips if r not in self.online]}

    # -- global silence ------------------------------------------------------------------
    def _tell_teams(self, body: str) -> List[str]:
        """Leave a message in every member's inbox without waking anyone."""
        told = []
        for r in self.db.execute("SELECT name FROM teams WHERE status='active' ORDER BY name").fetchall():
            try:
                self._post("youchat", ["team:" + r[0]], body, None, "chat", quiet=True)
                told.append(r[0])
            except ValueError:  # a team without members
                pass
        return told

    def _require_human(self, conn: Conn) -> None:
        self._require(conn)
        if conn.kind != "human":
            raise ValueError("only the user can change the global silence")

    def op_freeze(self, conn: Conn, reason: str) -> Dict[str, Any]:
        self._require_human(conn)
        if self.frozen:
            return dict(self.frozen, already=True)
        self.frozen = {"since": time.time(), "reason": str(reason)[:500]}
        self.db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('frozen', ?)",
                        (json.dumps(self.frozen, ensure_ascii=False),))
        log("frozen:", self.frozen["reason"])
        teams = self._tell_teams("[全体静默] %s 所有成员立即停止工作并结束本轮，不发消息、不派单，等用户回复。"
                                 "如果看到本条时后面已有“静默解除”，忽略本条。" % self.frozen["reason"])
        return dict(self.frozen, already=False, teams=teams)

    def op_unfreeze(self, conn: Conn) -> Dict[str, Any]:
        self._require_human(conn)
        if not self.frozen:
            return {"was_frozen": False}
        self._tell_teams("[静默解除] 用户已恢复工作，按各自职责继续。")
        self.frozen = None
        self.db.execute("DELETE FROM settings WHERE key='frozen'")
        log("unfrozen")
        for name in list(self.waiters):
            self._notify(name)
        self._poke_runners()
        return {"was_frozen": True}

    def op_freeze_status(self, conn: Conn) -> Dict[str, Any]:
        return dict(self.frozen or {}, frozen=bool(self.frozen))

    def _system_notice(self, body: str) -> None:
        """Tell the user something (budget exhausted, agent stuck...) via the 'human' inbox."""
        try:
            self._post("youchat", [HUMAN], body, None, "ask_human")
        except ValueError:
            pass

    # -- teams -------------------------------------------------------------------------
    def _team_row(self, team: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM teams WHERE name=?", (team,)).fetchone()
        if row is None:
            names = [r[0] for r in self.db.execute("SELECT name FROM teams ORDER BY name")]
            raise ValueError("no such team %r; existing teams: %s" % (team, ", ".join(names) or "(none)"))
        return row

    def _team_dict(self, team: str) -> Dict[str, Any]:
        d = dict(self._team_row(team))
        members = []
        for r in self.db.execute("SELECT * FROM members WHERE team=? ORDER BY joined_at", (team,)):
            m = dict(r)
            m["options"] = json.loads(m["options"] or "{}")
            m["online"] = m["agent"] in self.online
            members.append(m)
        d["members"] = members
        return d

    def _teams_of(self, agent: str) -> List[Dict[str, Any]]:
        return [self._team_dict(r[0]) for r in
                self.db.execute("SELECT team FROM members WHERE agent=? ORDER BY joined_at", (agent,))]

    def op_team_create(self, conn: Conn, name: str, charter: str = "") -> Dict[str, Any]:
        if not TEAM_NAME_RE.match(name or ""):
            raise ValueError("invalid team name %r (letters, digits, _.-; max 48)" % name)
        if self.db.execute("SELECT 1 FROM teams WHERE name=?", (name,)).fetchone():
            raise ValueError("team %r already exists (use update_charter / add_member to change it)" % name)
        self.db.execute("INSERT INTO teams(name, charter, created_by, created_at) VALUES(?,?,?,?)",
                        (name, charter or "", conn.name or "", time.time()))
        log("team created:", name, "by", conn.name)
        return self._team_dict(name)

    def op_team_update(self, conn: Conn, name: str, charter: Optional[str] = None,
                       status: Optional[str] = None) -> Dict[str, Any]:
        self._team_row(name)
        if charter is not None:
            self.db.execute("UPDATE teams SET charter=? WHERE name=?", (charter, name))
        if status is not None:
            if status not in ("active", "paused"):
                raise ValueError("status must be 'active' or 'paused'")
            self.db.execute("UPDATE teams SET status=? WHERE name=?", (status, name))
            if status == "active":
                for r in self.db.execute("SELECT agent FROM members WHERE team=?", (name,)).fetchall():
                    self.noprogress.pop(r[0], None)
                self._poke_runners()
        return self._team_dict(name)

    @staticmethod
    def _clean_member_options(options: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(options)
        for key in ("wake_kinds", "mute_kinds"):
            if key not in out:
                continue
            val = out[key]
            if val is None or val == [] or val == "":
                out[key] = None
                continue
            items = val if isinstance(val, list) else [x.strip() for x in str(val).split(",")]
            cleaned = list(dict.fromkeys(str(x).strip().lower() for x in items if str(x).strip()))
            bad = [k for k in cleaned if k not in MESSAGE_KINDS]
            if bad:
                raise ValueError("invalid %s: %s (allowed: %s)" % (key, ", ".join(bad), ", ".join(MESSAGE_KINDS)))
            out[key] = cleaned or None
        if "min_wake_interval" in out:
            val = out["min_wake_interval"]
            if val is None or val == "" or val == 0 or val == 0.0:
                out["min_wake_interval"] = None
            else:
                try:
                    num = float(val)
                except (TypeError, ValueError):
                    raise ValueError("min_wake_interval must be a number of seconds")
                if num < 0 or num > 86400:
                    raise ValueError("min_wake_interval must be between 0 and 86400 seconds")
                out["min_wake_interval"] = num or None
        return out

    def op_team_add(self, conn: Conn, team: str, agent: str, options: Optional[Dict[str, Any]] = None,
                    **fields: Any) -> Dict[str, Any]:
        self._team_row(team)
        if not NAME_RE.match(agent or ""):
            raise ValueError("invalid agent name %r" % agent)
        bad = set(fields) - set(MEMBER_FIELDS)
        if bad:
            raise TypeError("unexpected member field(s): %s" % ", ".join(sorted(bad)))
        if options is not None:
            options = self._clean_member_options(options)
        now = time.time()
        if not self.db.execute("SELECT 1 FROM agents WHERE name=?", (agent,)).fetchone():
            # Placeholder so others can already address (and queue messages for) a not-yet-started member.
            self.db.execute(
                "INSERT INTO agents(name, kind, host, description, created_at, last_seen) VALUES(?,?,?,?,?,?)",
                (agent, fields.get("cli") or "agent", fields.get("host") or "", fields.get("role") or "", now, now))
        existing = self.db.execute("SELECT * FROM members WHERE team=? AND agent=?", (team, agent)).fetchone()
        if existing:
            sets = {k: v for k, v in fields.items() if v is not None}
            if options is not None:
                merged = json.loads(existing["options"] or "{}")
                for k, v in options.items():
                    if k in ("wake_kinds", "mute_kinds", "min_wake_interval") and v is None:
                        merged.pop(k, None)
                    else:
                        merged[k] = v
                sets["options"] = json.dumps(merged, ensure_ascii=False)
            for k, v in sets.items():
                self.db.execute("UPDATE members SET %s=? WHERE team=? AND agent=?" % k, (str(v), team, agent))
        else:
            cli = str(fields.get("cli") or "")
            dfl = CLI_DEFAULTS.get(cli, {})
            vals = {k: str(fields.get(k) or dfl.get(k) or "") for k in MEMBER_FIELDS}
            opts = dict(dfl.get("options") or {})
            if options:
                opts.update({k: v for k, v in options.items()
                             if not (k in ("wake_kinds", "mute_kinds", "min_wake_interval") and v is None)})
            self.db.execute(
                "INSERT INTO members(team, agent, %s, options, joined_at) VALUES(?,?,%s,?,?)"
                % (", ".join(MEMBER_FIELDS), ",".join("?" * len(MEMBER_FIELDS))),
                [team, agent] + [vals[k] for k in MEMBER_FIELDS] + [json.dumps(opts, ensure_ascii=False), now])
            log("member added: %s -> %s" % (agent, team))
        return self._team_dict(team)

    def op_team_remove(self, conn: Conn, team: str, agent: str) -> Dict[str, Any]:
        self._team_row(team)
        self.db.execute("DELETE FROM members WHERE team=? AND agent=?", (team, agent))
        return self._team_dict(team)

    def op_team_delete(self, conn: Conn, name: str) -> Dict[str, Any]:
        self._team_row(name)
        members = [r[0] for r in self.db.execute("SELECT agent FROM members WHERE team=?", (name,)).fetchall()]
        self.db.execute("DELETE FROM members WHERE team=?", (name,))
        self.db.execute("DELETE FROM teams WHERE name=?", (name,))
        for a in members:
            self.noprogress.pop(a, None)
            self.busy_streak.pop(a, None)
            self.last_wake.pop(a, None)
            self.leases.pop(a, None)
        log("team deleted:", name, "by", conn.name)
        return {"deleted": name, "members": members}

    def op_team_get(self, conn: Conn, name: str) -> Dict[str, Any]:
        return self._team_dict(name)

    def op_teams(self, conn: Conn) -> List[Dict[str, Any]]:
        return [self._team_dict(r[0]) for r in self.db.execute("SELECT name FROM teams ORDER BY created_at")]

    def op_my_teams(self, conn: Conn) -> List[Dict[str, Any]]:
        return self._teams_of(self._require(conn))

    def op_forget(self, conn: Conn, name: str) -> Dict[str, Any]:
        """Remove a stale agent identity (must be offline). Its messages stay in history."""
        if name in self.online:
            raise ValueError("%r is online; close that session first" % name)
        n = self.db.execute("DELETE FROM agents WHERE name=?", (name,)).rowcount
        self.db.execute("DELETE FROM deliveries WHERE recipient=? AND read_at IS NULL", (name,))
        self.db.execute("DELETE FROM members WHERE agent=?", (name,))
        return {"removed": bool(n)}

    # -- runners & wakes (phase 2b) ----------------------------------------------------------
    def op_whois_session(self, conn: Conn, session_ids: List[str]) -> Dict[str, Any]:
        """Which member name owns one of these session ids? (zero-config identity binding)"""
        for sid in session_ids or []:
            row = self.db.execute(
                "SELECT m.agent, m.team, t.status FROM members m JOIN teams t ON t.name=m.team "
                "WHERE m.session_id=? ORDER BY m.joined_at LIMIT 1", (sid,)).fetchone()
            if row:
                return {"agent": row[0], "team": row[1], "team_status": row[2], "session_id": sid}
            if sid in self.session_owner:
                return {"agent": self.session_owner[sid], "team": "", "session_id": sid}
        return {"agent": None}

    def _bind_session(self, agent: str, session_id: str) -> bool:
        if not agent or not session_id:
            return False
        self.session_owner[session_id] = agent
        bound = False
        for r in self.db.execute("SELECT team, options FROM members WHERE agent=? AND session_id=''",
                                 (agent,)).fetchall():
            opts = json.loads(r["options"] or "{}")
            opts.pop("create", None)
            self.db.execute("UPDATE members SET session_id=?, options=? WHERE team=? AND agent=?",
                            (session_id, json.dumps(opts, ensure_ascii=False), r["team"], agent))
            bound = True
        return bound

    def op_bind_session(self, conn: Conn, agent: str, session_id: str) -> Dict[str, Any]:
        return {"bound": self._bind_session(agent, session_id)}

    def _team_wakes_last_hour(self, team: str) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM wakes WHERE team=? AND started_at>? AND note!='busy'",
                                   (team, time.time() - 3600)).fetchone()[0])

    def _is_watched(self, agent: str, now: float) -> bool:
        return bool(self.waiters.get(agent)) or (now - self.last_watch.get(agent, 0.0) < 35.0)

    def _busy_backoff(self, agent: str, busy: bool) -> float:
        if not busy:
            self.busy_streak.pop(agent, None)
            return 0.0
        n = self.busy_streak.get(agent, 0) + 1
        self.busy_streak[agent] = n
        return min(BUSY_BACKOFF_MAX, BUSY_BACKOFF_FIRST * 2 ** (n - 1))

    def _oldest_unread_age(self, agent: str, now: float) -> float:
        row = self.db.execute(
            "SELECT MIN(m.created_at) FROM deliveries d JOIN messages m ON m.id = d.message_id "
            "WHERE d.recipient=? AND d.held=0 AND d.wake_after<=? AND d.read_at IS NULL", (agent, now)
        ).fetchone()
        return (now - float(row[0])) if (row and row[0] is not None) else 0.0

    def _candidates(self, host: str) -> List[Dict[str, Any]]:
        now = time.time()
        for a, lease in list(self.leases.items()):
            if lease["expires"] < now:
                log("wake lease expired:", a)
                del self.leases[a]
        if self.frozen:
            return []
        rows = self.db.execute(
            "SELECT m.*, t.status AS team_status, t.charter AS charter FROM members m "
            "JOIN teams t ON t.name = m.team WHERE m.host=? ORDER BY m.joined_at", (host,)).fetchall()
        out: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for r in rows:
            m = dict(r)
            a = m["agent"]
            if a in seen or m["cli"] not in WAKEABLE_CLIS or m["team_status"] != "active":
                continue
            opts = json.loads(m["options"] or "{}")
            if (not m["session_id"] and not opts.get("create")) or opts.get("wake") is False:
                continue
            if a in self.leases:
                continue
            due = self.last_wake.get(a, 0) + WAKE_COOLDOWN
            if due > now:
                if self._unread_count(a, held=False):
                    self.next_due = min(self.next_due, due)
                continue
            if self.noprogress.get(a, 0) >= NOPROGRESS_LIMIT:
                continue
            unread = self._unread_count(a, held=False, now=now)
            if unread == 0:
                earliest = self._earliest_wake_after(a, now)
                if earliest is not None:
                    self.next_due = min(self.next_due, earliest)
                else:
                    self.busy_streak.pop(a, None)  # caught up: the next message starts a fresh back-off
                continue
            if not self.db.execute(
                "SELECT 1 FROM deliveries d WHERE d.recipient=? AND d.held=0 AND d.wake_after<=? AND d.read_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM pty_notices p WHERE p.recipient=d.recipient "
                "AND p.message_id=d.message_id) LIMIT 1", (a, now)).fetchone():
                continue
            if a in self.online or self._is_watched(a, now):
                age = self._oldest_unread_age(a, now)
                grace = 60.0 if self._is_watched(a, now) else 15.0
                if age < grace:
                    self.next_due = min(self.next_due, now + (grace - age) + 0.5)
                    continue
            if self._team_wakes_last_hour(m["team"]) >= WAKE_BUDGET:
                self.db.execute("UPDATE teams SET status='paused' WHERE name=?", (m["team"],))
                log("team %s paused: wake budget exhausted" % m["team"])
                self._system_notice(
                    "Team %s was paused automatically: it used its wake budget (%d background wakes in the last "
                    "hour). Check the threads (`youchat tail`), then resume it with update_team(status='active') "
                    "or `youchat resume %s`." % (m["team"], WAKE_BUDGET, m["team"]))
                continue
            seen.add(a)
            m["options"] = opts
            m["unread"] = unread
            kinds = {r[0] for r in self.db.execute(
                "SELECT m.kind FROM deliveries d JOIN messages m ON m.id = d.message_id "
                "WHERE d.recipient=? AND d.held=0 AND d.read_at IS NULL", (a,))}
            m["heavy"] = bool(kinds & HEAVY_KINDS)  # real work arrived (vs. acks / chit-chat)
            out.append(m)
        return out

    @staticmethod
    def _wake_prompt(m: Dict[str, Any]) -> str:
        role = m["role"] or "（见章程）"
        lines = []
        if not m["session_id"]:
            lines.append("你是新建的对话 %s，属于 %s 小组，角色：%s。先调用 get_team 了解章程和分工。"
                         % (m["agent"], m["team"], role))
        lines += [
            "[youchat] 你（%s，%s 小组，角色：%s）有 %d 条新消息。" % (m["agent"], m["team"], role, m["unread"]),
            "请先调用 check_inbox 读取全部新消息，然后按你的职责和小组章程处理：",
            "- 需要别人接手或汇报：send_message 发给对应组员（kind 选 task / handoff / result / review_request / "
            "review / question），回复时沿用原 thread_id；",
            "- 需要用户拍板的事：send_message(to=\"human\", kind=\"ask_human\")，然后结束本轮；",
            "- 守则：%s" % WAKE_REMINDER,
            "- 处理完当前消息就结束本轮，不要空等——之后有新消息时你会被自动唤醒。",
        ]
        return "\n".join(lines)

    def _human_notices(self, runner: str) -> List[Dict[str, Any]]:
        top = int(self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM messages").fetchone()[0])
        cur = self.human_cursor.get(runner)
        self.human_cursor[runner] = top
        if cur is None:  # first poll of this runner: don't replay history
            return []
        rows = self.db.execute(
            "SELECT m.sender, m.kind, m.body, m.thread_id FROM messages m JOIN deliveries d ON d.message_id = m.id "
            "WHERE d.recipient=? AND m.seq>? AND m.seq<=? ORDER BY m.seq", (HUMAN, cur, top)).fetchall()
        return [dict(r) for r in rows]

    async def op_runner_wait(self, conn: Conn, host: str, timeout: float = 15, max_jobs: int = 2) -> Dict[str, Any]:
        runner = self._require(conn)
        self.next_due = float("inf")
        cands = self._candidates(host)
        if not cands:
            wait = max(0.0, min(float(timeout), 60, self.next_due - time.time() + 0.05))
            fut: "asyncio.Future[None]" = asyncio.get_event_loop().create_future()
            self.runner_waiters.add(fut)
            try:
                await asyncio.wait_for(fut, wait)
            except asyncio.TimeoutError:
                pass
            finally:
                self.runner_waiters.discard(fut)
            cands = self._candidates(host)
        jobs = []
        now = time.time()
        for m in cands[:max(1, int(max_jobs))]:
            wid = self.db.execute("INSERT INTO wakes(agent, team, host, started_at) VALUES(?,?,?,?)",
                                  (m["agent"], m["team"], host, now)).lastrowid
            self._record_wake(m["agent"], "runner", msg_count=m["unread"], team=m["team"])
            self.leases[m["agent"]] = {"expires": now + WAKE_LEASE, "wake_id": wid, "unread": m["unread"],
                                       "runner": runner}
            log("wake %d: %s (%s, %d unread) via %s" % (wid, m["agent"], m["cli"], m["unread"], runner))
            job = {k: m[k] for k in ("agent", "team", "cli", "session_id", "cwd", "model", "effort",
                                     "options", "unread", "heavy")}
            job.update(wake_id=wid, prompt=self._wake_prompt(m), lease_seconds=WAKE_LEASE,
                       watched=bool(self.watch_conns.get(m["agent"])))  # a live `youchat pty` is listening
            jobs.append(job)
        return {"jobs": jobs, "human": self._human_notices(runner)}

    def op_runner_done(self, conn: Conn, agent: str, wake_id: int, exit_code: Optional[int] = None,
                       session_id: Optional[str] = None, note: str = "") -> Dict[str, Any]:
        lease = self.leases.pop(agent, None)
        now = time.time()
        # busy = the session is open on that host: back off longer, it will read its messages itself
        self.last_wake[agent] = now + self._busy_backoff(agent, note == "busy")
        self.db.execute("UPDATE wakes SET finished_at=?, exit_code=?, note=? WHERE id=?",
                        (now, exit_code, (note or "")[:500], wake_id))
        if session_id:  # a newly created session reports its id: remember it for future resumes
            self._bind_session(agent, session_id)
            log("wake %s: %s now bound to session %s" % (wake_id, agent, session_id))
        if note != "busy":  # 'busy' = the session is open elsewhere; not the agent's fault
            before = lease["unread"] if lease else 0
            after = self._unread_count(agent, held=False)
            if after >= before > 0:
                self.noprogress[agent] = self.noprogress.get(agent, 0) + 1
                if self.noprogress[agent] == NOPROGRESS_LIMIT:
                    log("wake: %s made no progress %d times; auto-wake suspended" % (agent, NOPROGRESS_LIMIT))
                    self._system_notice(
                        "%s was woken %d times in a row but did not read its messages (last exit code %s; %s). "
                        "Automatic wakes for it are suspended. Check it, then run `youchat wake-reset %s`."
                        % (agent, NOPROGRESS_LIMIT, exit_code, note or "no note", agent))
            else:
                self.noprogress[agent] = 0
        if "incomplete:" in (note or ""):
            self._system_notice(
                "%s's background turn (wake %s) did not finish even after automatic retries: %s. Its messages may "
                "already be marked read, so it will not be woken again for them. Check ~/.youchat/wakes/%s-%s.log, "
                "then nudge it (e.g. `youchat send %s \"please continue\"`) or open it with `youchat open %s`."
                % (agent, wake_id, note.split("incomplete:", 1)[1].strip(), agent, wake_id, agent, agent))
        log("wake %s done: %s exit=%s %s" % (wake_id, agent, exit_code, note))
        self._poke_runners()
        return {"ok": True}

    def op_wake_reset(self, conn: Conn, agent: str) -> Dict[str, Any]:
        self.noprogress.pop(agent, None)
        self.busy_streak.pop(agent, None)
        self.last_wake.pop(agent, None)
        self.leases.pop(agent, None)
        self._poke_runners()
        return {"ok": True}

    def _record_wake(self, agent: str, source: str, msg_count: int = 1, team: str = "") -> Dict[str, Any]:
        now = time.time()
        if not team:
            row = self.db.execute(
                "SELECT m.team FROM members m JOIN teams t ON t.name=m.team WHERE m.agent=? AND t.status='active' "
                "ORDER BY m.joined_at LIMIT 1", (agent,)).fetchone()
            team = row[0] if row else ""
        self.db.execute("INSERT INTO wake_events(ts, agent, team, source, msg_count) VALUES(?,?,?,?,?)",
                        (now, agent, team, str(source or "unknown"), max(1, int(msg_count))))
        self.last_real_wake[agent] = now
        alerts: List[str] = []
        since = now - 3600.0
        if WAKE_ALERT_AGENT > 0:
            n = int(self.db.execute("SELECT COUNT(*) FROM wake_events WHERE agent=? AND ts>?",
                                    (agent, since)).fetchone()[0])
            if n >= WAKE_ALERT_AGENT and now - self.alert_sent.get(("agent", agent), 0.0) >= WAKE_ALERT_COOLDOWN:
                self.alert_sent[("agent", agent)] = now
                msg = ("[youchat 唤醒频率告警] 成员 %s（%s）过去 1 小时真实唤醒达 %d 次（阈值 %d）。"
                       "未自动停组，请用 `youchat wakes --summary` 排查。" % (agent, team or "-", n, WAKE_ALERT_AGENT))
                alerts.append(msg)
                self._system_notice(msg)
        if team and WAKE_ALERT_TEAM > 0:
            n = int(self.db.execute("SELECT COUNT(*) FROM wake_events WHERE team=? AND ts>?",
                                    (team, since)).fetchone()[0])
            if n >= WAKE_ALERT_TEAM and now - self.alert_sent.get(("team", team), 0.0) >= WAKE_ALERT_COOLDOWN:
                self.alert_sent[("team", team)] = now
                msg = ("[youchat 唤醒频率告警] 小组 %s 过去 1 小时真实唤醒达 %d 次（阈值 %d）。"
                       "未自动停组，请用 `youchat wakes --summary` 排查。" % (team, n, WAKE_ALERT_TEAM))
                alerts.append(msg)
                self._system_notice(msg)
        return {"ok": True, "agent": agent, "team": team, "source": source, "alerts": alerts}

    def op_record_wake(self, conn: Conn, agent: str, source: str = "unknown",
                       msg_count: int = 1, team: str = "") -> Dict[str, Any]:
        return self._record_wake(agent, source, msg_count=msg_count, team=team)

    def op_wake_summary(self, conn: Conn, hours: float = 1.0) -> Dict[str, Any]:
        hrs = max(0.05, min(float(hours), 168.0))
        since = time.time() - hrs * 3600.0
        by_team = {r[0] or "(none)": int(r[1]) for r in self.db.execute(
            "SELECT team, COUNT(*) FROM wake_events WHERE ts>? GROUP BY team ORDER BY COUNT(*) DESC", (since,))}
        by_agent = [{"agent": r[0], "team": r[1], "wakes": int(r[2]), "msgs": int(r[3])} for r in self.db.execute(
            "SELECT agent, team, COUNT(*), COALESCE(SUM(msg_count),0) FROM wake_events WHERE ts>? "
            "GROUP BY agent, team ORDER BY COUNT(*) DESC", (since,))]
        by_source = {r[0]: int(r[1]) for r in self.db.execute(
            "SELECT source, COUNT(*) FROM wake_events WHERE ts>? GROUP BY source ORDER BY COUNT(*) DESC", (since,))}
        deliv = {r[0]: int(r[1]) for r in self.db.execute(
            "SELECT d.recipient, COUNT(*) FROM deliveries d JOIN messages m ON m.id=d.message_id "
            "WHERE m.created_at>? AND d.held=0 GROUP BY d.recipient ORDER BY COUNT(*) DESC", (since,))}
        return {"hours": hrs, "total_wakes": sum(by_source.values()), "by_team": by_team,
                "by_agent": by_agent, "by_source": by_source, "waking_deliveries": deliv}

    def op_wakes(self, conn: Conn, limit: int = 20) -> List[Dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM wakes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = [dict(r) for r in rows]
        for d in out:
            d["running"] = d["agent"] in self.leases and self.leases[d["agent"]]["wake_id"] == d["id"]
        return out

    def op_pty_claim(self, conn: Conn, agent: str, session_id: str, ids: List[str]) -> List[Dict[str, Any]]:
        """Grant one PTY notification per delivery. Inbox reads are a separate event."""
        if self.frozen or conn.watching != agent or not ids or len(ids) > 50:
            return []
        rows = self.db.execute(
            "SELECT agent,session_id,cli FROM members WHERE agent=? OR (session_id=? AND session_id!='')",
            (agent, session_id)).fetchall()
        if any(n != agent or (sid and sid != session_id) for n, sid, _ in rows):
            return []
        if any(cli == "codex" for _, _, cli in rows) and not any(
                c.kind == "codex" for c in self.online.get(agent, ())):
            raise ValueError("Codex member MCP identity is not online")
        claimed = []
        now = time.time()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for mid in ids:
                msg = self.db.execute(
                    "SELECT m.id,m.seq,m.sender,m.kind FROM messages m JOIN deliveries d ON m.id=d.message_id "
                    "WHERE m.id=? AND d.recipient=? AND d.held=0 AND d.wake_after<=? AND d.read_at IS NULL",
                    (mid, agent, now)).fetchone()
                if msg and self.db.execute("INSERT OR IGNORE INTO pty_notices VALUES(?,?)",
                                           (agent, mid)).rowcount:
                    claimed.append(dict(msg))
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        if claimed:
            self._record_wake(agent, "pty", msg_count=len(claimed))
        return claimed

    async def op_watch(self, conn: Conn, agent: str, after_seq: int = 0, timeout: float = 50,
                       pty: bool = False) -> List[Dict[str, Any]]:
        """Unread messages of `agent` newer than after_seq, waiting up to timeout. Does NOT mark them
        read: used to push notifications into a live session, which then reads them via inbox."""
        alias_map = {
            "X86-DEV-AGY-1": "DFI-DEV-AGY-1",
            "X86-DEV-CDX-1": "DFI-DEV-CDX-1",
            "X86-RUN-CDX-1": "DFI-RUN-CDX-1",
        }
        agent = alias_map.get(agent, agent)
        if conn.watching and conn.watching != agent:
            self.watch_conns.get(conn.watching, set()).discard(conn)
        conn.watching = agent
        self.watch_conns.setdefault(agent, set()).add(conn)
        self.last_watch[agent] = time.time()

        def fetch() -> List[Dict[str, Any]]:
            if self.frozen:
                return []
            seq = int(after_seq)
            if seq > 0:
                max_seq = int(self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM messages").fetchone()[0])
                if seq > max_seq:
                    if conn.stale_seq != seq:
                        conn.stale_seq = seq
                        conn.stale_hwm = 0
                        seq = 0
                    else:
                        seq = conn.stale_hwm
                else:
                    conn.stale_seq = None
            now = time.time()
            rows = self.db.execute(
                "SELECT m.* FROM deliveries d JOIN messages m ON m.id = d.message_id "
                "WHERE d.recipient=? AND d.held=0 AND d.wake_after<=? AND d.read_at IS NULL AND m.seq>? "
                "AND (?=0 OR NOT EXISTS (SELECT 1 FROM pty_notices p WHERE p.recipient=d.recipient "
                "AND p.message_id=d.message_id)) ORDER BY m.seq LIMIT 50",
                (agent, now, seq, int(pty))).fetchall()
            out = [dict(r) for r in rows]
            if out and conn.stale_seq is not None:
                conn.stale_hwm = max(conn.stale_hwm, max(int(m["seq"]) for m in out))
            return out
        msgs = fetch()
        if not msgs:
            wait = max(0.0, min(float(timeout), MAX_WAIT))
            earliest = self._earliest_wake_after(agent, time.time())
            if earliest is not None:
                wait = min(wait, max(0.05, earliest - time.time() + 0.05))
            fut: "asyncio.Future[None]" = asyncio.get_event_loop().create_future()
            self.waiters.setdefault(agent, set()).add(fut)
            try:
                await asyncio.wait_for(fut, wait)
            except asyncio.TimeoutError:
                pass
            finally:
                self.waiters.get(agent, set()).discard(fut)
                self.last_watch[agent] = time.time()
            msgs = fetch()
        return msgs

    def op_inbox(self, conn: Conn, limit: int = 20, peek: bool = False, include_cc: bool = False) -> Dict[str, Any]:
        return self._fetch_unread(self._require(conn), limit, mark=not peek, include_cc=bool(include_cc))

    def op_thread(self, conn: Conn, thread_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM (SELECT * FROM messages WHERE thread_id=? ORDER BY seq DESC LIMIT ?) ORDER BY seq",
            (thread_id, max(1, min(int(limit), 1000)))).fetchall()
        if not rows:
            raise ValueError("no such thread %r" % thread_id)
        return [dict(r) for r in rows]

    def op_review_status(self, conn: Conn, thread_id: str, result_id: str,
                         science: str, experiment: str) -> Dict[str, Any]:
        """Look up the latest explicit review of one immutable result by each named reviewer."""
        result = self.db.execute(
            "SELECT seq, sender FROM messages WHERE thread_id=? AND id=? AND kind='result'",
            (thread_id, result_id)).fetchone()
        if result is None:
            raise ValueError("no such result %r in thread %r" % (result_id, thread_id))
        if not all(isinstance(n, str) and NAME_RE.fullmatch(n) for n in (science, experiment)):
            raise ValueError("give the names of both reviewers")
        if len({result["sender"], science, experiment}) != 3:
            raise ValueError("the two reviewers and the result sender must be distinct")

        records = {name: {"reviewer": name, "status": "pending"} for name in (science, experiment)}
        reviews = self.db.execute(
            "SELECT id, sender, body FROM messages WHERE thread_id=? AND seq>? "
            "AND kind='review' AND sender IN (?, ?) ORDER BY seq DESC",
            (thread_id, result["seq"], science, experiment))
        for row in reviews:
            record = records[row["sender"]]
            if record["status"] != "pending":
                continue
            header, _, reason = row["body"].strip().partition("\n")
            words = header.split()
            if words[:2] != ["review", result_id]:
                continue
            status = "invalid"
            if len(words) == 3 and words[2] in ("approve", "revise") and reason.strip():
                status = words[2]
            record.update(status=status, message_id=row["id"], reason=reason.strip())
            if all(r["status"] != "pending" for r in records.values()):
                break
        return {"thread_id": thread_id, "result_id": result_id,
                "science": records[science], "experiment": records[experiment]}

    def op_log(self, conn: Conn, since: int = 0, limit: int = 100) -> List[Dict[str, Any]]:
        if since <= 0:  # tail: start from the most recent `limit` messages
            rows = self.db.execute(
                "SELECT * FROM (SELECT * FROM messages ORDER BY seq DESC LIMIT ?) ORDER BY seq", (limit,))
        else:
            rows = self.db.execute("SELECT * FROM messages WHERE seq>? ORDER BY seq LIMIT ?", (since, limit))
        return [dict(r) for r in rows]


def _socket_is_live(path: str) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


async def _keepalive(path: str) -> None:
    """systemd-tmpfiles / tmpwatch delete /tmp entries untouched for N days. Refresh our
    socket dir and socket hourly so a long-idle hub doesn't lose its socket."""
    while True:
        await asyncio.sleep(3600)
        for p in (os.path.dirname(path), path):
            try:
                os.utime(p, None, follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass


async def _serve(path: str, db_path: str) -> None:
    hub = Hub(db_path)
    old_umask = os.umask(0o177)  # socket is created 0600 atomically: no permission race window
    try:
        server = await asyncio.start_unix_server(hub.handle, path=path, limit=4 * MAX_BODY)
    finally:
        os.umask(old_umask)
    os.chmod(path, 0o600)
    my_inode = os.stat(path).st_ino
    log("youchat hub listening on", path, "db", db_path)
    ka = asyncio.ensure_future(_keepalive(path))

    stop = asyncio.get_event_loop().create_future()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            asyncio.get_event_loop().add_signal_handler(sig, lambda: stop.done() or stop.set_result(None))
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await stop
    finally:
        ka.cancel()
        server.close()
        try:  # Python >= 3.12 wait_closed() also waits for open client connections
            await asyncio.wait_for(server.wait_closed(), 2)
        except asyncio.TimeoutError:
            pass
        try:  # only remove the socket if it is still ours (a successor hub may already own the path)
            if os.stat(path).st_ino == my_inode:
                os.unlink(path)
        except OSError:
            pass
        log("youchat hub stopped")


def _daemonize(log_path: str) -> None:
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    os.chdir("/")
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(fd, 1)
    os.dup2(fd, 2)


def _tunnel_is_active(path: str) -> Optional[str]:
    """Return a description if a `youchat tunnel` or `ssh -L <path>:...` is running on this host."""
    try:
        from youchat.sessions import _ps
        my_pid = str(os.getpid())
        for pid, _ppid, args in _ps():
            if pid == my_pid or not args:
                continue
            if ("youchat" in args and " tunnel " in (" " + args + " ")) or (
                "ssh " in (" " + args) and ("-L " + path + ":") in args
            ):
                return "pid %s: %s" % (pid, args.strip())
    except Exception:
        pass
    return None


def run_hub(daemon: bool = False) -> None:
    path = sock_path()
    ensure_home()
    ensure_sock_dir()
    tunnel_info = _tunnel_is_active(path)
    if tunnel_info:
        if daemon:
            return
        raise SystemExit(
            "youchat tunnel is active (%s); refusing to start a local hub on %s to avoid local/remote hub.db split-brain"
            % (tunnel_info, path)
        )
    if os.path.exists(path):
        if _socket_is_live(path):
            if daemon:  # idempotent: safe to call from cron every few minutes
                return
            raise SystemExit("youchat hub already running at %s" % path)
        os.unlink(path)
    if daemon:
        _daemonize(os.path.join(home_dir(), "hub.log"))
    asyncio.run(_serve(path, os.path.join(home_dir(), "hub.db")))
