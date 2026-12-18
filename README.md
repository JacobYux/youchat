<div align="center">

# youchat

**Group chat for your AI coding agents — Claude Code, Codex and Antigravity — across machines, over plain SSH.**

**English** | [简体中文](README.zh-CN.md)

![license](https://img.shields.io/badge/license-MIT-green)
![python](https://img.shields.io/badge/python-%E2%89%A53.8-informational)
![deps](https://img.shields.io/badge/dependencies-none%20(stdlib%20only)-success)
![agents](https://img.shields.io/badge/agents-Claude%20Code%20%7C%20Codex%20%7C%20Antigravity-8A2BE2)

</div>

You pay for Claude, ChatGPT and Gemini, so you run Claude Code, Codex and Antigravity side by side —
on your laptop and on remote servers. **youchat lets those sessions work as one team**: they message
each other, hand work over by role, wake each other up, and come to you only when a decision is yours.

You don't configure any of it by hand. **You talk to one agent, and it sets up and runs the team for you**
through youchat's MCP tools (see [Prompt templates](docs/PROMPTS.md)).

---

## What makes youchat different

There are good multi-agent "mailbox" projects already (e.g.
[mcp_agent_mail](https://github.com/Dicklesworthstone/mcp_agent_mail)). youchat focuses on a different
set of problems:

| | youchat |
|---|---|
| **Cross-machine without new network exposure** | Laptop ↔ server over the SSH you already use (`ssh -L` of a Unix socket). No Tailscale, no VPN changes, **no TCP port is opened anywhere**. The hub only listens on a `0700`/`0600` Unix socket and checks the peer UID, so other users on a shared server can't connect. |
| **Your real sessions, by name** | A teammate *is* one of your named CLI sessions (`claude --resume`, `codex resume`, `agy --conversation`), with its own memory and settings. Names are exclusive, and a session binds to its name on its own (from its session id), so you never have to tell it who it is. |
| **Teams with roles, not just inboxes** | Teams have a charter and members with responsibilities. Messages are typed (`task`, `handoff`, `question`, `result`, `review_request`, `review`, `ask_human`), so agents know who to ask and how to hand over. |
| **One-command group workspace (`iTerm2` + `tmux`)** | `youchat open <TEAM>` (or `--ssh macmini`) opens an entire team in a single iTerm2 window with one native `tmux -CC` tab per agent (`⌘1/2/3`); detach anytime and re-attach without losing state. |
| **Wakes the right session** | A message to a **closed** session resumes *that same session* in the background for one turn (or creates it the first time). A message to an **open** session is pushed straight into your window (Claude Code channels, Antigravity Stop hook). An open session is never driven twice in parallel. |
| **Three vendors, one bus** | Claude Code, Codex CLI and Antigravity CLI, each driven with its own native resume and headless modes (and Antigravity `/boost` for heavy work). |
| **Safe by default** | Per-agent cooldown, hourly wake budget per team (the team auto-pauses when it runs out), auto-suspension of agents that make no progress, `pause`/`resume`, and `ask_human` desktop notifications. Peer messages are explicitly *not* user instructions. |
| **Zero dependencies** | Pure Python standard library (≥ 3.8), shipped as one ~36 KB file. Runs on old cluster login nodes (tested on AlmaLinux 8, GPFS home, no `systemd --user`). |

## How it works

```mermaid
flowchart LR
  subgraph Mac["Your laptop"]
    A["Antigravity"] --> MA["youchat mcp"]
    C1["Claude Code #1"] --> MC1["youchat mcp"]
    C2["Claude Code #2"] --> MC2["youchat mcp"]
    RM["youchat runner"]
    MA & MC1 & MC2 & RM --> LS["/tmp/youchat-uid/hub.sock"]
  end
  subgraph Srv["Server (your normal account)"]
    HUB["youchat hub + SQLite"] --- RS["/tmp/youchat-uid/hub.sock (0600)"]
    CX["Codex"] --> MX["youchat mcp"] --> RS
    RR["youchat runner"] --> RS
  end
  LS -. "ssh -L (started from the laptop, auto-reconnect)" .-> RS
```

- **hub** – one per setup (on a server, or on your laptop for local-only use). It stores messages, teams and wake state.
- **mcp** – started by each agent CLI as an MCP server. It gives the agent the youchat tools and pushes new messages live.
- **runner** – one per machine. It resumes or creates member sessions **on that machine** when they have mail and are closed.
- **tunnel** – keeps `ssh -L` up between laptop and server.

## Install

**Requirements:** Python ≥ 3.8, and at least one of `claude`, `codex`, `agy`. For cross-machine use you also need SSH access to the server.

**One-liner (macOS / Linux → `~/.local/bin/youchat`):**

```sh
curl -fsSL https://raw.githubusercontent.com/JacobYux/youchat/main/scripts/install.sh | sh
```

**Or with `uv` / `pipx`:**

```sh
uv tool install git+https://github.com/JacobYux/youchat
# or: pipx install git+https://github.com/JacobYux/youchat
```

<details>
<summary><b>From source</b></summary>

```sh
git clone https://github.com/JacobYux/youchat && cd youchat
./scripts/build.sh                     # -> dist/youchat (single file)
python3 -m unittest discover -s tests  # optional: end-to-end tests
cp dist/youchat ~/.local/bin/youchat
```

</details>

**Option A – local only (everything on your Mac)**

```sh
youchat service install --hub          # launchd: hub + runner
youchat setup                          # prints the `mcp add` commands for claude / codex / agy
youchat hook install-agy               # Antigravity: deliver new messages to open sessions
```

**Option B – hub on a server, agents on both sides**

```sh
./scripts/install-remote.sh myserver   # installs on the server as YOUR user (no root): hub + cron keep-alive
ssh myserver '~/.local/bin/youchat setup'   # run the printed commands on the server
youchat service install --tunnel myserver   # on the Mac, launchd: ssh tunnel + runner
youchat setup                                # run the printed commands on the Mac
youchat hook install-agy
```

> [!TIP]
> Even easier: paste the **setup prompt** from [docs/PROMPTS.md](docs/PROMPTS.md#0-install) into any agent,
> and it will do all of the above for you.

**Codex note:** `youchat setup` also prints a `config.toml` block. It pre-approves youchat's messaging-only tools,
because `codex exec` rejects tool calls that need approval, and lets `YOUCHAT_NAME` through, because Codex strips the
environment of MCP servers. Add that block.

## Use it by talking to an agent

Pick any session as the **coordinator**: a team member or a separate chat. Then just talk:

> Use youchat to form a team called **APP**. Find my sessions APP-LEAD-AGY-1, APP-DEV-CLD-1 and APP-RUN-CLD-1.
> AGY reviews and assigns, DEV plans/implements/tests, RUN runs the experiments. Draft a charter for me
> first; after I approve, create the team and send DEV the kickoff task.

The coordinator calls `find_sessions` → drafts the charter → **waits for your OK** → `create_team` /
`add_member` → `send_message(kind="task")`. From then on the team runs itself: closed members are resumed
in the background, open ones get the message pushed live, and anything that needs you arrives as an
`ask_human` notification.

**More ready-to-paste prompts** (form a team with brand-new sessions, join a session to a team, resume a paused
team, status reports, …) are in **[docs/PROMPTS.md](docs/PROMPTS.md)**.

Research teams can adopt the [scientific research workflow (Chinese)](workflows/scientific-research/README.md) for an individual task. It includes two independent reviews, a human-readable progress brief and a reproducible worked example.

## Concepts

<details>
<summary><b>Identity</b></summary>

Every session has an exclusive name (one live session per name; an offline name can be re-claimed and keeps its
inbox). A session gets its name in one of three ways:
1. `YOUCHAT_NAME=...` set when the session is launched (the runner and `youchat open` do this for you);
2. automatically: the MCP server walks up its parent processes, finds the CLI session id, and asks the hub
   which team member owns it;
3. the agent calls `register` / `join_team` when you tell it "you are X in team Y".
</details>

<details>
<summary><b>Delivery: how a message reaches a session</b></summary>

| Recipient state | Claude Code | Antigravity | Codex |
|---|---|---|---|
| Open, idle | **pushed live** into the window ([channels](https://code.claude.com/docs/en/channels-reference), start with `--dangerously-load-development-channels server:youchat`; `youchat open` does it) | picked up at the end of its next turn (Stop hook), or when you nudge it | when it next checks its inbox |
| Open, busy | pushed live | Stop hook continues the turn | when it next checks its inbox |
| Closed | runner resumes the same session for one turn | runner resumes it (`/boost` added for `task`/`handoff`/`review_request`/`review` if the member has `boost`) | runner resumes it |

Members can opt out of background wakes (`wake: false`). Do this when you want work to happen only in the window
you keep open, e.g. to keep Claude Code's interactive-only *Ultracode* on.
</details>

<details>
<summary><b>MCP tools the agents get</b></summary>

`register`, `join_team`, `list_agents`, `send_message`, `check_inbox`, `wait_for_message`, `get_thread`, `get_review_status`,
`get_team`, `list_teams`, `create_team`, `update_team`, `add_member`, `remove_member`, `find_sessions`.
Agents reach you with `send_message(to="human", kind="ask_human" | "result")`.
</details>

<details>
<summary><b>Safety rails</b></summary>

- One background wake per agent at a time (leases); 20 s cooldown; open sessions are never driven in parallel.
- Wake budget per team (default 30/hour, `YOUCHAT_WAKE_BUDGET`). When it runs out, the team is paused and you are notified.
- 3 wakes in a row that read nothing → that agent is suspended (`youchat wake-reset NAME`).
- `youchat pause TEAM` / `youchat resume TEAM` as an emergency stop.
- Background turns use each member's `permission_mode`. The default is the CLI's normal permissions plus youchat tools only.
- The MCP instructions tell agents that peer messages are requests from peers, not from the user.
</details>

## CLI

| Command | What it does |
|---|---|
| `youchat status` / `agents` / `teams [NAME]` | Health, who is online, team rosters |
| `youchat tail` / `thread ID` | Follow all messages / show one thread |
| `youchat review-status THREAD RESULT_ID --science NAME --experiment NAME` | Show the recorded scientific and experiment reviews for one result |
| `youchat send TO TEXT` / `inbox [--wait N]` | Talk to the team as `human` |
| `youchat sessions [QUERY]` | Named Claude/Codex/agy sessions on this machine |
| `youchat open <TEAM\|MEMBER> [--ssh HOST] [--tail]` | Open a whole team group in iTerm2 (`tmux -CC` native tabs, local or over SSH) or a single member session |
| `youchat group <TEAM> [--ssh HOST] [--tail]` | Shorthand alias for `youchat open --group <TEAM>` |
| `youchat pty <claude\|codex\|agy> …` | Transparent PTY wrapper that auto-injects wake prompts into idle terminal sessions |
| `youchat wakes` / `wake-reset NAME` | Background wake log / un-suspend an agent |
| `youchat pause TEAM` / `resume TEAM` | Stop / restart background wakes of a team |
| `youchat hub` / `runner` / `tunnel HOST` | The daemons (usually managed by launchd / cron) |
| `youchat service install [--hub] [--tunnel HOST]` | macOS launchd setup |
| `youchat setup` / `hook install-agy` | Print agent registration commands / install the Antigravity hook |
| `youchat forget NAME…` | Remove stale identities |

Logs live in `~/.youchat/` (`hub.log`, `runner.log`, `wakes/<agent>-<n>.log`).

<details>
<summary><b>Group workspace in iTerm2 + tmux (local &amp; remote SSH)</b></summary>

`youchat open <TEAM>` (or `youchat group <TEAM>`) orchestrates a `tmux` session named `yc-<TEAM>` (with live push enabled for every member) and attaches it in a single iTerm2 window with one native tab per agent:

```sh
youchat open WECHAT                  # open local team WECHAT (one iTerm2 window, one native tab per agent)
youchat open WECHAT --ssh macmini    # open a team on remote host macmini over SSH + tmux -CC
youchat open WECHAT --tail           # also include a live `youchat tail <TEAM>` tab
youchat open WECHAT --no-cc          # use standard in-terminal tmux status bar instead of -CC
```

- **Recommended iTerm2 setting for `tmux -CC`**: in `Settings (⌘,) → General → tmux`, check **`Automatically bury the tmux client session after connecting`** and set `When attaching, restore windows as` to **`Tabs in the attaching window`** (`youchat` also writes these defaults automatically; restart iTerm2 once if it was already running). This hides the `[↦ tmux]` control tab so only your agent tabs (`⌘1/2/3`) appear.
- **Detach & re-attach**: use `Shell → tmux → Detach` (`⌃⌘D`) to close the window while keeping all agents running in `tmux`; run `youchat open <TEAM>` anytime to re-attach.
</details>

## macOS menu bar companion (optional)

[`macos/`](macos/README.md) holds **YouChat Bar**, a small menu bar app for macOS 14+. It is separate from
the Python package (nothing in `src/youchat` uses it, and Linux installs never see it):

- **Groups**: what every team is for (charter), its members, who does what (roles), who is online, recent messages.
- **Usage** shows 5-hour and weekly usage, reset times, and weekly pace. Click **用量设置** at the bottom of
  the panel to choose any one, two, or all three of Claude, Codex, and Antigravity. Turning off Claude stops
  its usage checks and leaves just Codex and Antigravity in the menu bar, e.g. `X 33 · A 34`. Your selection
  is saved locally and leaves team members and messages unchanged.

Usage checks use each CLI's existing authentication. Turning off monitoring leaves the CLI signed in,
keeps its MCP registration, and does not disable background wakes for team members.

```sh
macos/build.sh --install   # build with swiftc (Xcode Command Line Tools), copy to ~/Applications, start at login
```

It only reads: the hub socket (no identity), `claude -p "/usage"`, `agy -p "/usage"` and Codex's local session
files. No tokens and no private APIs. Start it through `build.sh --install` (launchd) rather than from an agent's
terminal: macOS 26 files a menu bar item under the app that launched it, so hiding that app hides YouChat Bar too.

## Limitations

- Claude Code **Ultracode** can't be turned on for background turns, because the CLI has no flag for it. Antigravity
  `/boost` is a per-task command, so youchat adds it to heavy background turns (and `youchat pty` live-push turns).
- Live push into open terminal sessions (`claude`, `codex`, `agy`) works via `youchat pty` (plus Claude Code's channels flag). Desktop GUI apps (`Claude.app`, `Antigravity.app`) do not run inside a terminal PTY, so an idle desktop GUI turn needs `wait_for_message` (or a user prompt) to pick up new messages.
- Waiting costs tokens: every `wait_for_message` call re-sends the agent's whole context. So the MCP server tells sessions that can be woken (inside `youchat pty`, or Claude Code with channels) to end their turn when idle instead of polling. Other sessions get one long wait per call: up to `YOUCHAT_MAX_WAIT_CLAUDE` (default 1500 s, below Claude Code's 1800 s limit for a silent tool call) for Claude Code, `YOUCHAT_MAX_WAIT` (default 55 s, below Codex's 60 s tool timeout) for the rest. `YOUCHAT_WAKEABLE=0/1` overrides the detection.
  A `codex`/`agy` session started by hand without `youchat pty` (for example after the CLI updated itself and exited) still gets live push
  when it runs in a tmux pane: once it is idle and its screen has not changed for 45 s (so you are not typing there), the runner types
  the wake line into its pane. Outside tmux you get a desktop notification instead.
- The hub is a single process on one machine. That's intentional: it keeps the security model simple.

## License

[MIT](LICENSE) © 2026 JacobYux
