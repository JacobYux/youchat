// Usage tab: 5-hour and weekly windows for Claude / Codex / Antigravity, with reset times.
import SwiftUI

struct UsageView: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if let a = model.advice {
                Label(a, systemImage: "lightbulb.fill")
                    .font(.callout).padding(9)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 10).fill(Color.yellow.opacity(0.14)))
                    .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(Color.yellow.opacity(0.3)))
            }
            ForEach(model.enabledProviders) { p in
                ProviderCard(provider: p, usage: model.usage[p], busy: model.refreshing[p] != nil, now: model.now)
            }
            Text(sourceNote)
                .font(.caption2).foregroundStyle(.tertiary)
        }
        .padding(10)
    }

    private var sourceNote: String {
        let cli = model.enabledProviders.filter { $0 != .codex }.map(\.title)
        var notes: [String] = []
        if !cli.isEmpty { notes.append(cli.joined(separator: " / ") + " 通过 /usage 查询用量。") }
        if model.enabledProviders.contains(.codex) {
            notes.append("Codex 通过 app-server 查询额度、重置时间与重置卡。")
        }
        return notes.joined(separator: " ")
    }
}

/// One vendor: the weekly window it is judged by up top, its other windows underneath.
struct ProviderCard: View {
    let provider: Provider
    let usage: ProviderUsage?
    let busy: Bool
    let now: Date

    var body: some View {
        let headline = usage?.weekly(now: now)
        let others = (usage?.windows ?? []).filter { $0.id != headline?.id }
        Card {
            VStack(alignment: .leading, spacing: 8) {
                header(headline)
                if let w = headline {
                    HeadlineWindow(window: w, now: now)
                } else if !busy {
                    Text("暂无数据").font(.caption).foregroundStyle(.secondary)
                }
                if !others.isEmpty {
                    Divider()
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(others) { SecondaryWindow(window: $0, now: now) }
                    }
                }
                if let e = usage?.error {
                    Label(e, systemImage: "exclamationmark.triangle.fill")
                        .font(.caption2).foregroundStyle(.red).lineLimit(3)
                }
            }
        }
    }

    private func header(_ headline: UsageWindow?) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            Text(provider.title).font(.headline)
            if busy {
                ProgressView().controlSize(.small)
            } else if let t = usage?.asOf {
                Text("截至 \(Fmt.relative(t, now: now))").font(.caption2).foregroundStyle(.tertiary)
            }
            if let credits = usage?.resetCredits, credits > 0 {
                Pill(text: "重置卡 ×\(credits)", color: .teal)
                    .help("当前账号有 \(credits) 张可用额度重置卡（Full reset）")
            }
            Spacer()
            if let w = headline {
                let used = w.effectiveUsed(now: now)
                Text("\(Int(used.rounded()))%")
                    .font(.system(.title2, design: .rounded)).bold().monospacedDigit()
                    .foregroundStyle(Fmt.numberColor(used))
            }
        }
    }
}

/// The weekly window the menu bar number comes from: full-width bar, countdown, pace.
struct HeadlineWindow: View {
    let window: UsageWindow
    let now: Date

    var body: some View {
        let used = window.effectiveUsed(now: now)
        let pace = window.label.contains("Week") ? AppModel.pace(window, now: now) : nil
        VStack(alignment: .leading, spacing: 5) {
            UsageBar(percent: used, height: 7, marker: Fmt.elapsedShare(window, now: now))
                .help("竖线是本周已经过去的比例；填充超过竖线，就是用得比补得快")
            HStack(spacing: 6) {
                Text(window.label).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                Spacer()
                if let r = window.resetsAt {
                    Text("重置 \(Fmt.countdown(r, now: now))")
                        .font(.caption).foregroundStyle(.secondary).monospacedDigit()
                        .help(r.formatted(.dateTime.weekday(.abbreviated).month().day().hour().minute()))
                }
                if let p = pace {
                    Pill(text: "节奏 \(Int((p * 100).rounded()))%", color: p > 1 ? .orange : Color.secondary)
                        .help("已用比例 ÷ 本周已过去的时间比例；超过 100% 表示照现在的速度会提前用完")
                }
            }
            if let left = Fmt.exhaustion(window, now: now) {
                Label("照现在的速度 \(left) 后就用完了", systemImage: "hare.fill")
                    .font(.caption2).foregroundStyle(.orange)
            }
        }
    }
}

/// Every other window of the vendor, kept deliberately quieter than the headline.
struct SecondaryWindow: View {
    let window: UsageWindow
    let now: Date

    var body: some View {
        let used = window.effectiveUsed(now: now)
        HStack(spacing: 8) {
            Text(window.label).font(.caption).foregroundStyle(.secondary)
                .lineLimit(1).frame(width: 148, alignment: .leading)
            UsageBar(percent: used, height: 3)
            Text("\(Int(used.rounded()))%")
                .font(.system(.caption, design: .monospaced)).monospacedDigit()
                .foregroundStyle(used >= 75 ? Fmt.numberColor(used) : Color.secondary)
                .frame(width: 32, alignment: .trailing)
            Text(window.resetsAt.map { Fmt.countdown($0, now: now) } ?? "")
                .font(.caption2).foregroundStyle(.tertiary).monospacedDigit()
                .lineLimit(1).frame(width: 72, alignment: .trailing)
        }
    }
}
