import AppKit
import ApplicationServices
import SwiftUI

@MainActor
final class FloatingPanelController {
    // Tall enough that a quiet mic still draws a readable wave (the meter is only ~18pt in the old pill).
    // Each size includes FloatingPanelView.glowInset on every side (room for the recording glow), so the visible
    // rounded rectangle keeps the previous 220x56 / 300x56 / 380x90 dimensions.
    private let normalSize = NSSize(width: 228, height: 64)
    private let errorSize = NSSize(width: 308, height: 64)
    // localapp: wider panel that shows the streaming (partial) transcript under the timer row.
    private let textSize = NSSize(width: 388, height: 98)
    // Overlay text: up to `FloatingPanelModel.maxTextLines` lines. Past two lines the panel grows
    // upward (its bottom edge stays where the two-line panel ended) so the newest text stays visible.
    private let textFont = NSFont.systemFont(ofSize: 13, weight: .medium)
    private let textWidth: CGFloat = 380 - 28
    private var textAnchorTop: CGFloat?
    private let configStore: ConfigStore
    private let onMove: (Double, Double) -> Void
    private let model = FloatingPanelModel()
    private lazy var panel: NSPanel = makePanel()

    init(configStore: ConfigStore, onMove: @escaping (Double, Double) -> Void) {
        self.configStore = configStore
        self.onMove = onMove
    }

    func showPreparing(targetPID: pid_t? = nil) {
        panel.setContentSize(normalSize)
        model.reset()
        model.prepare()
        positionNearInsertionPoint(targetPID: targetPID)
        panel.orderFrontRegardless()
    }

    func showRecording(targetPID: pid_t? = nil) {
        panel.setContentSize(normalSize)
        model.reset()
        if !panel.isVisible {
            positionNearInsertionPoint(targetPID: targetPID)
        }
        panel.orderFrontRegardless()
        model.start()
    }

    func showTranscribing(targetPID: pid_t? = nil) {
        panel.setContentSize(normalSize)
        model.reset()
        model.transcribe()
        if !panel.isVisible {
            positionNearInsertionPoint(targetPID: targetPID)
        }
        panel.orderFrontRegardless()
    }

    func hide() {
        textAnchorTop = nil
        model.stop()
        panel.orderOut(nil)
    }

    /// localapp: show the live transcript; keeps the panel's top edge fixed while resizing.
    func setPartialText(_ text: String) {
        model.partialText = text
        guard !text.isEmpty else {
            textAnchorTop = nil
            resizeKeepingTop(to: normalSize)
            return
        }
        let lines = lineCount(for: FloatingPanelModel.displayText(text))
        let lineHeight = ceil(textFont.ascender - textFont.descender + textFont.leading) + 1
        let extra = CGFloat(max(0, lines - 2)) * lineHeight
        let size = NSSize(width: textSize.width, height: textSize.height + extra)
        if textAnchorTop == nil || panel.frame.size == normalSize {
            textAnchorTop = panel.frame.maxY
        }
        guard let anchorTop = textAnchorTop, panel.frame.size != size else { return }
        // <= 2 lines: top stays put. > 2 lines: bottom stays where the two-line panel ended,
        // so the whole window moves up instead of growing down / off screen.
        let bottom = anchorTop - textSize.height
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
        model.finalize()
        model.elapsedText = "Retry \(attempt)"
        panel.orderFrontRegardless()
    }

    private func resizeKeepingTop(to size: NSSize) {
        guard panel.frame.size != size else { return }
        let top = panel.frame.maxY
        let centerX = panel.frame.midX
        let frame = NSRect(x: centerX - size.width / 2, y: top - size.height, width: size.width, height: size.height)
        panel.setFrame(frame, display: true)
    }

    func showMicrophoneError(_ message: String) {
        panel.setContentSize(errorSize)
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
        panel.contentView = NSHostingView(rootView: rootView)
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

final class FloatingPanelModel: ObservableObject {
    @Published var elapsedText = "00:00"
    @Published var transcribingDots = ""
    @Published var levels = Array(repeating: 0.02, count: 24)
    @Published var errorText: String?
    @Published var isTranscribing = false
    @Published var partialText = ""
    /// True only while audio is being captured; drives the light that travels around the panel border.
    @Published var isRecording = false

    static let maxTextLines = 5
    /// Tail of the transcript shown in the overlay (head-truncated past `maxTextLines`).
    static func displayText(_ text: String) -> String { String(text.suffix(220)) }

    private var startedAt = Date()
    private var timer: Timer?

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
        isRecording = false
        isTranscribing = false
        transcribingDots = ""
        timer?.invalidate()
        timer = nil
        elapsedText = "..."
        levels = Array(repeating: 0.02, count: 24)
    }

    func transcribe() {
        isRecording = false
        var dotCount = 0
        isTranscribing = true
        transcribingDots = "..."
        timer?.invalidate()
        elapsedText = "Transcribing"
        levels = Array(repeating: 0.02, count: 24)
        timer = Timer.scheduledTimer(withTimeInterval: 0.35, repeats: true) { [weak self] _ in
            dotCount = (dotCount % 3) + 1
            self?.transcribingDots = String(repeating: ".", count: dotCount)
        }
    }

    func showError(_ message: String) {
        isRecording = false
        isTranscribing = false
        transcribingDots = ""
        timer?.invalidate()
        timer = nil
        errorText = message
        levels = Array(repeating: 0.02, count: 24)
    }

    func stop() {
        timer?.invalidate()
        timer = nil
        reset()
    }

    func finalize() {
        isRecording = false
        timer?.invalidate()
        timer = nil
        isTranscribing = true
        transcribingDots = ""
        elapsedText = "Finalizing"
    }

    func reset() {
        isRecording = false
        partialText = ""
        isTranscribing = false
        transcribingDots = ""
        errorText = nil
        elapsedText = "00:00"
        levels = Array(repeating: 0.02, count: 24)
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
                HStack(spacing: 6) {
                    Image(systemName: "exclamationmark.triangle.fill")
                    Text(errorText)
                        .lineLimit(1)
                }
                .font(.system(size: 12, weight: .bold, design: .default))
                .foregroundStyle(.red)
            } else {
              VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    if model.isTranscribing {
                        HStack(spacing: 0) {
                            Text(model.elapsedText)
                            Text(model.transcribingDots)
                                .frame(width: 14, alignment: .leading)
                        }
                        .font(.system(size: 12, weight: .bold, design: .default))
                        .foregroundStyle(.white)
                        .frame(minWidth: 112)
                    } else {
                        Text(model.elapsedText)
                            .font(.system(size: 12, weight: .bold, design: .default))
                            .foregroundStyle(.white)
                            .frame(minWidth: 42)
                    }

                    if !model.isTranscribing {
                        WaveformView(levels: model.levels)
                            .frame(width: 140, height: 38)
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
        .padding(.horizontal, 8)
        .padding(.vertical, 6)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(
            RoundedRectangle(cornerRadius: Self.cornerRadius, style: .continuous)
                .fill(Color(red: 0.09, green: 0.11, blue: 0.13))
        )
        .overlay(
            RoundedRectangle(cornerRadius: Self.cornerRadius, style: .continuous)
                .stroke(
                    model.errorText == nil
                        ? Color(red: 0.33, green: 0.91, blue: 0.60).opacity(model.isRecording ? 0.35 : 1)
                        : .red,
                    lineWidth: 1
                )
        )
        .overlay {
            if model.isRecording && model.errorText == nil {
                RecordingGlowBorder(cornerRadius: Self.cornerRadius)
                    .transition(.opacity)
            }
        }
        .animation(.easeInOut(duration: 0.25), value: model.isRecording)
        // Room for the outer glow inside the borderless (transparent) window.
        .padding(Self.glowInset)
    }

    /// Rounded rectangle (was a 28pt capsule).
    static let cornerRadius: CGFloat = 12
    static let glowInset: CGFloat = 4
}

/// A light that travels around the rounded-rect border while recording: a rotating angular gradient
/// stroked along the shape, plus a blurred copy for the soft glow. TimelineView only ticks while it is on screen.
struct RecordingGlowBorder: View {
    let cornerRadius: CGFloat
    /// Seconds per lap.
    var period: Double = 2.4

    private static let green = Color(red: 0.33, green: 0.91, blue: 0.60)

    var body: some View {
        TimelineView(.animation) { context in
            let t = context.date.timeIntervalSinceReferenceDate
            let phase = t.truncatingRemainder(dividingBy: period) / period
            let gradient = AngularGradient(
                gradient: Gradient(stops: [
                    .init(color: Self.green.opacity(0), location: 0.0),
                    .init(color: Self.green.opacity(0), location: 0.62),
                    .init(color: Self.green.opacity(0.7), location: 0.86),
                    .init(color: .white, location: 0.97),
                    .init(color: Self.green.opacity(0), location: 1.0)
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

    var body: some View {
        GeometryReader { geometry in
            let count = max(levels.count, 1)
            let spacing: CGFloat = 2
            let barWidth = max(2, (geometry.size.width - spacing * CGFloat(count - 1)) / CGFloat(count))
            HStack(alignment: .center, spacing: spacing) {
                ForEach(Array(levels.enumerated()), id: \.offset) { _, level in
                    RoundedRectangle(cornerRadius: 1.5)
                        .fill(Color(red: 0.33, green: 0.91, blue: 0.60).opacity(0.9))
                        .frame(width: barWidth, height: barHeight(level, maxHeight: geometry.size.height))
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
