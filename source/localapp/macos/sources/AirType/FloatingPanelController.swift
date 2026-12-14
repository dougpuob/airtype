import AppKit
import ApplicationServices
import Combine
import SwiftUI

@MainActor
final class FloatingPanelController {
    // Tall enough that a quiet mic still draws a readable wave (the meter is only ~18pt in the old pill).
    // Each size includes FloatingPanelView.glowInset on every side (room for the recording glow), so the visible
    // rounded rectangle keeps the previous 220x56 / 300x56 / 380x90 dimensions.
    // Two rows: timer + waveform on top, the target app icon below. The extra height (+32pt visible) is added
    // upward: positioning puts the panel's bottom edge above the caret, so that edge stays where it was.
    // Width 236 = glow inset + padding + timer + waveform + the 18pt "previous input" slot on the right of the waveform.
    // Height 108 = 96 + 12 for the target app name under the icon.
    // Width 242 = 236 + left column 42 -> 48 + gap 6 -> 10 - left padding 8 -> 4, so the waveform keeps its 140pt.
    private let normalSize = NSSize(width: 242, height: 108)
    private let errorSize = NSSize(width: 308, height: 108)
    // localapp: wider panel that shows the streaming (partial) transcript under the timer row.
    private let textSize = NSSize(width: 388, height: 130)
    // Overlay text: up to `FloatingPanelModel.maxTextLines` lines. Past two lines the panel grows
    // upward (its bottom edge stays where the two-line panel ended) so the newest text stays visible.
    private let textFont = NSFont.systemFont(ofSize: 13, weight: .medium)
    private let textWidth: CGFloat = 380 - 28
    /// Bottom edge of the two-line live-text panel; live text grows upward from it.
    private var textAnchorBottom: CGFloat?
    private let configStore: ConfigStore
    private let onMove: (Double, Double) -> Void
    private let model = FloatingPanelModel()
    private lazy var panel: NSPanel = makePanel()
    private var cancellables = Set<AnyCancellable>()
    /// "Previous input" button clicked (recording only); the coordinator stops the recording and replays the last one.
    var onReplayPrevious: (() -> Void)?
    private weak var replayButton: ReplayButtonView?
    private var replayHint: NSPanel?

    init(configStore: ConfigStore, onMove: @escaping (Double, Double) -> Void) {
        self.configStore = configStore
        self.onMove = onMove
    }

    /// Remote engine in use: after the hotkey stop the waveform is removed (its area stays empty).
    func setRemoteEngine(_ remote: Bool) {
        model.remoteEngine = remote
    }

    func showPreparing(targetPID: pid_t? = nil) {
        remoteAnchor = nil
        panel.setContentSize(normalSize)
        model.reset()
        model.setTargetAppIcon(pid: targetPID)
        model.prepare()
        positionNearInsertionPoint(targetPID: targetPID)
        panel.orderFrontRegardless()
    }

    func showRecording(targetPID: pid_t? = nil, canReplayPrevious: Bool = false) {
        remoteAnchor = nil
        panel.setContentSize(normalSize)
        model.reset()
        model.setTargetAppIcon(pid: targetPID)
        model.canReplayPrevious = canReplayPrevious
        if !panel.isVisible {
            positionNearInsertionPoint(targetPID: targetPID)
        }
        panel.orderFrontRegardless()
        model.start()
    }

    func showTranscribing(targetPID: pid_t? = nil) {
        remoteAnchor = nil
        panel.setContentSize(normalSize)
        model.reset()
        model.setTargetAppIcon(pid: targetPID)
        model.transcribe()
        if !panel.isVisible {
            positionNearInsertionPoint(targetPID: targetPID)
        }
        panel.orderFrontRegardless()
    }

    func hide() {
        hideReplayHint()
        textAnchorBottom = nil
        remoteAnchor = nil
        model.stop()
        panel.orderOut(nil)
    }

    /// Bottom-left corner of the normal-size panel the remote preview grows from (nil = not captured yet).
    private var remoteAnchor: NSPoint?

    /// Remote ASR preview: the full text is shown under the top row, beside the target app icon; the waveform stays.
    /// The panel widens first (up to the max width), then wraps and grows taller upward (bottom edge fixed).
    /// Empty text returns to the normal size.
    func setRemotePreviewText(_ text: String) {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if remoteAnchor == nil || panel.frame.size == normalSize {
            remoteAnchor = panel.frame.origin
        }
        let visible = screenFrame(containing: NSPoint(x: panel.frame.midX, y: panel.frame.midY))
        let layout = RemotePreviewLayout.compute(text: text, font: textFont, baseSize: normalSize, visibleSize: visible.size)
        model.remotePreviewText = layout.displayText
        model.remotePreviewLineLimit = layout.lineLimit
        let size = layout.panelSize
        guard let anchor = remoteAnchor else { return }
        if size == normalSize { remoteAnchor = nil }
        guard panel.frame.size != size else { return }
        // Left edge and bottom edge stay where the normal panel was, so growth goes right and upward.
        var frame = NSRect(origin: anchor, size: size)
        if frame.maxX > visible.maxX { frame.origin.x = visible.maxX - frame.width }
        if frame.minX < visible.minX { frame.origin.x = visible.minX }
        if frame.maxY > visible.maxY { frame.origin.y = visible.maxY - frame.height }
        if frame.minY < visible.minY { frame.origin.y = visible.minY }
        panel.setFrame(frame, display: true)
    }

    /// localapp: show the live transcript; the panel grows upward (bottom edge fixed) while resizing.
    func setPartialText(_ text: String) {
        model.partialText = text
        guard !text.isEmpty else {
            textAnchorBottom = nil
            resizeKeepingBottom(to: normalSize)
            return
        }
        let lines = lineCount(for: FloatingPanelModel.displayText(text))
        let lineHeight = ceil(textFont.ascender - textFont.descender + textFont.leading) + 1
        let extra = CGFloat(max(0, lines - 2)) * lineHeight
        let size = NSSize(width: textSize.width, height: textSize.height + extra)
        if textAnchorBottom == nil || panel.frame.size == normalSize {
            textAnchorBottom = panel.frame.minY
        }
        guard let bottom = textAnchorBottom, panel.frame.size != size else { return }
        // Bottom stays where the panel without live text sat (above the caret), so extra lines grow upward.
        var frame = NSRect(x: panel.frame.midX - size.width / 2, y: bottom, width: size.width, height: size.height)
        let visible = screenFrame(containing: NSPoint(x: panel.frame.midX, y: panel.frame.midY))
        if frame.maxY > visible.maxY { frame.origin.y = visible.maxY - frame.height }
        if frame.minY < visible.minY { frame.origin.y = visible.minY }
        frame.origin.x = min(max(frame.origin.x, visible.minX), visible.maxX - frame.width)
        panel.setFrame(frame, display: true)
    }

    private func lineCount(for text: String) -> Int {
        let rect = (text as NSString).boundingRect(
            with: NSSize(width: textWidth, height: .greatestFiniteMagnitude),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            attributes: [.font: textFont]
        )
        let lineHeight = textFont.ascender - textFont.descender + textFont.leading
        let lines = Int(ceil(rect.height / max(1, lineHeight) - 0.05))
        return min(FloatingPanelModel.maxTextLines, max(1, lines))
    }

    /// localapp: recording stopped, flushing the last chunk through Nemotron.
    func showFinalizing() {
        model.finalize()
        panel.orderFrontRegardless()
    }

    /// localapp: a failed remote ASR request is being retried (attempt 1...3).
    func showRetry(_ attempt: Int) {
        // Keeps the request timer counting (it used to show "Retry N").
        model.finalize()
        panel.orderFrontRegardless()
    }

    private func resizeKeepingBottom(to size: NSSize) {
        guard panel.frame.size != size else { return }
        let top = panel.frame.minY + size.height
        let centerX = panel.frame.midX
        let frame = NSRect(x: centerX - size.width / 2, y: top - size.height, width: size.width, height: size.height)
        panel.setFrame(frame, display: true)
    }

    func showMicrophoneError(_ message: String) {
        panel.setContentSize(errorSize)
        model.setTargetAppIcon(pid: NSWorkspace.shared.frontmostApplication?.processIdentifier)
        model.showError(message)
        positionPanel()
        panel.orderFrontRegardless()
    }

    func clearMicrophoneError() {
        guard model.errorText != nil else { return }
        hide()
    }

    func setLevel(_ level: Double) {
        model.setLevel(level)
    }

    func applyConfig() {
        if panel.isVisible {
            positionPanel()
        }
    }

    /// Hover hint "Apply Previous Input Voice": a small borderless child window above the button, so it is not
    /// clipped by the panel and does not change the panel layout. It ignores mouse events and never takes focus.
    private func showReplayHint() {
        guard let button = replayButton, !button.isHidden, let buttonWindow = button.window else { return }
        let label = NSTextField(labelWithString: "Apply Previous Input Voice")
        label.font = .systemFont(ofSize: 11, weight: .medium)
        label.textColor = .white
        label.sizeToFit()
        let padX: CGFloat = 8, padY: CGFloat = 4
        let size = NSSize(width: ceil(label.frame.width) + padX * 2, height: ceil(label.frame.height) + padY * 2)
        let hint: NSPanel
        if let existing = replayHint {
            hint = existing
        } else {
            hint = NSPanel(
                contentRect: NSRect(origin: .zero, size: size),
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            hint.isOpaque = false
            hint.backgroundColor = .clear
            hint.hasShadow = true
            hint.ignoresMouseEvents = true
            hint.hidesOnDeactivate = false
            hint.isReleasedWhenClosed = false
            hint.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
            hint.level = NSWindow.Level(rawValue: NSWindow.Level.statusBar.rawValue + 1)
            let background = NSView(frame: NSRect(origin: .zero, size: size))
            background.wantsLayer = true
            background.layer?.backgroundColor = NSColor(calibratedWhite: 0.12, alpha: 0.96).cgColor
            background.layer?.cornerRadius = 6
            background.layer?.borderWidth = 1
            background.layer?.borderColor = NSColor.white.withAlphaComponent(0.18).cgColor
            hint.contentView = background
            replayHint = hint
        }
        hint.contentView?.subviews.forEach { $0.removeFromSuperview() }
        label.frame.origin = NSPoint(x: padX, y: padY)
        hint.contentView?.addSubview(label)
        hint.contentView?.frame = NSRect(origin: .zero, size: size)

        let buttonRect = buttonWindow.convertToScreen(button.convert(button.bounds, to: nil))
        var origin = NSPoint(x: buttonRect.midX - size.width / 2, y: buttonRect.maxY + 6)
        if let screen = NSScreen.screens.first(where: { $0.frame.intersects(buttonRect) }) ?? NSScreen.main {
            let visible = screen.visibleFrame
            if origin.y + size.height > visible.maxY { origin.y = buttonRect.minY - size.height - 6 }
            origin.x = min(max(origin.x, visible.minX + 2), visible.maxX - size.width - 2)
        }
        hint.setFrame(NSRect(origin: origin, size: size), display: true)
        hint.orderFrontRegardless()
    }

    private func hideReplayHint() {
        replayHint?.orderOut(nil)
    }

    private func makePanel() -> NSPanel {
        let rootView = FloatingPanelView(model: model)
            .frame(maxWidth: .infinity, maxHeight: .infinity)

        let panel = MovablePanel(
            contentRect: NSRect(origin: .zero, size: normalSize),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.level = .statusBar
        panel.backgroundColor = .clear
        panel.isOpaque = false
        panel.hasShadow = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        // Container: SwiftUI content + an AppKit "previous input" button on top (top-right). The button is a real
        // NSView so its click is handled here, never starts a panel drag, and never activates the app.
        let container = NSView(frame: NSRect(origin: .zero, size: normalSize))
        let hosting = NSHostingView(rootView: rootView)
        hosting.frame = container.bounds
        hosting.autoresizingMask = [.width, .height]
        container.addSubview(hosting)
        let button = ReplayButtonView(frame: NSRect(
            x: normalSize.width - FloatingPanelView.replayRightInset - FloatingPanelView.replaySlot,
            y: normalSize.height - FloatingPanelView.replayTopInset - FloatingPanelView.replaySlot,
            width: FloatingPanelView.replaySlot,
            height: FloatingPanelView.replaySlot
        ))
        // Pinned to the top-right corner when the panel is resized (live text grows the panel upward).
        button.autoresizingMask = [.minXMargin, .minYMargin]
        button.isHidden = true
        button.onClick = { [weak self] in
            self?.hideReplayHint()
            self?.onReplayPrevious?()
        }
        button.onHoverChange = { [weak self] hovering in
            if hovering { self?.showReplayHint() } else { self?.hideReplayHint() }
        }
        container.addSubview(button)
        replayButton = button
        panel.contentView = container
        // Visible only while recording, with a previous recording available, and no error shown.
        model.$isRecording
            .combineLatest(model.$canReplayPrevious, model.$errorText)
            .map { recording, canReplay, error in recording && canReplay && error == nil }
            .removeDuplicates()
            .sink { [weak self, weak button] visible in
                button?.isHidden = !visible
                if !visible { self?.hideReplayHint() }
            }
            .store(in: &cancellables)
        // Pill is always movable; drag updates saved position ratios used as insertion-point fallback.
        panel.onDrag = { [weak self] frame in
            self?.save(frame: frame)
        }
        panel.canDrag = { true }
        return panel
    }

    private func positionPanel() {
        let desktop = desktopFrame()
        let center = savedRatioCenter()
        let origin = NSPoint(x: center.x - panel.frame.width / 2, y: center.y - panel.frame.height / 2)
        panel.setFrameOrigin(clamped(origin, desktop: desktop))
    }

    /// Place the pill near the text insertion point of the target app.
    /// Never uses the mouse location. Manual/fixed ratio placement remains `positionPanel()`
    /// (mic errors / applyConfig / unlocked drag).
    private func positionNearInsertionPoint(targetPID: pid_t?) {
        // Ensure we have a real size before clamping (setContentSize can lag frame.size).
        if panel.frame.width < 8 || panel.frame.height < 8 {
            panel.setContentSize(normalSize)
        }
        let panelSize = panel.frame.size.width >= 8 ? panel.frame.size : normalSize

        let anchor = InsertionPointLocator.resolve(targetPID: targetPID) { [weak self] in
            guard let self else { return .zero }
            return self.savedRatioCenter()
        }
        let visible = visibleFrame(containingRect: anchor.rect, fallbackPoint: anchor.point)
        let origin: NSPoint
        if anchor.source == .savedRatio {
            origin = NSPoint(
                x: anchor.point.x - panelSize.width / 2,
                y: anchor.point.y - panelSize.height / 2
            )
        } else {
            origin = InsertionPointLocator.panelOrigin(
                forCaretRect: anchor.rect,
                panelSize: panelSize,
                visibleFrame: visible
            )
        }
        let clampedOrigin = clamped(origin, desktop: visible, size: panelSize)
        panel.setFrame(NSRect(origin: clampedOrigin, size: panelSize), display: true)
        let a = anchor.rect
        let v = visible
        let screensDesc = NSScreen.screens.enumerated().map { idx, s in
            let f = s.frame
            return String(format: "[%d:%@ %.0f,%.0f %.0fx%.0f@%.0fx]", idx, s.localizedName as CVarArg, f.origin.x, f.origin.y, f.width, f.height, s.backingScaleFactor)
        }.joined(separator: " ")
        Logger.shared.log(
            "Floating pill positioned: source=\(anchor.source.rawValue), "
            + "target_pid=\(targetPID.map(String.init) ?? "none"), "
            + "ax_trusted=\(AXIsProcessTrusted()), "
            + String(format: "anchor=(%.1f,%.1f %.1fx%.1f), ", a.origin.x, a.origin.y, a.width, a.height)
            + String(format: "visible=(%.1f,%.1f %.1fx%.1f), ", v.origin.x, v.origin.y, v.width, v.height)
            + String(format: "origin=(%.1f,%.1f), ", clampedOrigin.x, clampedOrigin.y)
            + "screens=\(screensDesc), "
            + "detail=\(anchor.detail)"
        )
    }

    private func visibleFrame(containingRect rect: NSRect, fallbackPoint: NSPoint) -> NSRect {
        let center = NSPoint(x: rect.midX, y: rect.midY)
        if let screen = NSScreen.screens.first(where: { $0.frame.insetBy(dx: -2, dy: -2).contains(center) }) {
            return screen.visibleFrame
        }
        if let screen = NSScreen.screens.first(where: { $0.frame.intersects(rect.insetBy(dx: -2, dy: -2)) }) {
            return screen.visibleFrame
        }
        return screenFrame(containing: fallbackPoint)
    }

    private func savedRatioCenter() -> NSPoint {
        let desktop = desktopFrame()
        let x = desktop.minX + desktop.width * configStore.config.floatingDialog.positionXRatio
        let y = desktop.minY + desktop.height * configStore.config.floatingDialog.positionYRatio
        return NSPoint(x: x, y: y)
    }

    private func save(frame: NSRect) {
        let desktop = desktopFrame()
        let center = NSPoint(x: frame.midX, y: frame.midY)
        let xRatio = (center.x - desktop.minX) / max(1, desktop.width)
        let yRatio = (center.y - desktop.minY) / max(1, desktop.height)
        onMove(xRatio, yRatio)
    }

    private func desktopFrame() -> NSRect {
        NSScreen.screens
            .map(\.frame)
            .reduce(NSScreen.main?.frame ?? .zero) { $0.union($1) }
    }

    private func screenFrame(containing point: NSPoint) -> NSRect {
        NSScreen.screens.first { $0.frame.contains(point) }?.visibleFrame
            ?? NSScreen.main?.visibleFrame
            ?? desktopFrame()
    }

    private func clamped(_ point: NSPoint, desktop: NSRect, size: NSSize? = nil) -> NSPoint {
        let sz = size ?? panel.frame.size
        return NSPoint(
            x: min(max(point.x, desktop.minX), max(desktop.minX, desktop.maxX - sz.width)),
            y: min(max(point.y, desktop.minY), max(desktop.minY, desktop.maxY - sz.height))
        )
    }
}

/// Size of the floating panel for a remote ASR preview text (pure computation, also used by --selftest-panel-layout).
/// 1. Text fits beside the icon at the normal width -> normal size.
/// 2. Otherwise widen, one line, up to max width = min(2 x normal width, 60% of the visible screen width).
/// 3. Otherwise max width, wrap, grow the height (one extra line per wrapped line) up to 50% of the visible screen
///    height; past that only the tail lines are shown.
struct RemotePreviewLayout {
    var panelSize: NSSize
    var lines: Int
    var lineLimit: Int?
    var displayText: String
    var textWidth: CGFloat
    var maxWidth: CGFloat

    /// glowInset 4 + horizontal padding 8 on each side, plus the leading inset of the text (timer slot + spacing).
    static let horizontalChrome: CGFloat = FloatingPanelView.glowInset * 2
        + FloatingPanelView.contentLeadingPadding + FloatingPanelView.contentTrailingPadding
    static let textLeadingInset: CGFloat = FloatingPanelView.timerSlotWidth + FloatingPanelView.leftColumnGap
    static let textTrailingInset: CGFloat = 6
    static let widthSlack: CGFloat = 6
    static let maxWidthFactor: CGFloat = 2
    static let maxWidthScreenFraction: CGFloat = 0.6
    static let maxHeightScreenFraction: CGFloat = 0.5
    /// Height of the icon row (target app icon + its name), which the first text line shares.
    static let iconRowHeight: CGFloat = 40

    static func textAreaWidth(panelWidth: CGFloat) -> CGFloat {
        panelWidth - horizontalChrome - textLeadingInset - textTrailingInset
    }

    static func compute(text: String, font: NSFont, baseSize: NSSize, visibleSize: NSSize) -> RemotePreviewLayout {
        let maxWidth = max(baseSize.width, min(baseSize.width * maxWidthFactor, visibleSize.width * maxWidthScreenFraction))
        let baseTextWidth = textAreaWidth(panelWidth: baseSize.width)
        guard !text.isEmpty else {
            return RemotePreviewLayout(panelSize: baseSize, lines: 0, lineLimit: nil, displayText: "",
                                       textWidth: baseTextWidth, maxWidth: maxWidth)
        }
        let oneLine = ceil((text as NSString).size(withAttributes: [.font: font]).width) + widthSlack
        if oneLine <= baseTextWidth {
            return RemotePreviewLayout(panelSize: baseSize, lines: 1, lineLimit: nil, displayText: text,
                                       textWidth: baseTextWidth, maxWidth: maxWidth)
        }
        let neededWidth = baseSize.width + (oneLine - baseTextWidth)
        if neededWidth <= maxWidth {
            let width = ceil(neededWidth)
            return RemotePreviewLayout(panelSize: NSSize(width: width, height: baseSize.height), lines: 1, lineLimit: nil,
                                       displayText: text, textWidth: textAreaWidth(panelWidth: width), maxWidth: maxWidth)
        }
        let width = floor(maxWidth)
        let textWidth = textAreaWidth(panelWidth: width)
        let lineHeight = ceil(font.ascender - font.descender + font.leading) + 1
        let rect = (text as NSString).boundingRect(
            with: NSSize(width: textWidth - widthSlack, height: .greatestFiniteMagnitude),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            attributes: [.font: font]
        )
        let lines = max(1, Int(ceil(rect.height / max(1, lineHeight) - 0.05)))
        let maxHeight = max(baseSize.height, visibleSize.height * maxHeightScreenFraction)
        let maxLines = max(1, Int(floor((maxHeight - baseSize.height + iconRowHeight) / lineHeight)))
        let shown = min(lines, maxLines)
        // The text is top-aligned beside the icon column, which is iconRowHeight (40pt) tall and holds the first
        // two lines (16pt each in SwiftUI). Only the part of the text taller than that column needs extra height;
        // adding (shown - 1) lines left about one empty line under the text once it wrapped to two lines.
        let height = baseSize.height + max(0, CGFloat(shown) * lineHeight - iconRowHeight)
        return RemotePreviewLayout(
            panelSize: NSSize(width: width, height: height), lines: lines,
            lineLimit: lines > maxLines ? maxLines : nil,
            displayText: text, textWidth: textWidth, maxWidth: maxWidth
        )
    }
}

final class FloatingPanelModel: ObservableObject {
    @Published var elapsedText = "00:00"
    @Published var transcribingDots = ""
    /// Recent mic levels, oldest first. Kept longer than the normal panel shows (24 bars) so a wider panel can show
    /// a longer stretch of history with the same bar size instead of stretching the bars.
    static let levelHistoryCount = 200
    @Published var levels = Array(repeating: 0.02, count: FloatingPanelModel.levelHistoryCount)
    @Published var errorText: String?
    @Published var isTranscribing = false
    @Published var partialText = ""
    /// Remote ASR preview text shown under the top row, beside the target app icon. Empty = no text.
    @Published var remotePreviewText = ""
    /// Set only when the text is taller than the height cap: show this many tail lines.
    @Published var remotePreviewLineLimit: Int?
    /// The selected ASR engine is Remote.
    @Published var remoteEngine = false
    /// True only while audio is being captured; drives the light that travels around the panel border.
    @Published var isRecording = false
    /// A previous recording exists (shows the "previous input" button while recording).
    @Published var canReplayPrevious = false
    /// Icon of the app that was frontmost when the dictation started (nil = no icon row content).
    @Published var targetAppIcon: NSImage?
    /// Name of that app, shown under its icon.
    @Published var targetAppName = ""

    func setTargetAppIcon(pid: pid_t?) {
        guard let pid, let app = NSRunningApplication(processIdentifier: pid) else {
            targetAppIcon = nil
            targetAppName = ""
            return
        }
        targetAppName = app.localizedName ?? app.bundleIdentifier ?? ""
        if let icon = app.icon {
            targetAppIcon = icon
        } else if let bundleID = app.bundleIdentifier,
                  let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) {
            targetAppIcon = NSWorkspace.shared.icon(forFile: url.path)
        } else {
            targetAppIcon = nil
        }
    }

    static let maxTextLines = 5
    /// Tail of the transcript shown in the overlay (head-truncated past `maxTextLines`).
    static func displayText(_ text: String) -> String { String(text.suffix(220)) }

    private var startedAt = Date()
    private var timer: Timer?
    /// True from the moment recording stops / the ASR request starts until the panel is reset or hidden.
    private var countingRequest = false

    /// Recording timer: recording duration.
    func start() {
        isRecording = true
        isTranscribing = false
        transcribingDots = ""
        startedAt = Date()
        elapsedText = "00:00"
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            self?.tick()
        }
    }

    func prepare() {
        countingRequest = false
        isRecording = false
        isTranscribing = false
        transcribingDots = ""
        timer?.invalidate()
        timer = nil
        elapsedText = "..."
        levels = Array(repeating: 0.02, count: Self.levelHistoryCount)
    }

    func transcribe() {
        isRecording = false
        isTranscribing = true
        transcribingDots = ""
        startRequestTimer()
        levels = Array(repeating: 0.02, count: Self.levelHistoryCount)
    }

    /// Request timer: resets to 00:00 when transcription / the ASR request starts and counts until the panel is
    /// hidden (result delivered) or reset. Retries keep counting instead of restarting.
    private func startRequestTimer() {
        guard !countingRequest else { return }
        countingRequest = true
        startedAt = Date()
        elapsedText = "00:00"
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            self?.tick()
        }
    }

    func showError(_ message: String) {
        countingRequest = false
        isRecording = false
        isTranscribing = false
        transcribingDots = ""
        timer?.invalidate()
        timer = nil
        errorText = message
        levels = Array(repeating: 0.02, count: Self.levelHistoryCount)
    }

    func stop() {
        countingRequest = false
        timer?.invalidate()
        timer = nil
        reset()
    }

    func finalize() {
        isRecording = false
        isTranscribing = true
        transcribingDots = ""
        startRequestTimer()
    }

    func reset() {
        countingRequest = false
        isRecording = false
        canReplayPrevious = false
        partialText = ""
        remotePreviewText = ""
        remotePreviewLineLimit = nil
        isTranscribing = false
        transcribingDots = ""
        errorText = nil
        elapsedText = "00:00"
        levels = Array(repeating: 0.02, count: Self.levelHistoryCount)
    }

    func setLevel(_ level: Double) {
        let clipped = min(1.0, max(0.02, level))
        levels = Array(levels.dropFirst()) + [clipped]
    }

    private func tick() {
        let elapsed = Int(Date().timeIntervalSince(startedAt))
        elapsedText = String(format: "%02d:%02d", elapsed / 60, elapsed % 60)
    }
}

struct FloatingPanelView: View {
    @ObservedObject var model: FloatingPanelModel

    var body: some View {
        Group {
            if let errorText = model.errorText {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 6) {
                        Image(systemName: "exclamationmark.triangle.fill")
                        Text(errorText)
                            .lineLimit(1)
                    }
                    .font(.system(size: 12, weight: .bold, design: .default))
                    .foregroundStyle(.red)
                    targetAppIconView
                }
            } else {
              VStack(alignment: .leading, spacing: 2) {
                // Same row in every state (preparing, recording, transcribing, finalizing, retry): the timer slot has a
                // fixed width and the waveform stays in place (resting bars once recording stops), so the app icon
                // below never moves when the recording is sent.
                HStack(spacing: Self.leftColumnGap) {
                    Text(model.elapsedText)
                        .font(.system(size: 12, weight: .bold, design: .default))
                        .monospacedDigit()
                        .foregroundStyle(.white)
                        .lineLimit(1)
                        // Centred in the left column, on the same centre line as the app icon and name below.
                        .frame(width: Self.timerSlotWidth, alignment: .center)

                    // Always shown while recording (and while preparing). After the hotkey stop (waiting for ASR) the
                    // waveform is removed and this 38pt-high area stays empty, so the row height does not change.
                    Group {
                        if model.isTranscribing && model.remoteEngine {
                            Color.clear
                        } else {
                            WaveformView(levels: model.levels, color: phaseColor)
                        }
                    }
                    .frame(minWidth: 140, maxWidth: .infinity)
                    .frame(height: 38)

                    // Room for the AppKit "previous input" button (see makePanel); always reserved.
                    Color.clear.frame(width: Self.replaySlot, height: Self.replaySlot)
                }
                // Target app icon on the left; the remote ASR preview text beside it, starting under the waveform.
                HStack(alignment: .top, spacing: 0) {
                    if model.remotePreviewText.isEmpty {
                        targetAppIconView
                    } else {
                        targetAppIconOnly
                    }
                    if !model.remotePreviewText.isEmpty {
                        Text(model.remotePreviewText)
                            .font(.system(size: 13, weight: .medium))
                            .foregroundStyle(.white)
                            .lineLimit(model.remotePreviewLineLimit)
                            .truncationMode(.head)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.leading, Self.leftColumnGap)
                            .padding(.trailing, RemotePreviewLayout.textTrailingInset)
                    }
                }
                if !model.partialText.isEmpty {
                    Text(FloatingPanelModel.displayText(model.partialText))
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(.white)
                        .lineLimit(FloatingPanelModel.maxTextLines)
                        .truncationMode(.head)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 6)
                }
              }
            }
        }
        .padding(.leading, Self.contentLeadingPadding)
        .padding(.trailing, Self.contentTrailingPadding)
        .padding(.vertical, 6)
        // Normal content is top-aligned (so the button above lines up with the timer row); errors stay centred.
        .padding(.top, model.errorText == nil ? Self.contentTopNudge : 0)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: model.errorText == nil ? .topLeading : .center)
        .background(
            RoundedRectangle(cornerRadius: Self.cornerRadius, style: .continuous)
                .fill(Color(red: 0.09, green: 0.11, blue: 0.13))
        )
        .overlay(
            RoundedRectangle(cornerRadius: Self.cornerRadius, style: .continuous)
                .stroke(
                    model.errorText == nil
                        ? phaseColor.opacity(isGlowing ? 0.9 : 1)
                        : .red,
                    lineWidth: 1
                )
        )
        .overlay {
            if isGlowing {
                RecordingGlowBorder(cornerRadius: Self.cornerRadius, color: phaseColor)
                    .transition(.opacity)
            }
        }
        .animation(.easeInOut(duration: 0.25), value: model.isRecording)
        .animation(.easeInOut(duration: 0.25), value: model.isTranscribing)
        // Room for the outer glow inside the borderless (transparent) window.
        .padding(Self.glowInset)
    }

    /// Colour per phase: blue from the moment the panel opens and while recording (same as the menu-bar icon), green once the audio is sent to ASR.
    private var phaseColor: Color { model.isTranscribing ? PanelPhaseColor.asr : PanelPhaseColor.recording }

    /// The travelling light runs while recording and while waiting for ASR.
    private var isGlowing: Bool { (model.isRecording || model.isTranscribing) && model.errorText == nil }

    /// Target app icon column: exactly as wide as the timer slot, so the 28x28 icon is centred between the timer's
    /// left and right edges; the app name sits under it, centred, and is cut with "…" when wider than the timer slot.
    @ViewBuilder
    private var targetAppIconOnly: some View {
        VStack(spacing: 1) {
            Group {
                if let icon = model.targetAppIcon {
                    Image(nsImage: icon)
                        .resizable()
                        .interpolation(.high)
                        .aspectRatio(contentMode: .fit)
                } else {
                    Color.clear
                }
            }
            .frame(width: 28, height: 28)
            Text(model.targetAppName)
                .font(.system(size: 9, weight: .medium))
                .foregroundStyle(.white.opacity(0.75))
                .lineLimit(1)
                .truncationMode(.tail)
                .frame(width: Self.timerSlotWidth, height: 11)
        }
        .frame(width: Self.timerSlotWidth)
    }

    /// Target app icon column under the timer row. Keeps the row's height when there is no icon, so the layout is stable.
    @ViewBuilder
    private var targetAppIconView: some View {
        targetAppIconOnly
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    /// Rounded rectangle (was a 28pt capsule).
    static let cornerRadius: CGFloat = 12
    static let glowInset: CGFloat = 4
    /// "Previous input" button: size, and its distance from the panel's right / top edge. The timer/waveform row is
    /// 38pt tall and starts glowInset + 6 (padding) + contentTopNudge from the top, so the button is centred on it.
    static let replaySlot: CGFloat = 18
    /// Fixed width of the timer text ("00:00" or "..." while preparing). 48 (was 42) gives "00:00" more room.
    static let timerSlotWidth: CGFloat = 48
    /// Left column moved closer to the panel's left edge (was 8, same as the right).
    static let contentLeadingPadding: CGFloat = 4
    static let contentTrailingPadding: CGFloat = 8
    /// Gap between the left column (timer / icon / app name) and the waveform and preview text (was 6).
    static let leftColumnGap: CGFloat = 10
    static let contentTopNudge: CGFloat = 4
    static let replayRightInset: CGFloat = glowInset + 8
    static let replayTopInset: CGFloat = glowInset + 6 + contentTopNudge + (38 - replaySlot) / 2
}

/// Small icon-only button at the top-right of the floating panel (tooltip "previous input").
/// Handles its own mouse events: first click works without activating AirType, and it never moves the panel.
final class ReplayButtonView: NSView {
    var onClick: (() -> Void)?
    var onHoverChange: ((Bool) -> Void)?
    private let imageView = NSImageView()
    private var hovering = false { didSet { updateAppearance() } }
    private var pressing = false { didSet { updateAppearance() } }

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.cornerRadius = frameRect.width / 2
        // No NSView toolTip: it does not show on this non-key, nonactivating panel. The controller shows a custom hint.
        setAccessibilityLabel("Apply Previous Input Voice")
        let config = NSImage.SymbolConfiguration(pointSize: 11, weight: .semibold)
        imageView.image = NSImage(systemSymbolName: "arrow.uturn.backward", accessibilityDescription: "previous input")?
            .withSymbolConfiguration(config)
        imageView.imageScaling = .scaleProportionallyDown
        imageView.frame = bounds
        imageView.autoresizingMask = [.width, .height]
        addSubview(imageView)
        addTrackingArea(NSTrackingArea(
            rect: .zero,
            options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
            owner: self,
            userInfo: nil
        ))
        updateAppearance()
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override var acceptsFirstResponder: Bool { false }
    override var mouseDownCanMoveWindow: Bool { false }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    // The image view must not swallow clicks.
    override func hitTest(_ point: NSPoint) -> NSView? { !isHidden && frame.contains(point) ? self : nil }

    override func mouseEntered(with event: NSEvent) { hovering = true; onHoverChange?(true) }
    override func mouseExited(with event: NSEvent) { hovering = false; pressing = false; onHoverChange?(false) }
    override func mouseDown(with event: NSEvent) { pressing = true }
    override func mouseUp(with event: NSEvent) {
        let inside = bounds.contains(convert(event.locationInWindow, from: nil))
        pressing = false
        if inside {
            onHoverChange?(false)
            onClick?()
        }
    }

    private func updateAppearance() {
        imageView.contentTintColor = NSColor.white.withAlphaComponent(hovering || pressing ? 1.0 : 0.7)
        let fill: CGFloat = pressing ? 0.28 : (hovering ? 0.16 : 0)
        layer?.backgroundColor = NSColor.white.withAlphaComponent(fill).cgColor
    }
}

enum PanelPhaseColor {
    /// Recording blue: same as the menu-bar icon blue (AirTypeIcon.recordingBlue), drawn nearly opaque.
    static let recording = Color(red: 0.34, green: 0.74, blue: 1.0)
    static let asr = Color(red: 0.33, green: 0.91, blue: 0.60)
}

/// A light that travels around the rounded-rect border while recording: a rotating angular gradient
/// stroked along the shape, plus a blurred copy for the soft glow. TimelineView only ticks while it is on screen.
struct RecordingGlowBorder: View {
    let cornerRadius: CGFloat
    /// Seconds per lap.
    var period: Double = 4.8

    /// Same blue as the menu-bar icon while recording (AirTypeIcon.recordingBlue).
    var color: Color = PanelPhaseColor.recording

    var body: some View {
        TimelineView(.animation) { context in
            let t = context.date.timeIntervalSinceReferenceDate
            let phase = t.truncatingRemainder(dividingBy: period) / period
            let gradient = AngularGradient(
                gradient: Gradient(stops: [
                    .init(color: color.opacity(0), location: 0.0),
                    .init(color: color.opacity(0), location: 0.62),
                    .init(color: color.opacity(0.95), location: 0.86),
                    .init(color: .white, location: 0.97),
                    .init(color: color.opacity(0), location: 1.0)
                ]),
                center: .center,
                angle: .degrees(phase * 360)
            )
            let shape = RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
            ZStack {
                shape.stroke(gradient, lineWidth: 6).blur(radius: 5)
                shape.stroke(gradient, lineWidth: 1.8)
            }
        }
        .allowsHitTesting(false)
    }
}

struct WaveformView: View {
    let levels: [Double]
    var color: Color = PanelPhaseColor.asr

    /// Fixed bar size: the normal 140pt waveform holds exactly 24 bars. A wider waveform shows more (older) bars
    /// instead of making each bar wider.
    static let spacing: CGFloat = 2
    static let barWidth: CGFloat = (140 - 2 * 23) / 24

    var body: some View {
        GeometryReader { geometry in
            let pitch = Self.barWidth + Self.spacing
            let fit = max(1, Int((geometry.size.width + Self.spacing) / pitch))
            let shown = Array(levels.suffix(fit))
            HStack(alignment: .center, spacing: Self.spacing) {
                ForEach(Array(shown.enumerated()), id: \.offset) { _, level in
                    RoundedRectangle(cornerRadius: 1.5)
                        .fill(color)
                        .frame(width: Self.barWidth, height: barHeight(level, maxHeight: geometry.size.height))
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)
        }
    }

    /// Quiet mics sit near the bottom of the 0...1 meter. Square-root stretches that
    /// range so the bars move without changing the level used for recording.
    private func barHeight(_ level: Double, maxHeight: CGFloat) -> CGFloat {
        let clamped = min(1, max(0, level))
        return max(3, maxHeight * CGFloat(pow(clamped, 0.5)))
    }
}

final class MovablePanel: NSPanel {
    var onDrag: ((NSRect) -> Void)?
    var canDrag: (() -> Bool)?

    private var dragOffset = NSPoint.zero
    private var dragging = false

    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    override func mouseDown(with event: NSEvent) {
        guard canDrag?() ?? false else { return }
        dragging = true
        let location = event.locationInWindow
        dragOffset = NSPoint(x: location.x, y: frame.height - location.y)
    }

    override func mouseDragged(with event: NSEvent) {
        guard dragging else { return }
        let point = NSEvent.mouseLocation
        setFrameOrigin(NSPoint(x: point.x - dragOffset.x, y: point.y - (frame.height - dragOffset.y)))
        onDrag?(frame)
    }

    override func mouseUp(with event: NSEvent) {
        if dragging {
            dragging = false
            onDrag?(frame)
        }
    }
}
