import AVFoundation
import AppKit
import Foundation

/// Settings > Experimental > Lab: record one clip, send the same 16 kHz Int16 PCM to several ASR choices
/// (installed local sherpa-onnx models + [[localapp.remote-asr]] profiles) concurrently, show the results
/// side by side, then optionally ask an LLM Endpoints profile to merge the successful results into one transcript.
///
/// Isolated from dictation: its own AudioRecorder and engine instances, no hotkeys, no paste, nothing written
/// to History. Lab choices persist in UserDefaults (lab* keys), like the ASR backend / model menu choices.
@MainActor
final class LabPaneController: NSObject, NSTextViewDelegate {
    struct Candidate {
        let id: String
        let title: String
        let detail: String
        let local: ASREngineKind?
        let remote: RemoteASRConfig?
    }

    struct Outcome {
        var text: String?
        var error: String?
        var seconds: Double
        var loadSeconds: Double?
    }

    enum Defaults {
        static let selectedModels = "labSelectedModels"
        static let mergeEnabled = "labMergeEnabled"
        static let mergePrompt = "labMergePrompt"
        static let mergeProfile = "labMergeLLMProfile"
    }

    nonisolated static let defaultMergePrompt = "你是語音辨識結果合併器。使用者會提供同一段語音由多個不同 ASR 模型產生的候選逐字稿。請逐句比對各候選，產生一份最正確的繁體中文逐字稿：只能從候選中選擇或組合用字，可修正明顯的同音錯字、專有名詞與標點；不可加入任何候選都沒有的內容，不可摘要、潤飾或改寫語氣。保留中英夾雜與原意，數字使用阿拉伯數字。只輸出最終逐字稿，不要標題、不要解釋、不要思考過程。"
    nonisolated static let mergeTimeout: TimeInterval = 90
    private nonisolated static let sampleRate = 16_000

    private let configProvider: () -> AirTypeConfig
    private let recorder = AudioRecorder()
    private var micActive = false
    private var engines: [ASREngineKind: ASREngine] = [:]
    private var candidates: [Candidate] = []
    private var checkboxes: [String: NSButton] = [:]
    private let modelsStack = NSStackView()
    private let recordButton = NSButton()
    private let rerunButton = NSButton()
    private let recordingPopup = NSPopUpButton()
    private let playButton = NSButton()
    private var savedRecordings: [LabRecordingStore.Recording] = []
    private var player: AVAudioPlayer?
    private let durationLabel = NSTextField(labelWithString: "0.0 s")
    private let statusLabel = NSTextField(wrappingLabelWithString: "")
    private let mergeCheckbox = NSButton(checkboxWithTitle: "辨識完成後交給 LLM 合併", target: nil, action: nil)
    private let mergeProfilePopup = NSPopUpButton()
    private let mergePromptView = NSTextView()
    private let resultsStack = NSStackView()
    private var recordStartedAt: Date?
    private var durationTimer: Timer?
    private var lastPCM = Data()
    private var running = false
    private var runID = 0
    private var cards: [LabResultCard] = []

    init(configProvider: @escaping () -> AirTypeConfig) {
        self.configProvider = configProvider
        super.init()
    }

    // MARK: - View

    func makeView() -> NSView {
        let icon = NSImageView()
        if let image = NSImage(systemSymbolName: "flask", accessibilityDescription: "Lab") {
            icon.image = image
            icon.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 18, weight: .regular)
        }
        let intro = NSTextField(wrappingLabelWithString:
            "實驗功能：錄一段聲音，同時送給勾選的 ASR 模型並排比較，再選擇性交給 LLM 合併。不影響一般聽寫、熱鍵、貼上，也不寫入 History。")
        intro.textColor = .secondaryLabelColor
        intro.preferredMaxLayoutWidth = 560
        let header = hstack([icon, intro])
        header.alignment = .top

        modelsStack.orientation = .vertical
        modelsStack.alignment = .leading
        modelsStack.spacing = 4

        recordButton.title = "● Record"
        recordButton.bezelStyle = .rounded
        recordButton.target = self
        recordButton.action = #selector(toggleRecord)
        rerunButton.title = "用選定的錄音重跑"
        recordingPopup.target = self
        recordingPopup.action = #selector(recordingSelectionChanged)
        playButton.title = "▶ 播放"
        playButton.bezelStyle = .rounded
        playButton.target = self
        playButton.action = #selector(togglePlay)
        rerunButton.bezelStyle = .rounded
        rerunButton.target = self
        rerunButton.action = #selector(rerun)
        rerunButton.isEnabled = false
        durationLabel.font = .monospacedDigitSystemFont(ofSize: 13, weight: .regular)
        statusLabel.textColor = .secondaryLabelColor
        statusLabel.preferredMaxLayoutWidth = 560

        mergeCheckbox.target = self
        mergeCheckbox.action = #selector(mergeSettingsChanged)
        let storedMerge = UserDefaults.standard.object(forKey: Defaults.mergeEnabled) as? Bool ?? true
        mergeCheckbox.state = storedMerge ? .on : .off
        mergeProfilePopup.target = self
        mergeProfilePopup.action = #selector(mergeSettingsChanged)

        mergePromptView.isRichText = false
        mergePromptView.isEditable = true
        mergePromptView.font = .systemFont(ofSize: 12)
        mergePromptView.isAutomaticQuoteSubstitutionEnabled = false
        mergePromptView.isVerticallyResizable = true
        mergePromptView.textContainer?.widthTracksTextView = true
        mergePromptView.string = UserDefaults.standard.string(forKey: Defaults.mergePrompt) ?? Self.defaultMergePrompt
        mergePromptView.delegate = self
        let promptScroll = NSScrollView()
        promptScroll.documentView = mergePromptView
        promptScroll.hasVerticalScroller = true
        promptScroll.borderType = .bezelBorder
        promptScroll.translatesAutoresizingMaskIntoConstraints = false
        promptScroll.widthAnchor.constraint(equalToConstant: 560).isActive = true
        promptScroll.heightAnchor.constraint(equalToConstant: 90).isActive = true
        mergePromptView.autoresizingMask = [.width]
        let resetPrompt = NSButton(title: "還原預設 Prompt", target: self, action: #selector(resetMergePrompt))
        resetPrompt.bezelStyle = .rounded

        resultsStack.orientation = .vertical
        resultsStack.alignment = .leading
        resultsStack.spacing = 10
        resultsStack.translatesAutoresizingMaskIntoConstraints = false

        let rows: [NSView] = [
            header,
            sectionHeader("MODELS（勾選要比較的 ASR）"),
            modelsStack,
            sectionHeader("RECORD"),
            hstack([recordButton, durationLabel]),
            sectionHeader("SAVED RECORDINGS（最近 3 段，重開 App 仍保留）"),
            hstack([recordingPopup, playButton, rerunButton]),
            statusLabel,
            sectionHeader("LLM 合併"),
            hstack([mergeCheckbox, NSTextField(labelWithString: "LLM Profile"), mergeProfilePopup]),
            promptScroll,
            resetPrompt,
            sectionHeader("RESULTS（一個模型一列，LLM 合併在最後）"),
            resultsStack
        ]
        refresh()
        return scrollWrap(rows)
    }

    /// Rebuilds the model checkboxes and LLM profile list from the current config. Called when the pane is shown.
    func refresh() {
        let config = configProvider()
        let previous = Dictionary(uniqueKeysWithValues: checkboxes.map { ($0.key, $0.value.state == .on) })
        let stored = UserDefaults.standard.stringArray(forKey: Defaults.selectedModels)
        candidates = Self.candidates(from: config)
        reloadSavedRecordings(select: recordingPopup.selectedItem?.representedObject as? String)
        checkboxes.removeAll()
        modelsStack.arrangedSubviews.forEach { $0.removeFromSuperview() }
        for (index, candidate) in candidates.enumerated() {
            let box = NSButton(checkboxWithTitle: candidate.title, target: self, action: #selector(selectionChanged))
            let on = previous[candidate.id] ?? stored.map { $0.contains(candidate.id) } ?? (index < 2)
            box.state = on ? .on : .off
            box.isEnabled = !running
            checkboxes[candidate.id] = box
            let detail = NSTextField(labelWithString: candidate.detail)
            detail.font = .systemFont(ofSize: 11)
            detail.textColor = .secondaryLabelColor
            modelsStack.addArrangedSubview(hstack([box, detail]))
        }
        let note = NSTextField(wrappingLabelWithString: candidates.isEmpty
            ? "沒有可用的模型：請先在 Endpoint Profiles ▸ ASR Endpoints 新增 profile，或在 Voice Input ▸ Local ASR 下載本機模型。"
            : "列出 ASR Endpoints 的所有 profile 與已下載的本機模型（未下載的不列出）。")
        note.font = .systemFont(ofSize: 11)
        note.textColor = .secondaryLabelColor
        note.preferredMaxLayoutWidth = 560
        modelsStack.addArrangedSubview(note)

        let servers = config.webui.llmServers.isEmpty ? [config.webui.llm] : config.webui.llmServers
        let wanted = mergeProfilePopup.selectedItem?.representedObject as? String
            ?? UserDefaults.standard.string(forKey: Defaults.mergeProfile) ?? ""
        mergeProfilePopup.removeAllItems()
        let polishName = config.recording.llmPolishProfile.trimmingCharacters(in: .whitespacesAndNewlines)
        mergeProfilePopup.addItem(withTitle: "跟 LLM Polish 相同" + (polishName.isEmpty ? "" : "（\(polishName)）"))
        mergeProfilePopup.lastItem?.representedObject = ""
        for server in servers where !server.name.isEmpty {
            mergeProfilePopup.addItem(withTitle: server.name)
            mergeProfilePopup.lastItem?.representedObject = server.name
        }
        if let item = mergeProfilePopup.itemArray.first(where: { ($0.representedObject as? String) == wanted }) {
            mergeProfilePopup.select(item)
        } else {
            mergeProfilePopup.selectItem(at: 0)
        }
    }

    /// Stops a Lab recording and drops the Lab's own engine instances (frees local model memory) when Settings closes.
    func releaseResources() {
        if recordStartedAt != nil {
            durationTimer?.invalidate()
            durationTimer = nil
            recordStartedAt = nil
            _ = recorder.stopStreaming()
            recordButton.title = "● Record"
        }
        if micActive {
            recorder.stop()
            micActive = false
        }
        stopPlayback()
        if !running {
            engines.removeAll()
        }
        persistPrompt()
    }

    static func candidates(from config: AirTypeConfig) -> [Candidate] {
        var list: [Candidate] = []
        let profiles = config.remoteASRProfiles.isEmpty ? [config.remoteASR] : config.remoteASRProfiles
        var seen = Set<String>()
        for profile in profiles {
            guard let endpoint = RemoteWhisperSettings.normalize(profile.endpoint) else { continue }
            let id = "remote:" + profile.name
            guard !seen.contains(id) else { continue }
            seen.insert(id)
            let proto = RemoteASRProtocol(rawValue: profile.protocolName) ?? .webuiIME
            let model = profile.model.trimmingCharacters(in: .whitespacesAndNewlines)
            list.append(Candidate(
                id: id,
                title: "Remote · " + RemoteWhisperSettings.title(for: profile),
                detail: proto.title + (model.isEmpty ? "" : " · " + model) + " · " + endpoint,
                local: nil,
                remote: profile
            ))
        }
        for kind in ASREngineKind.localCases where LocalASRCatalog.model(for: kind)?.isInstalled == true {
            list.append(Candidate(id: "local:" + kind.rawValue, title: "Local · " + kind.title, detail: "本機 sherpa-onnx",
                                  local: kind, remote: nil))
        }
        return list
    }

    // MARK: - Actions

    @objc private func selectionChanged() {
        persistSelection()
    }

    @objc private func mergeSettingsChanged() {
        UserDefaults.standard.set(mergeCheckbox.state == .on, forKey: Defaults.mergeEnabled)
        UserDefaults.standard.set(mergeProfilePopup.selectedItem?.representedObject as? String ?? "", forKey: Defaults.mergeProfile)
    }

    @objc private func resetMergePrompt() {
        mergePromptView.string = Self.defaultMergePrompt
        UserDefaults.standard.removeObject(forKey: Defaults.mergePrompt)
    }

    func textDidChange(_ notification: Notification) {
        persistPrompt()
    }

    private func persistPrompt() {
        let text = mergePromptView.string.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.isEmpty || text == Self.defaultMergePrompt {
            UserDefaults.standard.removeObject(forKey: Defaults.mergePrompt)
        } else {
            UserDefaults.standard.set(mergePromptView.string, forKey: Defaults.mergePrompt)
        }
    }

    private func persistSelection() {
        let ids = candidates.map(\.id).filter { checkboxes[$0]?.state == .on }
        UserDefaults.standard.set(ids, forKey: Defaults.selectedModels)
    }

    @objc private func toggleRecord() {
        if recordStartedAt != nil { stopRecording() } else { startRecording() }
    }

    @objc private func rerun() {
        guard let recording = selectedRecording, !running, recordStartedAt == nil else { return }
        run(pcm: recording.pcm)
    }

    @objc private func recordingSelectionChanged() {
        stopPlayback()
        updateSavedButtons()
    }

    @objc private func togglePlay() {
        if let player, player.isPlaying {
            stopPlayback()
            return
        }
        guard let recording = selectedRecording else { return }
        do {
            let newPlayer = try AVAudioPlayer(contentsOf: recording.url)
            newPlayer.play()
            player = newPlayer
            playButton.title = "■ 停止播放"
        } catch {
            show("無法播放：\(error.localizedDescription)", ok: false)
        }
    }

    private func stopPlayback() {
        player?.stop()
        player = nil
        playButton.title = "▶ 播放"
    }

    private var selectedRecording: LabRecordingStore.Recording? {
        guard let path = recordingPopup.selectedItem?.representedObject as? String else { return nil }
        return savedRecordings.first { $0.url.path == path }
    }

    /// Reloads the newest Lab recordings from disk (newest first) and selects `select` (path) or the newest.
    private func reloadSavedRecordings(select: String?) {
        savedRecordings = LabRecordingStore.loadAll()
        recordingPopup.removeAllItems()
        if savedRecordings.isEmpty {
            recordingPopup.addItem(withTitle: "（尚無已存的錄音）")
            recordingPopup.lastItem?.isEnabled = false
        }
        let formatter = DateFormatter()
        formatter.dateFormat = "yyyy-MM-dd HH:mm:ss"
        for recording in savedRecordings {
            recordingPopup.addItem(withTitle: String(format: "%@ · %.1f s", formatter.string(from: recording.date), recording.seconds))
            recordingPopup.lastItem?.representedObject = recording.url.path
        }
        if let select, let item = recordingPopup.itemArray.first(where: { ($0.representedObject as? String) == select }) {
            recordingPopup.select(item)
        } else if !savedRecordings.isEmpty {
            recordingPopup.selectItem(at: 0)
        }
        updateSavedButtons()
    }

    private func updateSavedButtons() {
        let has = selectedRecording != nil
        let idle = !running && recordStartedAt == nil
        rerunButton.isEnabled = has && idle
        playButton.isEnabled = has && recordStartedAt == nil
        recordingPopup.isEnabled = !savedRecordings.isEmpty && idle
    }

    private func startRecording() {
        guard !running else { return }
        let config = configProvider()
        recorder.start(
            microphoneDeviceName: config.microphone.selectedDeviceName,
            preRollSeconds: 0,
            onLevel: { _ in }
        )
        micActive = true
        guard recorder.isPreparedForInput() else {
            recorder.stop()
            micActive = false
            show("麥克風沒有準備好（請確認麥克風權限與 Others ▸ Microphone 設定）。", ok: false)
            return
        }
        recordStartedAt = Date()
        recordButton.title = "■ Stop"
        rerunButton.isEnabled = false
        durationLabel.stringValue = "0.0 s"
        show("錄音中…", ok: nil)
        durationTimer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self, let started = self.recordStartedAt else { return }
                self.durationLabel.stringValue = String(format: "%.1f s", Date().timeIntervalSince(started))
            }
        }
        Logger.shared.log("Lab: recording started")
    }

    private func stopRecording() {
        durationTimer?.invalidate()
        durationTimer = nil
        let started = recordStartedAt
        recordStartedAt = nil
        recordButton.title = "● Record"
        let pcm = recorder.stopStreaming()
        recorder.stop()
        micActive = false
        let seconds = Double(pcm.count) / Double(Self.sampleRate * MemoryLayout<Int16>.size)
        durationLabel.stringValue = String(format: "%.1f s", started.map { Date().timeIntervalSince($0) } ?? seconds)
        Logger.shared.log("Lab: recording stopped, audio_s=\(String(format: "%.2f", seconds))")
        guard seconds >= 0.5 else {
            show("錄音太短（\(String(format: "%.1f", seconds)) 秒），請再錄一次。", ok: false)
            updateSavedButtons()
            return
        }
        lastPCM = pcm
        var savedPath: String?
        do {
            savedPath = try LabRecordingStore.save(pcm: pcm, date: started ?? Date()).path
        } catch {
            Logger.shared.log("Lab: saving recording failed: \(error.localizedDescription)")
        }
        // Select the newest saved recording; if saving failed, fall back to the in-memory clip.
        reloadSavedRecordings(select: savedPath)
        if savedPath == nil {
            show("錄音存檔失敗，只會用這次的錄音跑。", ok: false)
        }
        run(pcm: pcm)
    }

    // MARK: - Running

    private func engine(for kind: ASREngineKind) -> ASREngine {
        if let engine = engines[kind] { return engine }
        let engine = kind.makeEngine()
        engines[kind] = engine
        return engine
    }

    private func run(pcm: Data) {
        let config = configProvider()
        let chosen = candidates.filter { checkboxes[$0.id]?.state == .on }
        guard !chosen.isEmpty else {
            show("請至少勾選一個模型。", ok: false)
            updateSavedButtons()
            return
        }
        stopPlayback()
        persistSelection()
        persistPrompt()
        runID += 1
        let run = runID
        setRunning(true)

        resultsStack.arrangedSubviews.forEach { $0.removeFromSuperview() }
        cards = chosen.map { LabResultCard(title: $0.title, subtitle: $0.detail) }
        let mergeCard: LabResultCard? = mergeCheckbox.state == .on ? LabResultCard(title: "LLM 合併", subtitle: "") : nil
        for card in cards {
            card.setRunning("辨識中…")
            addResultRow(card.view)
        }
        if let mergeCard {
            mergeCard.setRunning("等待 ASR 結果…")
            addResultRow(mergeCard.view)
        }

        let mode = config.chineseMode.mode
        let wav = RemoteWhisperEngine.makeWav(pcm: pcm, sampleRate: Self.sampleRate)
        typealias Job = (index: Int, candidate: Candidate, engine: ASREngine?, target: RemoteASRTarget?)
        let jobs: [Job] = chosen.enumerated().map { index, candidate in
            (index, candidate, candidate.local.map { engine(for: $0) }, candidate.remote.map { RemoteWhisperSettings.target(for: $0) })
        }
        let audioSeconds = Double(pcm.count) / Double(Self.sampleRate * MemoryLayout<Int16>.size)
        show(String(format: "音訊 %.1f 秒，同時送給 %d 個模型…", audioSeconds, jobs.count), ok: nil)
        Logger.shared.log("Lab: run #\(run) models=\(chosen.map(\.id).joined(separator: ",")) audio_s=\(String(format: "%.2f", audioSeconds)) merge=\(mergeCard != nil)")

        Task { @MainActor [weak self] in
            var successes: [Int: String] = [:]
            await withTaskGroup(of: (Int, Outcome).self) { group in
                for job in jobs {
                    group.addTask {
                        let outcome = await LabPaneController.transcribe(
                            engine: job.engine, target: job.target, pcm: pcm, wav: wav, mode: mode
                        )
                        return (job.index, outcome)
                    }
                }
                for await (index, outcome) in group {
                    guard let self, self.runID == run, index < self.cards.count else { continue }
                    let card = self.cards[index]
                    var meta = String(format: "%.2f s", outcome.seconds)
                    if let load = outcome.loadSeconds, load >= 0.05 {
                        meta += String(format: "（另含載入模型 %.2f s）", load)
                    }
                    if let text = outcome.text {
                        if text.isEmpty {
                            card.setError("（沒有辨識出文字）", meta: meta)
                        } else {
                            card.setResult(text, meta: meta)
                            successes[index] = text
                        }
                    } else {
                        card.setError(outcome.error ?? "未知錯誤", meta: meta)
                    }
                    Logger.shared.log("Lab: run #\(run) \(jobs[index].candidate.id) seconds=\(String(format: "%.2f", outcome.seconds)) "
                        + "ok=\(outcome.text != nil) chars=\(outcome.text?.count ?? 0)")
                }
            }
            guard let self, self.runID == run else { return }
            if let mergeCard {
                let ordered = jobs.compactMap { job in successes[job.index].map { (job.candidate.title, $0) } }
                await self.merge(ordered, card: mergeCard, config: config, run: run)
            }
            guard self.runID == run else { return }
            self.setRunning(false)
            self.show("完成：\(successes.count)/\(jobs.count) 個模型成功。", ok: successes.isEmpty ? false : nil)
        }
    }

    private func setRunning(_ value: Bool) {
        running = value
        recordButton.isEnabled = !value
        updateSavedButtons()
        checkboxes.values.forEach { $0.isEnabled = !value }
    }

    private nonisolated static func localLanguage(forMode mode: String) -> String {
        switch mode {
        case "en": return "en"
        case "auto", "auto-tw", "auto-cn": return "auto"
        default: return "zh"
        }
    }

    /// One ASR call. Remote: BackendClient.transcribe (same client as dictation, without its retries).
    /// Local: a Lab-owned engine instance fed the recorded PCM in 100 ms chunks, like live capture.
    nonisolated static func transcribe(
        engine: ASREngine?,
        target: RemoteASRTarget?,
        pcm: Data,
        wav: Data,
        mode: String
    ) async -> Outcome {
        if let target {
            let started = Date()
            do {
                let raw = try await BackendClient().transcribe(
                    wavData: wav,
                    target: target,
                    webuiLanguage: RemoteWhisperSettings.webuiLanguage(forMode: mode),
                    openAILanguage: RemoteWhisperSettings.openAILanguage(forMode: mode)
                )
                let text = TranscriptFormatter.format(RemoteWhisperEngine.flattenSegments(raw), mode: mode)
                return Outcome(text: text, error: nil, seconds: Date().timeIntervalSince(started))
            } catch {
                return Outcome(text: nil, error: error.localizedDescription, seconds: Date().timeIntervalSince(started))
            }
        }
        guard let engine else {
            return Outcome(text: nil, error: "沒有可用的引擎", seconds: 0)
        }
        let loadStarted = Date()
        let state: ASREngineState = await withCheckedContinuation { continuation in
            engine.load { continuation.resume(returning: $0) }
        }
        let loadSeconds = Date().timeIntervalSince(loadStarted)
        guard state == .ready else {
            var message = "模型載入失敗"
            if case .failed(let detail) = state { message += "：" + detail }
            return Outcome(text: nil, error: message, seconds: 0, loadSeconds: loadSeconds)
        }
        let started = Date()
        engine.startSession(language: localLanguage(forMode: mode)) { _ in }
        let chunk = sampleRate / 10 * MemoryLayout<Int16>.size
        var offset = pcm.startIndex
        while offset < pcm.endIndex {
            let end = min(offset + chunk, pcm.endIndex)
            engine.feed(pcm.subdata(in: offset..<end))
            offset = end
        }
        let raw: String = await withCheckedContinuation { continuation in
            engine.finish { continuation.resume(returning: $0) }
        }
        return Outcome(
            text: TranscriptFormatter.format(raw, mode: mode),
            error: nil,
            seconds: Date().timeIntervalSince(started),
            loadSeconds: loadSeconds
        )
    }

    private func merge(_ results: [(String, String)], card: LabResultCard, config: AirTypeConfig, run: Int) async {
        let chosenProfile = mergeProfilePopup.selectedItem?.representedObject as? String ?? ""
        let profileName = chosenProfile.isEmpty ? config.recording.llmPolishProfile : chosenProfile
        let llm = TextPolisher.resolvedServer(named: profileName, webui: config.webui)
        guard !results.isEmpty else {
            card.setError("沒有成功的 ASR 結果可以合併。", meta: "")
            return
        }
        let promptText = mergePromptView.string.trimmingCharacters(in: .whitespacesAndNewlines)
        card.setSubtitle("\(llm.name) · \(TextPolisher.resolvedModel(for: llm))")
        card.setRunning("LLM 合併中…")
        let outcome = await Self.requestMerge(results, llm: llm, systemPrompt: promptText, mode: config.chineseMode.mode)
        guard runID == run else { return }
        let meta = outcome.seconds > 0 ? String(format: "%.2f s", outcome.seconds) : ""
        if let text = outcome.text {
            card.setResult(text, meta: meta)
        } else {
            card.setError(outcome.error ?? "未知錯誤", meta: meta)
        }
        Logger.shared.log("Lab: run #\(run) merge profile=\(llm.name) ok=\(outcome.text != nil) seconds=\(meta) chars=\(outcome.text?.count ?? 0)")
    }

    /// Lab merge prompt input: numbered candidates labelled with their model name.
    nonisolated static func mergeUserMessage(_ results: [(String, String)]) -> String {
        var user = "以下是同一段語音的 \(results.count) 份 ASR 候選逐字稿：\n"
        for (index, result) in results.enumerated() {
            user += "\n【候選 \(index + 1)｜\(result.0)】\n\(result.1)\n"
        }
        return user
    }

    /// Sends the successful ASR results to an LLM Endpoints profile via TextPolisher.chatRequest (same client as LLM Polish,
    /// without Polish's length-plausibility gate, since a merge is naturally ~1/N of its input).
    nonisolated static func requestMerge(
        _ results: [(String, String)],
        llm: LLMServerConfig,
        systemPrompt: String,
        mode: String
    ) async -> Outcome {
        guard !results.isEmpty else {
            return Outcome(text: nil, error: "沒有成功的 ASR 結果可以合併。", seconds: 0)
        }
        let prompt = systemPrompt.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !llm.endpoint.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              let (request, _) = TextPolisher.chatRequest(
                llm: llm,
                systemPrompt: prompt.isEmpty ? defaultMergePrompt : prompt,
                user: mergeUserMessage(results),
                timeout: mergeTimeout
              ) else {
            return Outcome(text: nil, error: "尚未設定 LLM：請到 Endpoint Profiles ▸ LLM Endpoints 設定 endpoint 與 model，或在上方改選 LLM Profile。", seconds: 0)
        }
        let started = Date()
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            let seconds = Date().timeIntervalSince(started)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            guard status == 200, let content = TextPolisher.messageContent(from: data) else {
                let detail = String(data: data, encoding: .utf8).map { String($0.prefix(200)) } ?? ""
                return Outcome(text: nil, error: "HTTP \(status)：\(detail)", seconds: seconds)
            }
            let text = TranscriptFormatter.format(TextPolisher.clean(content), mode: mode, fixEnglishCase: false)
            if text.isEmpty {
                return Outcome(text: nil, error: "LLM 回傳空白結果", seconds: seconds)
            }
            return Outcome(text: text, error: nil, seconds: seconds)
        } catch {
            return Outcome(text: nil, error: error.localizedDescription, seconds: Date().timeIntervalSince(started))
        }
    }

    /// AirType --selftest-lab <16kHz mono int16 wav> [model-id,...]: headless run of the Lab path
    /// (all candidates, or the given ids, concurrently, then the LLM merge with the default prompt and Polish profile).
    /// Prints only model ids, timings, char counts and the texts; never prints keys. Nothing is written to History.
    static func runSelfTest(pcm: Data, config: AirTypeConfig, ids: [String]?) async {
        let all = candidates(from: config)
        print("candidates: \(all.map(\.id).joined(separator: ", "))")
        let chosen = ids.map { wanted in all.filter { wanted.contains($0.id) } } ?? all
        let mode = config.chineseMode.mode
        let wav = RemoteWhisperEngine.makeWav(pcm: pcm, sampleRate: sampleRate)
        let jobs: [(Int, Candidate, ASREngine?, RemoteASRTarget?)] = chosen.enumerated().map { index, candidate in
            (index, candidate, candidate.local.map { $0.makeEngine() }, candidate.remote.map { RemoteWhisperSettings.target(for: $0) })
        }
        let started = Date()
        var successes: [Int: String] = [:]
        await withTaskGroup(of: (Int, Outcome).self) { group in
            for job in jobs {
                group.addTask {
                    (job.0, await LabPaneController.transcribe(engine: job.2, target: job.3, pcm: pcm, wav: wav, mode: mode))
                }
            }
            for await (index, outcome) in group {
                let id = jobs[index].1.id
                let wall = Date().timeIntervalSince(started)
                if let text = outcome.text, !text.isEmpty {
                    successes[index] = text
                    print(String(format: "[%@] ok %.2fs (load %.2fs, done at +%.2fs) chars=%d: ", id, outcome.seconds, outcome.loadSeconds ?? 0, wall, text.count) + text)
                } else {
                    print(String(format: "[%@] FAIL %.2fs (done at +%.2fs): ", id, outcome.seconds, wall) + (outcome.error ?? "empty text"))
                }
            }
        }
        let ordered = jobs.compactMap { job in successes[job.0].map { (job.1.title, $0) } }
        let llm = TextPolisher.resolvedServer(named: config.recording.llmPolishProfile, webui: config.webui)
        print("merge: profile=\(llm.name) model=\(TextPolisher.resolvedModel(for: llm)) inputs=\(ordered.count)")
        let merged = await requestMerge(ordered, llm: llm, systemPrompt: defaultMergePrompt, mode: mode)
        if let text = merged.text {
            print(String(format: "[merge] ok %.2fs chars=%d: ", merged.seconds, text.count) + text)
        } else {
            print(String(format: "[merge] FAIL %.2fs: ", merged.seconds) + (merged.error ?? ""))
        }
    }

    /// One full-width result row (model name / time / Copy on top, wrapped selectable text below).
    private func addResultRow(_ row: NSView) {
        resultsStack.addArrangedSubview(row)
        row.widthAnchor.constraint(equalTo: resultsStack.widthAnchor).isActive = true
    }

    // MARK: - Helpers

    private func show(_ text: String, ok: Bool?) {
        statusLabel.stringValue = text
        switch ok {
        case .some(true): statusLabel.textColor = .systemGreen
        case .some(false): statusLabel.textColor = .systemRed
        case .none: statusLabel.textColor = .secondaryLabelColor
        }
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

    private func scrollWrap(_ rows: [NSView]) -> NSView {
        let stack = NSStackView(views: rows)
        stack.orientation = .vertical
        stack.alignment = .leading
        for row in rows {
            row.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        }
        stack.spacing = 10
        stack.translatesAutoresizingMaskIntoConstraints = false
        let document = LabFlippedView()
        document.translatesAutoresizingMaskIntoConstraints = false
        document.addSubview(stack)
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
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

/// One result column: model name, detail, elapsed time, text (or error), Copy.
@MainActor
private final class LabResultCard: NSObject {
    let view: NSView
    private let subtitleLabel = NSTextField(labelWithString: "")
    private let metaLabel = NSTextField(labelWithString: "")
    /// Wrapping, selectable label: its intrinsic height grows with the wrapped text, so the row shows the full transcript.
    private let textLabel = LabWrappingLabel(wrappingLabelWithString: "")
    private let copyButton = NSButton()
    private var text = ""

    init(title: String, subtitle: String) {
        let box = NSBox()
        box.boxType = .custom
        box.borderColor = .separatorColor
        box.borderWidth = 1
        box.cornerRadius = 8
        box.fillColor = .controlBackgroundColor
        box.titlePosition = .noTitle
        box.contentViewMargins = NSSize(width: 10, height: 10)
        box.translatesAutoresizingMaskIntoConstraints = false
        view = box
        super.init()

        let titleLabel = NSTextField(labelWithString: title)
        titleLabel.font = .boldSystemFont(ofSize: 13)
        titleLabel.lineBreakMode = .byTruncatingTail
        subtitleLabel.stringValue = subtitle
        subtitleLabel.font = .systemFont(ofSize: 10)
        subtitleLabel.textColor = .secondaryLabelColor
        subtitleLabel.lineBreakMode = .byTruncatingMiddle
        metaLabel.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
        metaLabel.textColor = .secondaryLabelColor

        textLabel.isEditable = false
        textLabel.isSelectable = true
        textLabel.font = .systemFont(ofSize: 13)
        textLabel.drawsBackground = false
        textLabel.isBordered = false
        textLabel.maximumNumberOfLines = 0
        textLabel.lineBreakMode = .byWordWrapping
        textLabel.cell?.wraps = true
        textLabel.cell?.isScrollable = false
        textLabel.alignment = .left
        textLabel.translatesAutoresizingMaskIntoConstraints = false
        textLabel.setContentCompressionResistancePriority(.required, for: .vertical)
        textLabel.setContentHuggingPriority(.required, for: .vertical)

        copyButton.title = "Copy"
        copyButton.bezelStyle = .rounded
        copyButton.controlSize = .small
        copyButton.target = self
        copyButton.action = #selector(copyText)
        copyButton.isEnabled = false

        let grow = NSView()
        grow.setContentHuggingPriority(.defaultLow, for: .horizontal)
        let headerRow = NSStackView(views: [titleLabel, subtitleLabel, metaLabel, grow, copyButton])
        headerRow.orientation = .horizontal
        headerRow.alignment = .centerY
        headerRow.spacing = 8
        let stack = NSStackView(views: [headerRow, textLabel])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 6
        stack.translatesAutoresizingMaskIntoConstraints = false
        box.contentView?.addSubview(stack)
        if let content = box.contentView {
            NSLayoutConstraint.activate([
                stack.topAnchor.constraint(equalTo: content.topAnchor),
                stack.leadingAnchor.constraint(equalTo: content.leadingAnchor),
                stack.trailingAnchor.constraint(equalTo: content.trailingAnchor),
                stack.bottomAnchor.constraint(equalTo: content.bottomAnchor)
            ])
        }
        NSLayoutConstraint.activate([
            headerRow.widthAnchor.constraint(equalTo: stack.widthAnchor),
            textLabel.widthAnchor.constraint(equalTo: stack.widthAnchor),
            textLabel.heightAnchor.constraint(greaterThanOrEqualToConstant: 18)
        ])
    }

    func setSubtitle(_ value: String) {
        subtitleLabel.stringValue = value
    }

    func setRunning(_ message: String) {
        text = ""
        metaLabel.stringValue = message
        textLabel.stringValue = ""
        copyButton.isEnabled = false
    }

    func setResult(_ value: String, meta: String) {
        text = value
        metaLabel.stringValue = meta
        textLabel.textColor = .labelColor
        textLabel.stringValue = value
        copyButton.isEnabled = true
    }

    func setError(_ message: String, meta: String) {
        text = ""
        metaLabel.stringValue = meta.isEmpty ? "失敗" : meta + " · 失敗"
        textLabel.stringValue = message
        textLabel.textColor = .systemRed
        copyButton.isEnabled = false
    }

    @objc func copyText() {
        guard !text.isEmpty else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }
}

/// Multi-line label whose wrapping width follows its laid-out width, so it reports the height of all wrapped lines
/// (and re-wraps when the window is resized).
private final class LabWrappingLabel: NSTextField {
    override func layout() {
        super.layout()
        if abs(preferredMaxLayoutWidth - bounds.width) > 0.5 {
            preferredMaxLayoutWidth = bounds.width
            invalidateIntrinsicContentSize()
        }
    }
}

private final class LabFlippedView: NSView {
    override var isFlipped: Bool { true }
}
