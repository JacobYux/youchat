// Parser and app model tests, run with macos/tests/test.sh (no Xcode needed).
import Foundation

var failures = 0
func check(_ cond: Bool, _ msg: String, line: Int = #line) {
    if cond { print("ok   \(msg)") } else { failures += 1; print("FAIL \(msg) (line \(line))") }
}
func date(_ iso: String) -> Date { ISO8601DateFormatter().date(from: iso)! }

// Real output captured from `claude -p "/usage"` (Claude Code 2.1.312).
let claudeOut = """
You are currently using your subscription to power your Claude Code usage

Current session: 18% used · resets Oct 29 at 8:59am (America/Los_Angeles)
Current week (all models): 66% used · resets Oct 30 at 4:59pm (America/Los_Angeles)
Current week (Fable): 0% used · resets Oct 30 at 5pm (America/Los_Angeles)

What's contributing to your usage?
  92%  Give "hafs-kb" subagents a cheaper model
"""
let now = date("2026-10-29T12:59:00Z")   // 05:59 PDT
let c = UsageParsers.parseClaude(claudeOut, now: now)
check(c.count == 3, "claude: 3 windows (got \(c.count))")
check(c.first?.label == "5h" && c.first?.usedPercent == 18, "claude: session 18%")
check(c.first?.resetsAt == date("2026-10-29T15:59:00Z"), "claude: session resets 8:59am PDT")
check(c[1].label == "Week" && c[1].usedPercent == 66, "claude: week 66%")
check(c[1].resetsAt == date("2026-10-30T23:59:00Z"), "claude: week resets Oct 30 4:59pm PDT")
check(c[2].label == "Week (Fable)" && c[2].resetsAt == date("2026-10-31T00:00:00Z"), "claude: Fable 5pm")

// Year rollover and time-only forms.
let dec = date("2026-12-31T20:00:00Z")
check(UsageParsers.parseClaudeReset("Jan 2 at 9am (UTC)", now: dec) == date("2027-01-02T09:00:00Z"), "claude: year rollover")
check(UsageParsers.parseClaudeReset("9pm (UTC)", now: dec) == date("2026-12-31T21:00:00Z"), "claude: time-only today")
check(UsageParsers.parseClaudeReset("7am (UTC)", now: dec) == date("2027-01-01T07:00:00Z"), "claude: time-only tomorrow")
check(UsageParsers.parseClaudeReset("Oct 29 at 12am (UTC)", now: now) == date("2026-10-29T00:00:00Z"), "claude: 12am")

// Real output captured from `agy -p "/usage"` (agy 1.4.7).
let agyOut = "Gemini Models\tWeekly Limit Remaining\t68%\t2026-10-31T01:13:49Z\n" +
    "Gemini Models\tFive Hour Limit Remaining\t94%\t2026-10-29T16:48:55Z\n" +
    "Claude and GPT models\tWeekly Limit Remaining\t98%\t2026-11-05T12:58:51Z\n" +
    "Claude and GPT models\tFive Hour Limit Remaining\t98%\t2026-10-29T17:58:51Z\n"
let a = UsageParsers.parseAgy(agyOut)
check(a.count == 4, "agy: 4 windows")
check(a[0].label == "Gemini · Week" && a[0].usedPercent == 32, "agy: Gemini week used 32%")
check(a[0].resetsAt == date("2026-10-31T01:13:49Z"), "agy: Gemini week reset")
check(a[1].label == "Gemini · 5h" && a[1].usedPercent == 6, "agy: Gemini 5h used 6%")
check(a[2].label == "Claude and GPT · Week" && a[2].usedPercent == 2, "agy: Claude+GPT week")
check(ProviderUsage(provider: .agy, windows: a).weekly?.usedPercent == 32, "agy: weekly = worst group")

// Real line shape from ~/.codex/sessions (codex-cli 0.163.0), trimmed.
let codexLine = #"{"timestamp":"2026-10-29T13:04:28.038Z","ordinal":1,"type":"event_msg","payload":{"type":"token_count","info":null,"rate_limits":{"limit_id":"codex","primary":{"used_percent":82.0,"window_minutes":10080,"resets_at":1793600105},"secondary":null,"plan_type":"pro"}}}"#
let x = UsageParsers.parseCodexLine(codexLine)
check(x?.windows.count == 1, "codex: 1 window")
check(x?.windows.first?.label == "Week" && x?.windows.first?.usedPercent == 82, "codex: week 82%")
check(x?.windows.first?.resetsAt == Date(timeIntervalSince1970: 1793600105), "codex: resets_at")
check(x?.asOf != nil, "codex: as-of timestamp")
check(UsageParsers.parseCodexLine(#"{"type":"event_msg","payload":{"type":"agent_message"}}"#) == nil, "codex: no rate_limits -> nil")

// Real JSON-RPC response from `codex app-server` (`account/rateLimits/read`), including reset cards.
let codexRPC = #"{"id":1,"result":{}}"# + "\n" +
    #"{"id":2,"result":{"rateLimits":{"limitId":"codex","primary":{"usedPercent":89,"windowDurationMins":10080,"resetsAt":1794359607},"secondary":null},"rateLimitResetCredits":{"availableCount":2}}}"#
let xRpc = UsageParsers.parseCodexRPC(codexRPC)
check(xRpc?.windows.count == 1 && xRpc?.windows.first?.usedPercent == 89, "codex rpc: week 89%")
check(xRpc?.windows.first?.resetsAt == Date(timeIntervalSince1970: 1794359607), "codex rpc: resetsAt")
check(xRpc?.resetCredits == 2, "codex rpc: 2 reset credits")

// A window whose reset time has passed counts as 0%.
let stale = UsageWindow(label: "Week", usedPercent: 82, resetsAt: date("2026-10-01T00:00:00Z"))
check(stale.effectiveUsed(now: now) == 0, "stale window reads as reset")

// Team decoding with and without sshHost, plus RemoteSnapshot & GroupsConfig.
let snapJSON = #"{"teams":[{"name":"ANDAIR","charter":"Andair team","status":"active","created_by":"h","created_at":100,"members":[]}],"messages":[{"seq":1,"thread_id":"t-1","sender":"AA-CLD","recipient":"team:ANDAIR","body":"hi","created_at":101}]}"#
let snap = try! JSONDecoder().decode(RemoteSnapshot.self, from: Data(snapJSON.utf8))
check(snap.teams.count == 1 && snap.teams[0].id == "ANDAIR" && snap.teams[0].sshHost == nil, "local team id")
var rTeam = snap.teams[0]
rTeam.sshHost = "macmini"
check(rTeam.id == "macmini:ANDAIR", "remote team id prefixes sshHost")
let cfgData = try! JSONEncoder().encode(GroupsConfig(hidden: ["Youchat-Toolbar"], remoteHosts: ["macmini"]))
let cfg = try! JSONDecoder().decode(GroupsConfig.self, from: cfgData)
check(cfg.hidden.contains("Youchat-Toolbar") && cfg.remoteHosts == ["macmini"], "GroupsConfig round-trip")

let legacy = try! JSONDecoder().decode(GroupsConfig.self, from: Data(#"{"remoteHosts":[],"hidden":[]}"#.utf8))
check(legacy.showsLocal && legacy.hosts(defaults: ["macmini"]) == ["macmini"], "legacy sources")
let scoped = GroupsConfig(hidden: ["ANDAIR"], remoteHosts: ["macmini", "nx-hafs-dev", "macmini"], includeLocal: false,
                          useDefaultHosts: false, readOnlyHubs: ["nx-hafs-dev": ReadOnlyHub(socketName: "example.sock", via: "macmini")])
check(scoped.hosts(defaults: []) == ["macmini","nx-hafs-dev"], "deduplicate sources")
let scopedRoundtrip = try! JSONDecoder().decode(GroupsConfig.self, from: JSONEncoder().encode(scoped))
check(scopedRoundtrip == scoped && !scopedRoundtrip.showsLocal, "persist source selection")
let scopedModel = AppModel(cachedUsage: [])
var selected = scoped
selected.remoteHosts = scoped.hosts(defaults: [])
scopedModel.configureGroups(selected, cache: ["macmini":snap, "nx-hafs-dev":snap, "macbook":snap])
let nx = "nx-hafs-dev"
let source = scoped.readOnlyHubs?[nx]
check(scopedModel.visibleTeams.map(\.id) == ["macmini:ANDAIR"], "reject stale default hub snapshot for dedicated socket")
check(scopedModel.isCached("macmini") && !scopedModel.canManage("macmini"), "offline cache cannot act as live hub")
check(!scopedModel.canManage(nil) && !scopedModel.canManage("macbook"), "local and excluded sources disabled")
scopedModel.receivedSnapshot(snap, host: nx, source: source)
check(scopedModel.visibleTeams.map(\.id) == ["macmini:ANDAIR", "nx-hafs-dev:ANDAIR"], "same local name cannot hide remote teams")
check(scopedModel.persistableRemoteCache[nx] == nil && !scopedModel.canManage(nx), "dedicated source remains read-only and uncached")
scopedModel.receivedSnapshot(nil, host: nx, source: source)
check(scopedModel.remoteErrors[nx] == "暂未连接" && scopedModel.visibleTeams.map(\.id) == ["macmini:ANDAIR"], "drop NX on failure")
scopedModel.receivedSnapshot(snap, host: nx, source: nil)
check(scopedModel.visibleTeams.count == 1, "reject late response from other socket")
scopedModel.receivedSnapshot(snap, host: "macmini", source: nil)
check(scopedModel.canManage("macmini") && !scopedModel.isCached("macmini"), "fresh normal host enabled")
scopedModel.receivedSnapshot(nil, host: "macmini", source: nil)
check(scopedModel.isCached("macmini") && !scopedModel.canManage("macmini"), "offline normal host guarded after failure")
let localOnly = GroupsConfig(useDefaultHosts: false)
check(localOnly.hosts(defaults: ["macbook"]).isEmpty, "no implicit remote hosts when opted out")
scopedModel.configureGroups(localOnly, cache: ["macbook":snap])
check(scopedModel.visibleTeams.isEmpty, "removed hosts drop out")

func waitForStart(_ signal: DispatchSemaphore) async -> Bool {
    await withCheckedContinuation { continuation in
        DispatchQueue.global().async {
            continuation.resume(returning: signal.wait(timeout: .now() + 2) == .success)
        }
    }
}

// Exercise the actual refresh path without launching vendor CLIs or touching the user's cache.
@MainActor
func testUsageSettings() async {
    let suite = "YouChatBar.tests." + UUID().uuidString
    let defaults = UserDefaults(suiteName: suite)!
    defer { defaults.removePersistentDomain(forName: suite) }
    let reset = Date().addingTimeInterval(3 * 86400)
    let cached = zip(Provider.allCases, [99.0, 50, 10]).map { p, percent in
        ProviderUsage(provider: p, windows: [UsageWindow(label: "Week", usedPercent: percent, resetsAt: reset)])
    }
    var saved: [ProviderUsage] = []
    func makeModel() -> AppModel {
        AppModel(defaults: defaults, cachedUsage: cached,
                 fetchUsage: { ProviderUsage(provider: $0, error: "offline") },
                 saveUsage: { saved = $0 })
    }

    for mask in 1...7 {
        defaults.removePersistentDomain(forName: suite)
        let model = makeModel()
        let enabled = Provider.allCases.enumerated().filter { mask & (1 << $0.offset) != 0 }.map(\.element)
        for p in Provider.allCases where !enabled.contains(p) { model.setEnabled(p, false) }
        if enabled.count == 1 { model.setEnabled(enabled[0], false) }
        let restored = makeModel()
        check(model.enabledProviders == enabled && restored.enabledProviders == enabled,
              "selection \(mask): persisted in menu order, at least one provider")
        let rows = cached.filter { enabled.contains($0.provider) }
        let title = rows.map { "\($0.provider.short) \(Int($0.windows[0].usedPercent))" }.joined(separator: " · ")
        check(restored.menuTitle == title && restored.worstWeekly == rows[0].windows[0].usedPercent,
              "selection \(mask): menu and alerts ignore disabled cached rows")
        check((restored.advice != nil) == (enabled.count > 1) &&
              !Provider.allCases.contains { !enabled.contains($0) && restored.advice?.contains($0.title) == true },
              "selection \(mask): advice only compares enabled services")
        restored.refreshUsage([.codex])
        restored.refreshUsage([.claude, .agy])
        check(Set(restored.refreshing.keys) == Set(enabled), "selection \(mask): timer refreshes")
        for task in restored.refreshing.values { await task.value }
        check(Set(saved.map(\.provider)) == Set(enabled) && restored.menuTitle == title,
              "selection \(mask): offline fallback keeps only enabled data")
    }

    // Hold the first successful response until the replacement has already been saved.
    let replacement = DispatchSemaphore(value: 0)
    let started = DispatchSemaphore(value: 0)
    let release = DispatchSemaphore(value: 0)
    let model = AppModel(defaults: defaults, cachedUsage: cached, fetchUsage: { p in
        let old = replacement.wait(timeout: .now()) == .timedOut
        if old {
            started.signal()
            _ = release.wait(timeout: .now() + 5)
        }
        return ProviderUsage(provider: p, windows: [UsageWindow(label: "Week", usedPercent: old ? 99 : 12)])
    }, saveUsage: { saved = $0 })
    model.refreshUsage([.claude])
    let previous = model.refreshing[.claude]!
    let inFlight = await waitForStart(started)
    check(inFlight, "first probe started before disabling")
    model.setEnabled(.claude, false)
    check(previous.isCancelled && model.menuTitle == "X 50 · A 10", "disable cancels an in-flight probe")
    check(!saved.contains { $0.provider == .claude }, "disabled usage removed from cache")
    replacement.signal()
    model.setEnabled(.claude, true)
    check(model.refreshing[.claude] != nil, "re-enable immediately requests fresh usage")
    await model.refreshing[.claude]?.value
    check(model.menuTitle == "C 12 · X 50 · A 10", "replacement response displayed")
    release.signal()
    await previous.value
    check(model.menuTitle == "C 12 · X 50 · A 10" && model.refreshing.isEmpty &&
          saved.first { $0.provider == .claude }?.windows.first?.usedPercent == 12,
          "late cancelled response cannot overwrite menu or cache")
}
await testUsageSettings()

// The bounded drain must still capture the tail of a normal command with more than one pipeful.
let bulk = try UsageProviders.run("/bin/sh", ["-c", "head -c 262144 /dev/zero; printf end >&2"])
check(bulk.utf8.count == 262147 && bulk.hasSuffix("end"), "complete stdout and stderr after normal exit")
let early = try UsageProviders.run("/bin/sh", ["-c", "read line; echo \"$line\"; exec /bin/sleep 3"],
                                   stdin: "ready\n", stopWhen: { $0.contains("ready") })
check(early == "ready\n", "stopWhen preserves the response")

// Both fixtures finish by themselves even if cancellation regresses.
for (name, script) in [
    ("ignores TERM", "trap '' TERM; echo ready; exec /bin/sleep 3"),
    ("inherited stdout", "(trap '' TERM; exec /bin/sleep 3) & echo ready; wait")
] {
    let started = DispatchSemaphore(value: 0)
    let probe = Task.detached {
        try UsageProviders.run("/bin/sh", ["-c", script], timeout: 5, stopWhen: { output in
            if output.contains("ready") { started.signal() }
            return false
        })
    }
    let ready = await waitForStart(started)
    let start = ContinuousClock.now
    probe.cancel()
    let result = await probe.result
    check(ready && start.duration(to: .now) < .milliseconds(1500), "prompt cancellation: \(name)")
    if case .failure(let error) = result {
        check(error is CancellationError, "cancellation error: \(name)")
    } else {
        check(false, "cancelled probe returned output: \(name)")
    }
}

print(failures == 0 ? "\nALL PASSED" : "\n\(failures) FAILED")
exit(failures == 0 ? 0 : 1)
