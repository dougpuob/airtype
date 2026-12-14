import AppKit

/// Settings ▸ Overview ▸ Dashboard: dictation statistics from ~/.airtype/history.sqlite (modeled after Spokenly's Home).
/// All numbers come from SQL aggregates in HistoryStore.dashboardStatsAsync (history queue); this pane only renders them.
final class DashboardPaneController: NSObject {
    private let wordsTotal = DashboardStatCard(title: "Total words")
    private let wordsToday = DashboardStatCard(title: "Today")
    private let wordsWeek = DashboardStatCard(title: "This week")
    private let wordsMonth = DashboardStatCard(title: "This month")
    private let paceCard = DashboardStatCard(title: "Speaking pace")
    private let savedCard = DashboardStatCard(title: "Time saved (vs typing 40 wpm)")
    private let streakCard = DashboardStatCard(title: "Streak")
    private let appsStack = NSStackView()
    private let heatmap = DashboardHeatmapView()
    private let heatmapNote = NSTextField(labelWithString: "")
    private let recentStack = NSStackView()
    private let footer = NSTextField(labelWithString: "")
    private var loading = false

    func makeView() -> NSView {
        let icon = NSImageView()
        if let image = NSImage(systemSymbolName: "chart.bar.xaxis", accessibilityDescription: "Dashboard") {
            icon.image = image
            icon.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 18, weight: .regular)
        }
        let intro = NSTextField(wrappingLabelWithString:
            "語音輸入統計（來自 History）。字數：中日韓每個字算 1，英文每個單字算 1；只計算成功送出（COMPLETE）的紀錄。")
        intro.textColor = .secondaryLabelColor
        intro.preferredMaxLayoutWidth = 560
        let header = hstack([icon, intro])
        header.alignment = .top

        let wordsRow = equalRow([wordsTotal.view, wordsToday.view, wordsWeek.view, wordsMonth.view])
        let statsRow = equalRow([paceCard.view, savedCard.view, streakCard.view])

        appsStack.orientation = .vertical
        appsStack.alignment = .leading
        appsStack.spacing = 6
        let appsCard = card(appsStack)

        heatmapNote.font = .systemFont(ofSize: 11)
        heatmapNote.textColor = .secondaryLabelColor
        let heatStack = NSStackView(views: [heatmap, heatmapNote])
        heatStack.orientation = .vertical
        heatStack.alignment = .leading
        heatStack.spacing = 6
        let heatCard = card(heatStack)

        recentStack.orientation = .vertical
        recentStack.alignment = .leading
        recentStack.spacing = 8
        let recentCard = card(recentStack)

        footer.font = .monospacedDigitSystemFont(ofSize: 10, weight: .regular)
        footer.textColor = .tertiaryLabelColor

        let rows: [NSView] = [
            header,
            sectionHeader("WORDS DICTATED"),
            wordsRow,
            sectionHeader("PACE · TIME SAVED · STREAK"),
            statsRow,
            sectionHeader("TOP APPS"),
            appsCard,
            sectionHeader("ACTIVITY（最近 26 週，每格一天）"),
            heatCard,
            sectionHeader("RECENT"),
            recentCard,
            footer
        ]
        return scrollWrap(rows)
    }

    /// Re-runs the aggregate queries off the main thread. Called each time the pane is shown.
    func refresh() {
        guard !loading else { return }
        loading = true
        footer.stringValue = "Loading…"
        HistoryStore.shared.dashboardStatsAsync { [weak self] stats in
            guard let self else { return }
            self.loading = false
            self.render(stats)
        }
    }

    private func render(_ stats: DashboardStats) {
        wordsTotal.set(value: Self.number(stats.wordsTotal), detail: "\(Self.number(stats.dictationsTotal)) dictations")
        wordsToday.set(value: Self.number(stats.wordsToday), detail: "words")
        wordsWeek.set(value: Self.number(stats.wordsWeek), detail: "\(Self.number(stats.dictationsWeek)) dictations")
        wordsMonth.set(value: Self.number(stats.wordsMonth), detail: "words")

        if let wpm = stats.wordsPerMinute {
            paceCard.set(value: "\(Int(wpm.rounded())) wpm", detail: "words ÷ dictation time")
        } else {
            paceCard.set(value: "—", detail: "no data yet")
        }
        savedCard.set(
            value: Self.duration(seconds: stats.timeSavedSecondsTotal),
            detail: "this week \(Self.duration(seconds: stats.timeSavedSecondsWeek))"
        )
        streakCard.set(
            value: "\(stats.currentStreak) day\(stats.currentStreak == 1 ? "" : "s")",
            detail: "longest \(stats.longestStreak) day\(stats.longestStreak == 1 ? "" : "s")"
        )

        renderApps(stats)
        let shown = heatmap.update(days: stats.days)
        heatmapNote.stringValue = "\(shown.activeDays) active days · \(Self.number(shown.words)) words in this range"
        renderRecent(stats.recent)
        let time = DateFormatter.localizedString(from: Date(), dateStyle: .none, timeStyle: .medium)
        footer.stringValue = String(format: "Updated %@ · queries %.1f ms", time, stats.queryMs)
    }

    private func renderApps(_ stats: DashboardStats) {
        appsStack.arrangedSubviews.forEach { $0.removeFromSuperview() }
        let total = max(1, stats.apps.reduce(0) { $0 + $1.words })
        guard !stats.apps.isEmpty else {
            appsStack.addArrangedSubview(secondary("還沒有紀錄"))
            return
        }
        let top = stats.apps.prefix(5)
        let maxWords = max(1, top.map(\.words).max() ?? 1)
        for app in top {
            let name = app.name.isEmpty ? "Unknown（尚未記錄 App 的舊紀錄）" : app.name
            let row = appRow(
                name: name,
                bundleID: app.bundleID,
                words: app.words,
                fraction: Double(app.words) / Double(maxWords),
                percent: Double(app.words) * 100 / Double(total)
            )
            appsStack.addArrangedSubview(row)
            row.widthAnchor.constraint(equalTo: appsStack.widthAnchor).isActive = true
        }
        let rest = stats.apps.dropFirst(5)
        if !rest.isEmpty {
            let words = rest.reduce(0) { $0 + $1.words }
            let pct = Double(words) * 100 / Double(total)
            appsStack.addArrangedSubview(secondary(String(format: "+ %d other apps · %@ words · %.1f%%", rest.count, Self.number(words), pct)))
        }
    }

    private func appRow(name: String, bundleID: String?, words: Int, fraction: Double, percent: Double) -> NSView {
        let icon = NSImageView()
        icon.translatesAutoresizingMaskIntoConstraints = false
        icon.widthAnchor.constraint(equalToConstant: 18).isActive = true
        icon.heightAnchor.constraint(equalToConstant: 18).isActive = true
        if let bundleID, let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) {
            icon.image = NSWorkspace.shared.icon(forFile: url.path)
        } else {
            icon.image = NSImage(systemSymbolName: "questionmark.app", accessibilityDescription: nil)
        }
        let nameLabel = NSTextField(labelWithString: name)
        nameLabel.lineBreakMode = .byTruncatingTail
        nameLabel.translatesAutoresizingMaskIntoConstraints = false
        nameLabel.widthAnchor.constraint(equalToConstant: 200).isActive = true
        let bar = DashboardBarView()
        bar.fraction = fraction
        bar.translatesAutoresizingMaskIntoConstraints = false
        bar.heightAnchor.constraint(equalToConstant: 8).isActive = true
        bar.setContentHuggingPriority(.defaultLow, for: .horizontal)
        let wordsLabel = NSTextField(labelWithString: "\(Self.number(words)) words")
        wordsLabel.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
        wordsLabel.alignment = .right
        wordsLabel.translatesAutoresizingMaskIntoConstraints = false
        wordsLabel.widthAnchor.constraint(equalToConstant: 110).isActive = true
        let pctLabel = NSTextField(labelWithString: String(format: "%.1f%%", percent))
        pctLabel.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
        pctLabel.textColor = .secondaryLabelColor
        pctLabel.alignment = .right
        pctLabel.translatesAutoresizingMaskIntoConstraints = false
        pctLabel.widthAnchor.constraint(equalToConstant: 56).isActive = true
        let row = hstack([icon, nameLabel, bar, wordsLabel, pctLabel])
        row.distribution = .fill
        return row
    }

    private func renderRecent(_ recent: [DashboardRecent]) {
        recentStack.arrangedSubviews.forEach { $0.removeFromSuperview() }
        guard !recent.isEmpty else {
            recentStack.addArrangedSubview(secondary("還沒有紀錄"))
            return
        }
        let relative = RelativeDateTimeFormatter()
        relative.unitsStyle = .short
        for item in recent {
            var meta: [String] = []
            let app = (item.appName?.isEmpty == false) ? item.appName! : "Unknown"
            meta.append(relative.localizedString(for: item.createdAt, relativeTo: Date()))
            if let ms = item.durationMs { meta.append(String(format: "%.1fs", Double(ms) / 1000)) }
            meta.append("\(item.words) words")
            if item.result != "COMPLETE" { meta.append(item.result) }
            let title = NSTextField(labelWithString: app)
            title.font = .boldSystemFont(ofSize: 12)
            let metaLabel = NSTextField(labelWithString: meta.joined(separator: " · "))
            metaLabel.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
            metaLabel.textColor = .secondaryLabelColor
            let top = hstack([title, metaLabel])
            let snippet = NSTextField(labelWithString: item.text.replacingOccurrences(of: "\n", with: " "))
            snippet.lineBreakMode = .byTruncatingTail
            snippet.font = .systemFont(ofSize: 12)
            snippet.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
            let block = NSStackView(views: [top, snippet])
            block.orientation = .vertical
            block.alignment = .leading
            block.spacing = 2
            recentStack.addArrangedSubview(block)
            block.widthAnchor.constraint(equalTo: recentStack.widthAnchor).isActive = true
            snippet.widthAnchor.constraint(lessThanOrEqualTo: block.widthAnchor).isActive = true
        }
    }

    // MARK: - Formatting

    private static let numberFormatter: NumberFormatter = {
        let f = NumberFormatter()
        f.numberStyle = .decimal
        return f
    }()

    static func number(_ value: Int) -> String {
        numberFormatter.string(from: NSNumber(value: value)) ?? "\(value)"
    }

    static func duration(seconds: Double) -> String {
        let s = Int(seconds.rounded())
        if s >= 3600 { return "\(s / 3600)h \((s % 3600) / 60)m" }
        if s >= 60 { return "\(s / 60)m" }
        return "\(s)s"
    }

    // MARK: - Layout helpers (same look as the Lab / History panes)

    private func secondary(_ text: String) -> NSTextField {
        let label = NSTextField(labelWithString: text)
        label.font = .systemFont(ofSize: 12)
        label.textColor = .secondaryLabelColor
        return label
    }

    private func sectionHeader(_ title: String) -> NSView {
        let label = NSTextField(labelWithString: title)
        label.font = .monospacedSystemFont(ofSize: 11, weight: .medium)
        label.textColor = .secondaryLabelColor
        return label
    }

    private func hstack(_ views: [NSView]) -> NSStackView {
        let stack = NSStackView(views: views)
        stack.orientation = .horizontal
        stack.alignment = .centerY
        stack.spacing = 8
        return stack
    }

    private func equalRow(_ views: [NSView]) -> NSStackView {
        let stack = NSStackView(views: views)
        stack.orientation = .horizontal
        stack.alignment = .top
        stack.distribution = .fillEqually
        stack.spacing = 10
        return stack
    }

    private func card(_ content: NSView) -> NSView {
        let box = DashboardCardBox()
        content.translatesAutoresizingMaskIntoConstraints = false
        box.addSubview(content)
        NSLayoutConstraint.activate([
            content.topAnchor.constraint(equalTo: box.topAnchor, constant: 12),
            content.leadingAnchor.constraint(equalTo: box.leadingAnchor, constant: 12),
            content.trailingAnchor.constraint(equalTo: box.trailingAnchor, constant: -12),
            content.bottomAnchor.constraint(equalTo: box.bottomAnchor, constant: -12)
        ])
        return box
    }

    private func scrollWrap(_ rows: [NSView]) -> NSView {
        let stack = NSStackView(views: rows)
        stack.orientation = .vertical
        stack.alignment = .leading
        for row in rows {
            row.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        }
        stack.spacing = 10
        stack.translatesAutoresizingMaskIntoConstraints = false
        let document = DashboardFlippedView()
        document.translatesAutoresizingMaskIntoConstraints = false
        document.addSubview(stack)
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.hasHorizontalScroller = false
        scroll.drawsBackground = false
        scroll.borderType = .noBorder
        scroll.documentView = document
        NSLayoutConstraint.activate([
            stack.topAnchor.constraint(equalTo: document.topAnchor, constant: 8),
            stack.leadingAnchor.constraint(equalTo: document.leadingAnchor, constant: 8),
            stack.trailingAnchor.constraint(equalTo: document.trailingAnchor, constant: -12),
            stack.bottomAnchor.constraint(equalTo: document.bottomAnchor, constant: -12),
            document.topAnchor.constraint(equalTo: scroll.contentView.topAnchor),
            document.leadingAnchor.constraint(equalTo: scroll.contentView.leadingAnchor),
            document.widthAnchor.constraint(equalTo: scroll.contentView.widthAnchor)
        ])
        return scroll
    }
}

/// Rounded card matching the Lab result rows (separator border, control background, radius 8).
private final class DashboardCardBox: NSView {
    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.cornerRadius = 8
        layer?.borderWidth = 1
        translatesAutoresizingMaskIntoConstraints = false
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override var wantsUpdateLayer: Bool { true }

    override func updateLayer() {
        layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
        layer?.borderColor = NSColor.separatorColor.cgColor
    }
}

/// Title / big number / detail line.
private final class DashboardStatCard {
    let view: NSView
    private let valueLabel = NSTextField(labelWithString: "—")
    private let detailLabel = NSTextField(labelWithString: "")

    init(title: String) {
        let box = DashboardCardBox()
        view = box
        let titleLabel = NSTextField(labelWithString: title)
        titleLabel.font = .systemFont(ofSize: 11, weight: .medium)
        titleLabel.textColor = .secondaryLabelColor
        titleLabel.lineBreakMode = .byTruncatingTail
        titleLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        valueLabel.font = .monospacedDigitSystemFont(ofSize: 22, weight: .semibold)
        valueLabel.lineBreakMode = .byTruncatingTail
        valueLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        detailLabel.font = .systemFont(ofSize: 11)
        detailLabel.textColor = .secondaryLabelColor
        detailLabel.lineBreakMode = .byTruncatingTail
        detailLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        let stack = NSStackView(views: [titleLabel, valueLabel, detailLabel])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 2
        stack.translatesAutoresizingMaskIntoConstraints = false
        box.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.topAnchor.constraint(equalTo: box.topAnchor, constant: 10),
            stack.leadingAnchor.constraint(equalTo: box.leadingAnchor, constant: 12),
            stack.trailingAnchor.constraint(lessThanOrEqualTo: box.trailingAnchor, constant: -10),
            stack.bottomAnchor.constraint(equalTo: box.bottomAnchor, constant: -10)
        ])
    }

    func set(value: String, detail: String) {
        valueLabel.stringValue = value
        detailLabel.stringValue = detail
    }
}

/// Horizontal proportion bar for Top apps.
private final class DashboardBarView: NSView {
    var fraction: Double = 0 { didSet { needsDisplay = true } }

    override func draw(_ dirtyRect: NSRect) {
        let track = NSBezierPath(roundedRect: bounds, xRadius: bounds.height / 2, yRadius: bounds.height / 2)
        NSColor.quaternaryLabelColor.setFill()
        track.fill()
        let width = max(bounds.height, bounds.width * CGFloat(min(1, max(0, fraction))))
        let fill = NSBezierPath(
            roundedRect: NSRect(x: 0, y: 0, width: width, height: bounds.height),
            xRadius: bounds.height / 2,
            yRadius: bounds.height / 2
        )
        NSColor.systemGreen.setFill()
        fill.fill()
    }
}

/// GitHub-style grid: one column per week (oldest left), one row per weekday, colored by words that day.
final class DashboardHeatmapView: NSView, NSViewToolTipOwner {
    static let weeks = 26
    private let cell: CGFloat = 11
    private let gap: CGFloat = 3
    private let topInset: CGFloat = 14
    private var columns: [[(day: Date, words: Int, dictations: Int)?]] = []
    private var maxWords = 1
    private var monthLabels: [(x: CGFloat, text: String)] = []

    override var isFlipped: Bool { true }

    override var intrinsicContentSize: NSSize {
        NSSize(width: CGFloat(Self.weeks) * (cell + gap), height: topInset + 7 * (cell + gap))
    }

    /// Returns totals for the displayed range.
    @discardableResult
    func update(days: [DashboardDay], now: Date = Date()) -> (activeDays: Int, words: Int) {
        let calendar = Calendar.current
        let today = calendar.startOfDay(for: now)
        let thisWeek = calendar.dateInterval(of: .weekOfYear, for: today)?.start ?? today
        guard let firstWeek = calendar.date(byAdding: .weekOfYear, value: -(Self.weeks - 1), to: thisWeek) else {
            return (0, 0)
        }
        var lookup: [Date: DashboardDay] = [:]
        for d in days where d.day >= firstWeek { lookup[d.day] = d }
        var cols: [[(day: Date, words: Int, dictations: Int)?]] = []
        var labels: [(x: CGFloat, text: String)] = []
        let monthFormatter = DateFormatter()
        monthFormatter.dateFormat = "MMM"
        var lastMonth = -1
        var active = 0
        var words = 0
        var maxW = 1
        for w in 0..<Self.weeks {
            var col: [(day: Date, words: Int, dictations: Int)?] = []
            guard let weekStart = calendar.date(byAdding: .weekOfYear, value: w, to: firstWeek) else { continue }
            let month = calendar.component(.month, from: weekStart)
            if month != lastMonth {
                labels.append((CGFloat(w) * (cell + gap), monthFormatter.string(from: weekStart)))
                lastMonth = month
            }
            for d in 0..<7 {
                guard let day = calendar.date(byAdding: .day, value: d, to: weekStart), day <= today else {
                    col.append(nil)
                    continue
                }
                let key = calendar.startOfDay(for: day)
                let entry = lookup[key]
                let wds = entry?.words ?? 0
                if let entry, entry.dictations > 0 { active += 1 }
                words += wds
                maxW = max(maxW, wds)
                col.append((key, wds, entry?.dictations ?? 0))
            }
            cols.append(col)
        }
        columns = cols
        maxWords = maxW
        monthLabels = labels
        removeAllToolTips()
        for (x, col) in columns.enumerated() {
            for (y, entry) in col.enumerated() where entry != nil {
                addToolTip(cellRect(x, y), owner: self, userData: nil)
            }
        }
        needsDisplay = true
        return (active, words)
    }

    private func cellRect(_ x: Int, _ y: Int) -> NSRect {
        NSRect(x: CGFloat(x) * (cell + gap), y: topInset + CGFloat(y) * (cell + gap), width: cell, height: cell)
    }

    private func color(for words: Int) -> NSColor {
        guard words > 0 else { return NSColor.quaternaryLabelColor }
        let ratio = Double(words) / Double(max(1, maxWords))
        let level: CGFloat
        switch ratio {
        case ..<0.25: level = 0.35
        case ..<0.5: level = 0.55
        case ..<0.75: level = 0.78
        default: level = 1.0
        }
        return NSColor.systemGreen.withAlphaComponent(level)
    }

    override func draw(_ dirtyRect: NSRect) {
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 9),
            .foregroundColor: NSColor.secondaryLabelColor
        ]
        for label in monthLabels {
            (label.text as NSString).draw(at: NSPoint(x: label.x, y: 0), withAttributes: attrs)
        }
        for (x, col) in columns.enumerated() {
            for (y, entry) in col.enumerated() {
                guard let entry else { continue }
                color(for: entry.words).setFill()
                NSBezierPath(roundedRect: cellRect(x, y), xRadius: 2, yRadius: 2).fill()
            }
        }
    }

    func view(_ view: NSView, stringForToolTip tag: NSView.ToolTipTag, point: NSPoint, userData data: UnsafeMutableRawPointer?) -> String {
        let x = Int(point.x / (cell + gap))
        let y = Int((point.y - topInset) / (cell + gap))
        guard x >= 0, x < columns.count, y >= 0, y < 7, let entry = columns[x][y] else { return "" }
        let date = DateFormatter.localizedString(from: entry.day, dateStyle: .medium, timeStyle: .none)
        return "\(date): \(DashboardPaneController.number(entry.words)) words, \(entry.dictations) dictations"
    }
}

private final class DashboardFlippedView: NSView {
    override var isFlipped: Bool { true }
}
