"""Zero-token background Slurm job watcher (`youchat watch-slurm`).

Polls local or remote (SSH) `squeue` + `sacct` at low cost with zero LLM turns.
Writes progress snapshots to a local JSON state file and sends a waking youchat
message to the target agent ONLY on two events:
  1. Anomaly detected (failure, timeout, cancellation, non-zero exit, fatal
     pending reason, log stall, excessive pending time, or repeated probe failure)
  2. Job completion (all watched jobs completed cleanly, or per-job with --notify-each)

Normal PENDING / RUNNING polls produce zero youchat messages and zero LLM wakes.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from youchat.common import HubClient, HubError, ensure_private_dir, home_dir

JOB_ID_RE = re.compile(r"^[0-9]+(?:_[0-9]+)?$")
ACTIVE_STATES = {"PENDING", "RUNNING", "CONFIGURING", "COMPLETING", "STAGE_OUT", "RESIZING", "REQUEUED"}
ANOMALY_STATES = {
    "FAILED", "TIMEOUT", "CANCELLED", "OUT_OF_MEMORY", "NODE_FAIL",
    "BOOT_FAIL", "DEADLINE", "PREEMPTED", "REVOKED", "SUSPENDED",
}
FATAL_PENDING_PREFIXES = (
    "DependencyNeverSatisfied", "InvalidAccount", "InvalidQOS", "JobHeldAdmin",
    "ReqNodeNotAvail", "PartitionNodeLimit", "PartitionTimeLimit", "BadConstraints",
    "QOSGrp", "AssocGrp",
)
SQUEUE_MARK = "===YOUCHAT_SQUEUE==="
SACCT_MARK = "===YOUCHAT_SACCT==="
LOG_MARK = "===YOUCHAT_LOGMTIME==="


def parse_job_ids(raw: Sequence[str]) -> List[str]:
    out: List[str] = []
    for item in raw:
        for part in str(item).split(","):
            jid = part.strip()
            if not jid:
                continue
            if not JOB_ID_RE.fullmatch(jid):
                raise ValueError("invalid Slurm job id %r" % jid)
            if jid not in out:
                out.append(jid)
    if not out:
        raise ValueError("specify at least one Slurm job id")
    return out


def build_probe_script(job_ids: Sequence[str], log_file: Optional[str] = None) -> str:
    csv = ",".join(job_ids)
    lines = [
        "printf '%s\\n'" % SQUEUE_MARK,
        "squeue -h -j %s -o '%%i|%%T|%%R|%%M|%%N|%%j' 2>/dev/null || true" % shlex.quote(csv),
        "printf '%s\\n'" % SACCT_MARK,
        "sacct -n -P -X -j %s -o JobID,State,ExitCode,Elapsed,NodeList,JobName 2>/dev/null || true" % shlex.quote(csv),
    ]
    if log_file:
        q = shlex.quote(log_file)
        lines.append("printf '%s\\n'" % LOG_MARK)
        lines.append("(stat -c %%Y %s 2>/dev/null || stat -f %%m %s 2>/dev/null || echo MISSING)" % (q, q))
    return "\n".join(lines)


def _norm_state(raw: str) -> str:
    return (raw or "").strip().split()[0].upper().rstrip("+") if (raw or "").strip() else ""


def parse_probe_output(text: str, job_ids: Sequence[str]) -> Tuple[Dict[str, Dict[str, str]], Optional[float]]:
    if SQUEUE_MARK not in text or SACCT_MARK not in text:
        raise RuntimeError("incomplete Slurm probe output (missing sentinel markers)")
    after_sq = text.split(SQUEUE_MARK, 1)[1]
    sq_part, after_sa = after_sq.split(SACCT_MARK, 1)
    if LOG_MARK in after_sa:
        sa_part, log_part = after_sa.split(LOG_MARK, 1)
    else:
        sa_part, log_part = after_sa, ""
    states: Dict[str, Dict[str, str]] = {}
    for line in sa_part.splitlines():
        cols = line.strip().split("|")
        if len(cols) < 6 or not cols[0]:
            continue
        jid = cols[0].strip()
        if jid in job_ids:
            states[jid] = {
                "job_id": jid, "state": _norm_state(cols[1]), "raw_state": cols[1].strip(),
                "exit_code": cols[2].strip(), "elapsed": cols[3].strip(),
                "nodes": cols[4].strip(), "name": cols[5].strip(), "reason": "", "source": "sacct",
            }
    for line in sq_part.splitlines():
        cols = line.strip().split("|")
        if len(cols) < 6 or not cols[0]:
            continue
        jid = cols[0].strip()
        if jid in job_ids:
            reason = cols[2].strip()
            if reason.startswith("(") and reason.endswith(")"):
                reason = reason[1:-1]
            states[jid] = {
                "job_id": jid, "state": _norm_state(cols[1]), "raw_state": cols[1].strip(),
                "exit_code": states.get(jid, {}).get("exit_code", ""), "elapsed": cols[3].strip(),
                "nodes": cols[4].strip(), "name": cols[5].strip(), "reason": reason, "source": "squeue",
            }
    log_mtime: Optional[float] = None
    for line in log_part.splitlines():
        tok = line.strip()
        if tok and tok != "MISSING":
            try:
                log_mtime = float(tok)
            except ValueError:
                pass
            break
    return states, log_mtime


def is_fatal_pending(reason: str) -> bool:
    return bool(reason) and any(reason.startswith(p) for p in FATAL_PENDING_PREFIXES)


def classify_job(info: Optional[Dict[str, str]]) -> Tuple[str, str]:
    """Return (category, detail) where category is 'active', 'completed', 'anomaly', or 'missing'."""
    if not info or not info.get("state"):
        return "missing", "not found in squeue or sacct"
    st = info["state"]
    if st == "COMPLETED":
        ec = (info.get("exit_code") or "").strip()
        if ec and ec != "0:0":
            return "anomaly", "COMPLETED with ExitCode=%s" % ec
        return "completed", "COMPLETED %s" % (ec or "0:0")
    if st in ANOMALY_STATES:
        ec = info.get("exit_code") or ""
        return "anomaly", "%s%s" % (info.get("raw_state") or st, (" ExitCode=" + ec) if ec else "")
    if st == "PENDING" and is_fatal_pending(info.get("reason") or ""):
        return "anomaly", "PENDING (%s)" % info["reason"]
    if st in ACTIVE_STATES:
        return "active", "%s%s" % (st, (" (%s)" % info["reason"]) if info.get("reason") else "")
    return "anomaly", "unexpected state %s" % (info.get("raw_state") or st)


def run_probe(job_ids: Sequence[str], ssh_host: Optional[str] = None,
              ssh_opts: Optional[Sequence[str]] = None, log_file: Optional[str] = None,
              timeout: float = 30.0) -> Tuple[Dict[str, Dict[str, str]], Optional[float]]:
    script = build_probe_script(job_ids, log_file=log_file)
    if ssh_host:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"] + list(ssh_opts or []) + [ssh_host, script]
    else:
        cmd = ["/bin/sh", "-c", script]
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip() or ("exit %d" % r.returncode)
        raise RuntimeError(err)
    return parse_probe_output(r.stdout.decode("utf-8", "replace"), job_ids)


def send_wake(agent: str, body: str, thread_id: Optional[str] = None, kind: str = "task") -> Dict[str, Any]:
    last_err: Optional[Exception] = None
    for attempt in range(3):
        c = HubClient()
        try:
            c.register(kind="automation", name="watch-slurm", force=True,
                       description="zero-token Slurm watcher (wakes only on completion or anomaly)")
            return c.call("send", {"to": agent, "body": body, "thread_id": thread_id, "kind": kind})
        except HubError as e:
            last_err = e
            if attempt < 2:
                time.sleep(2.0)
        finally:
            c.close()
    raise last_err or HubError("failed to send watch-slurm wake")


def _fmt_job_line(jid: str, info: Optional[Dict[str, str]], detail: str) -> str:
    if not info:
        return "- `%s`: %s" % (jid, detail)
    name = (" (%s)" % info["name"]) if info.get("name") else ""
    parts = [detail]
    if info.get("elapsed"):
        parts.append("elapsed=%s" % info["elapsed"])
    if info.get("nodes"):
        parts.append("nodes=%s" % info["nodes"])
    return "- `%s`%s: %s" % (jid, name, ", ".join(parts))


class SlurmWatcher:
    def __init__(
        self, agent: str, job_ids: Sequence[str], ssh_host: Optional[str] = None,
        ssh_opts: Optional[Sequence[str]] = None, thread_id: Optional[str] = None,
        label: str = "", interval: float = 60.0, max_pending_min: float = 0.0,
        log_file: Optional[str] = None, stall_min: float = 0.0, notify_each: bool = False,
        state_file: Optional[str] = None,
        probe_fn: Optional[Callable[..., Tuple[Dict[str, Dict[str, str]], Optional[float]]]] = None,
        send_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.agent = agent
        self.job_ids = parse_job_ids(job_ids)
        self.ssh_host = ssh_host or None
        self.ssh_opts = list(ssh_opts or [])
        self.thread_id = thread_id or None
        self.label = label or (",".join(self.job_ids[:3]) + ("..." if len(self.job_ids) > 3 else ""))
        self.interval = max(15.0, float(interval))
        self.max_pending_sec = max(0.0, float(max_pending_min) * 60.0)
        self.log_file = log_file or None
        self.stall_sec = max(0.0, float(stall_min) * 60.0)
        self.notify_each = bool(notify_each)
        self.state_file = state_file
        self.probe_fn = probe_fn or (lambda: run_probe(self.job_ids, self.ssh_host, self.ssh_opts, self.log_file))
        self.send_fn = send_fn or send_wake
        self.clock = clock
        self.started_at = self.clock()
        self.pending_since: Dict[str, float] = {}
        self.missing_streak: Dict[str, int] = {}
        self.alerted: Dict[str, str] = {}
        self.completed_notified: set = set()
        self.probe_errors = 0
        self.probe_alerted = False
        self.last_log_mtime: Optional[float] = None
        self.last_log_change: float = self.started_at
        self.stall_alerted = False
        self._was_running = False

    def _save_state(self, status: str, jobs: Dict[str, Dict[str, str]], note: str = "") -> None:
        if not self.state_file:
            return
        os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
        payload = {
            "pid": os.getpid(), "agent": self.agent, "label": self.label,
            "ssh_host": self.ssh_host or "", "job_ids": self.job_ids, "thread_id": self.thread_id or "",
            "status": status, "updated_at": self.clock(), "note": note, "jobs": jobs,
        }
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.state_file)

    def poll_once(self) -> bool:
        """Run one poll. Returns True when all watched jobs are terminal and watcher may exit."""
        now = self.clock()
        try:
            states, log_mtime = self.probe_fn()
        except Exception as e:
            self.probe_errors += 1
            self._save_state("probe_error", {}, str(e))
            if self.probe_errors >= 3 and not self.probe_alerted:
                self.probe_alerted = True
                where = self.ssh_host or "local"
                self.send_fn(
                    self.agent,
                    "[Slurm 监控异常 · %s] 连续 %d 次查询 %s 失败：%s\n请核实集群连接或作业 %s 状态。"
                    % (self.label, self.probe_errors, where, e, ",".join(self.job_ids)),
                    thread_id=self.thread_id, kind="task",
                )
            return False
        self.probe_errors = 0
        self.probe_alerted = False

        new_anomalies: List[Tuple[str, Optional[Dict[str, str]], str]] = []
        new_completed: List[Tuple[str, Optional[Dict[str, str]], str]] = []
        terminal_count, completed_count, any_running = 0, 0, False

        for jid in self.job_ids:
            info = states.get(jid)
            cat, detail = classify_job(info)
            if cat == "missing":
                self.missing_streak[jid] = self.missing_streak.get(jid, 0) + 1
                if self.missing_streak[jid] >= 2:
                    cat = "anomaly"
                    terminal_count += 1
            else:
                self.missing_streak[jid] = 0
            st = (info or {}).get("state") or ""
            if st == "RUNNING":
                any_running = True
            if st == "PENDING":
                self.pending_since.setdefault(jid, now)
                if self.max_pending_sec > 0 and now - self.pending_since[jid] >= self.max_pending_sec:
                    cat, detail = "anomaly", "PENDING %.0f min (exceeds %.0f min limit; %s)" % (
                        (now - self.pending_since[jid]) / 60.0, self.max_pending_sec / 60.0,
                        (info or {}).get("reason") or "no reason")
            else:
                self.pending_since.pop(jid, None)

            if cat == "completed":
                completed_count += 1
                terminal_count += 1
                if jid not in self.completed_notified:
                    new_completed.append((jid, info, detail))
            elif cat == "anomaly":
                if st in ANOMALY_STATES or st == "COMPLETED":
                    terminal_count += 1
                if self.alerted.get(jid) != detail:
                    new_anomalies.append((jid, info, detail))
                    self.alerted[jid] = detail

        if any_running:
            if not self._was_running:
                self._was_running = True
                self.last_log_change = now
                self.stall_alerted = False
            if self.log_file and self.stall_sec > 0:
                if log_mtime is not None and (self.last_log_mtime is None or log_mtime > self.last_log_mtime):
                    self.last_log_mtime = log_mtime
                    self.last_log_change = now
                    self.stall_alerted = False
                elif now - self.last_log_change >= self.stall_sec and not self.stall_alerted:
                    self.stall_alerted = True
                    new_anomalies.append(("log", None, "log %s unchanged for %.0f min" % (
                        self.log_file, (now - self.last_log_change) / 60.0)))
        else:
            self._was_running = False

        all_done = terminal_count == len(self.job_ids)
        all_ok = completed_count == len(self.job_ids)
        summary = "\n".join(_fmt_job_line(j, states.get(j), classify_job(states.get(j))[1]) for j in self.job_ids)

        if new_anomalies:
            alines = "\n".join(_fmt_job_line(j, info, det) for j, info, det in new_anomalies)
            body = "[Slurm 异常 · %s]\n发现异常项：\n%s\n\n全部被监控作业当前状态：\n%s" % (self.label, alines, summary)
            self.send_fn(self.agent, body, thread_id=self.thread_id, kind="task")
            self._save_state("done_anomaly" if all_done else "anomaly", states, alines)
        elif all_ok and not self.completed_notified.issuperset(self.job_ids):
            body = "[Slurm 全部完成 · %s]\n全部 %d 个作业已 COMPLETED 0:0，请回收并核对产物：\n%s" % (
                self.label, len(self.job_ids), summary)
            self.send_fn(self.agent, body, thread_id=self.thread_id, kind="task")
            self.completed_notified.update(self.job_ids)
            self._save_state("completed", states)
        elif all_done and new_completed:
            body = "[Slurm 全部终态 · %s]\n其余作业也已结束（含此前异常项），全部状态：\n%s" % (self.label, summary)
            self.send_fn(self.agent, body, thread_id=self.thread_id, kind="task")
            self.completed_notified.update(j for j, _, _ in new_completed)
            self._save_state("done_anomaly", states)
        elif self.notify_each and new_completed:
            clines = "\n".join(_fmt_job_line(j, info, det) for j, info, det in new_completed)
            body = "[Slurm 单项完成 · %s]\n以下作业已完成（其余仍在运行/排队）：\n%s" % (self.label, clines)
            self.send_fn(self.agent, body, thread_id=self.thread_id, kind="task")
            self.completed_notified.update(j for j, _, _ in new_completed)
            self._save_state("watching", states)
        else:
            self._save_state("completed" if all_done else "watching", states)
        return all_done

    def run(self) -> int:
        while not self.poll_once():
            time.sleep(self.interval)
        return 0


def default_state_path(label: str, job_ids: Sequence[str]) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", label or job_ids[0]).strip("-")[:48] or job_ids[0]
    return os.path.join(watches_dir(), "%s-%s.json" % (slug, time.strftime("%Y%m%d-%H%M%S")))


def watches_dir() -> str:
    return ensure_private_dir(os.path.join(home_dir(), "watches"))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def find_overlapping_watchers(agent: str, job_ids: Sequence[str],
                              ssh_host: Optional[str] = None) -> List[Dict[str, Any]]:
    want = set(job_ids)
    host = ssh_host or ""
    hits: List[Dict[str, Any]] = []
    for item in list_watchers():
        if not item.get("alive"):
            continue
        if item.get("agent") != agent or (item.get("ssh_host") or "") != host:
            continue
        overlap = sorted(want & set(item.get("job_ids") or []))
        if overlap:
            hits.append({"pid": item.get("pid"), "label": item.get("label") or "",
                         "overlap": overlap, "file": item.get("file") or ""})
    return hits


def list_watchers() -> List[Dict[str, Any]]:
    d = watches_dir()
    out: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(d)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                item = json.load(f)
            item["file"] = os.path.join(d, name)
            item["alive"] = _pid_alive(int(item.get("pid") or 0))
            out.append(item)
        except (OSError, ValueError):
            continue
    return out
