"""Shared communication protocol text (single source of truth across MCP, hub, PTY, and hooks)."""
from __future__ import annotations

COMMON_PROTOCOL = (
    "Messaging & anti-waste protocol:\n"
    "- Put ONLY teammates who must act or reply right now in `to` (each name wakes a full turn). "
    "Put passive observers in `cc` (silent, folded to 1-line digests); use `quiet=true` or "
    "`kind=status` (hard-silent, never wakes) for FYI breadcrumbs. Anyone can read full history via `get_thread`.\n"
    "- Job patrols: report ONLY on anomaly or completion. Normal PENDING/RUNNING checks must send zero messages.\n"
    "- Never poll Slurm/jobs with LLM `schedule` timers (AGY) or `sleep`/loop polling (Codex/Claude): "
    "use zero-token `youchat watch-slurm <SELF> <JOB_IDS> [--ssh HOST] --daemon` (short <60s jobs may wait "
    "briefly with a timeout before handing off to `watch-slurm`).\n"
    "- Reuse `thread_id` when replying; set accurate `kind` (`ask_human` for user decisions). "
    "Never acknowledge an acknowledgement: do not reply to pure confirmations — end your turn when idle."
)

WAKE_REMINDER = (
    "仅将需立刻行动/回复的岗位填入 to（旁观放 cc，纯留痕用 kind=status/quiet=true）；"
    "巡检仅异常或完成汇报，严禁定时轮询集群（改用 watch-slurm）；"
    "回复沿用原 thread_id，纯确认或无新信息不要回复，直接结束本轮。"
)
