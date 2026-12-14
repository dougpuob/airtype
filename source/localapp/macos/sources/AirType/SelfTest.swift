import Foundation
import AppKit
import ServiceManagement

/// `AirType --selftest-wav <16kHz mono int16 wav> [zh-tw|zh-cn|en|auto-tw|auto-cn]`
/// Engine: AIRTYPE_ASR_ENGINE=qwen3|funasr-nano|sensevoice|paraformer|zipformer|nemotron|remote (default: menu choice, else qwen3).
/// Remote uses the app config's [localapp.remote-asr] / [localapp.backend-endpoint] / [webui.auth] (AIRTYPE_REMOTE_ENDPOINT overrides).
/// Streams a WAV through the same engine/formatter the hotkey path uses, printing partials, then exits.
enum SelfTest {
    /// `AirType --selftest-login-item [status|enable|disable]`: exercise SMAppService.mainApp
    /// (same API as the menu's Launch at Login) for this bundle, print the status, then exit.
    private static func runLoginItemTest(action: String) -> Never {
        let service = SMAppService.mainApp
        print("bundle: \(Bundle.main.bundleURL.path)")
        print("before: \(service.status.rawValue)")
        do {
            switch action {
            case "enable": try service.register()
            case "disable": try service.unregister()
            default: break
            }
        } catch {
            print("error: \(error.localizedDescription)")
        }
        let names: [Int: String] = [0: "notRegistered", 1: "enabled", 2: "requiresApproval", 3: "notFound"]
        print("after: \(service.status.rawValue) \(names[service.status.rawValue] ?? "unknown")")
        exit(0)
    }

    static func runIfRequested() -> Bool {
        let args = CommandLine.arguments
        if let index = args.firstIndex(of: "--selftest-login-item") {
            runLoginItemTest(action: index + 1 < args.count ? args[index + 1] : "status")
        }
        if args.contains("--selftest-config") {
            runConfigTest()
        }
        if args.contains("--selftest-dashboard") {
            runDashboardTest()
        }
        if args.contains("--selftest-panel-layout") {
            runPanelLayoutTest()
        }
        if let index = args.firstIndex(of: "--selftest-remote-partial") {
            runRemotePartialTest(wavPath: index + 1 < args.count && !args[index + 1].hasPrefix("--") ? args[index + 1] : nil)
        }
        if let index = args.firstIndex(of: "--selftest-last-input") {
            runLastInputTest(wavPath: index + 1 < args.count ? args[index + 1] : nil)
        }
        if let index = args.firstIndex(of: "--selftest-lab-save"), index + 1 < args.count {
            runLabSaveTest(paths: Array(args[(index + 1)...]))
            return true
        }
        if let index = args.firstIndex(of: "--selftest-lab"), index + 1 < args.count {
            runLabTest(path: args[index + 1], ids: index + 2 < args.count ? args[index + 2] : nil)
            return true
        }
        guard let index = args.firstIndex(of: "--selftest-wav"), index + 1 < args.count else { return false }
        let path = args[index + 1]
        let mode = index + 2 < args.count ? args[index + 2] : "zh-tw"
        let language = mode == "en" ? "en" : (mode.hasPrefix("auto") ? "auto" : "zh")
        guard let data = FileManager.default.contents(atPath: path), data.count > 44 else {
            print("cannot read \(path)")
            exit(2)
        }
        // Find the "data" chunk (afconvert adds extra chunks such as FLLR).
        var pcmStart = 44
        if let range = data.range(of: Data("data".utf8)) {
            pcmStart = range.upperBound + 4
        }
        let pcm = data.subdata(in: pcmStart..<data.count)
        let kind = ASREngineKind.current
        if kind.isRemote {
            let store = ConfigStore()
            try? store.load()
            RemoteWhisperSettings.configure(backend: store.config.backend, auth: store.config.webui.auth, remoteASR: store.config.remoteASR)
            let target = RemoteWhisperSettings.target(for: RemoteWhisperSettings.selectedEndpoint)
            print("remote endpoint: \(target.endpoint) protocol=\(target.protocolKind.rawValue) model=\(target.model)")
        }
        let engine = kind.makeEngine()
        print("engine: \(engine.kind.rawValue)")
        let done = DispatchSemaphore(value: 0)
        engine.load { state in
            guard state == .ready else { print("load failed: \(state)"); exit(1) }
            done.signal()
        }
        done.wait()
        let startedAt = Date()
        engine.startSession(language: kind.isRemote ? mode : language) { raw in
            let ms = Int(Date().timeIntervalSince(startedAt) * 1000)
            print("[partial +\(ms)ms] \(TranscriptFormatter.format(raw, mode: mode))")
        }
        // 100 ms chunks, paced in real time like the microphone.
        let chunkBytes = 1600 * 2
        var offset = 0
        while offset < pcm.count {
            let end = min(offset + chunkBytes, pcm.count)
            engine.feed(pcm.subdata(in: offset..<end))
            offset = end
            Thread.sleep(forTimeInterval: 0.1)
        }
        let stopAt = Date()
        engine.finish { raw in
            let ms = Int(Date().timeIntervalSince(stopAt) * 1000)
            print("[final, \(ms)ms after stop] \(TranscriptFormatter.format(raw, mode: mode))")
            done.signal()
        }
        done.wait()
        exit(0)
    }

    /// AirType --selftest-lab-save <wav> [<wav> ...]: saves each WAV into the Lab recordings folder (AIRTYPE_HOME aware),
    /// then lists what is kept. Exercises LabRecordingStore.save / prune / loadAll without UI.
    private static func runLabSaveTest(paths: [String]) {
        setvbuf(stdout, nil, _IONBF, 0)
        let dir = LabRecordingStore.defaultDirectory
        print("lab recordings dir: \(dir.path)")
        for path in paths {
            guard let data = FileManager.default.contents(atPath: path), let pcm = LabRecordingStore.pcmFromWav(data) else {
                print("cannot read 16kHz mono 16-bit wav \(path)")
                exit(2)
            }
            do {
                let url = try LabRecordingStore.save(pcm: pcm)
                print("saved \(url.lastPathComponent) from \((path as NSString).lastPathComponent)")
            } catch {
                print("save failed: \(error.localizedDescription)")
            }
            Thread.sleep(forTimeInterval: 1.1)
        }
        let kept = LabRecordingStore.loadAll()
        print("files in folder: \(LabRecordingStore.files(in: dir).map(\.lastPathComponent).joined(separator: ", "))")
        print("kept (newest first): " + kept.map { String(format: "%@ %.2fs", $0.url.lastPathComponent, $0.seconds) }.joined(separator: ", "))
    }

    /// AirType --selftest-lab <wav> [id,id]: Settings ▸ Lab compare + merge without UI (see LabPaneController.runSelfTest).
    private static func runLabTest(path: String, ids: String?) {
        setvbuf(stdout, nil, _IONBF, 0)
        guard let data = FileManager.default.contents(atPath: path), data.count > 44 else {
            print("cannot read \(path)")
            exit(2)
        }
        var pcmStart = 44
        if let range = data.range(of: Data("data".utf8)) {
            pcmStart = range.upperBound + 4
        }
        let pcm = data.subdata(in: pcmStart..<data.count)
        let store = ConfigStore()
        try? store.load()
        let config = store.config
        RemoteWhisperSettings.configure(backend: config.backend, auth: config.webui.auth,
                                        remoteASR: config.remoteASR, profiles: config.remoteASRProfiles)
        let wanted = ids.map { $0.split(separator: ",").map(String.init) }
        Task { @MainActor in
            await LabPaneController.runSelfTest(pcm: pcm, config: config, ids: wanted)
            exit(0)
        }
    }

    /// `AirType --selftest-config`: lists models for [localapp.remote-asr] (as Settings ▸ Fetch Models does),
    /// then rewrites config.json through the same save path as the Settings window and exits.
    /// AirType --selftest-panel-layout: prints the floating panel size computed for remote ASR preview texts of
    /// different lengths (short / medium / long / very long CJK), for a 1512x945 visible screen. No UI, no network.

    private static func runPanelLayoutTest() -> Never {
        let font = NSFont.systemFont(ofSize: 13, weight: NSFont.Weight.medium)
        let base = NSSize(width: 242, height: 108)
        let samples: [(String, String)] = [
            ("empty", ""),
            ("short", "今天天氣很好"),
            ("fits-wider", "今天天氣很好，我們下午三點開會討論"),
            ("medium", "呃，這件事情不會發生，也不應該發生，根本不需要使用sequence lock來保護。"),
            ("long", "呃，這件事情不會發生，也不應該發生，根本不需要使用sequence lock來保護。我之前有跟你說過了，就是event這邊收完之後會發interrupt去通知user。"),
            ("very long", String(repeating: "如果你擔心它繞回來會重新鎖定sequence，導致sequence重置，那這樣的話，ring的內容會被覆蓋。", count: 6)),
            ("overflow", String(repeating: "如果你擔心它繞回來會重新鎖定sequence，導致sequence重置，那這樣的話，ring的內容會被覆蓋。", count: 30)),
        ]
        for screen in [NSSize(width: 1512, height: 945), NSSize(width: 2560, height: 1415)] {
            print("screen visible \(Int(screen.width))x\(Int(screen.height)):")
            for (name, text) in samples {
                let l = RemotePreviewLayout.compute(text: text, font: font, baseSize: base, visibleSize: screen)
                print(String(format: "  %-10s chars=%4d  panel=%4.0fx%-4.0f  lines=%2d  lineLimit=%@  textWidth=%.0f  maxWidth=%.0f",
                             (name as NSString).utf8String!, text.count, l.panelSize.width, l.panelSize.height, l.lines,
                             l.lineLimit.map(String.init) ?? "-", l.textWidth, l.maxWidth))
            }
        }
        exit(0)
    }

    /// AirType --selftest-remote-partial [wav]: feeds a 16 kHz mono wav (default: the stored last input) into the
    /// RemoteWhisperEngine at real-time pace (100 ms chunks) using the configured remote target (AIRTYPE_REMOTE_ENDPOINT
    /// overrides, AIRTYPE_REMOTE_PARTIAL_SEC sets the interval), then finish(). Prints the partial timeline and the final
    /// request. Read-only: does not touch the stored last input or the config. Run it from the repo root.
    private static func runRemotePartialTest(wavPath: String?) -> Never {
        setvbuf(stdout, nil, _IONBF, 0)
        let path = wavPath ?? LastInputStore.fileURL.path
        guard let data = FileManager.default.contents(atPath: path), let pcm = LabRecordingStore.pcmFromWav(data) else {
            print("cannot read 16 kHz mono 16-bit wav \(path)")
            exit(2)
        }
        let store = ConfigStore()
        try? store.load()
        RemoteWhisperSettings.configure(backend: store.config.backend, auth: store.config.webui.auth,
                                        remoteASR: store.config.remoteASR, profiles: store.config.remoteASRProfiles)
        let engine = RemoteWhisperEngine()
        let seconds = Double(pcm.count) / 32_000
        print(String(format: "wav: %@ (%.2f s), endpoint=%@ protocol=%@ model=%@, partial interval=%.1f s",
                     path, seconds, engine.target.endpoint, engine.target.protocolKind.rawValue, engine.target.model,
                     RemoteWhisperEngine.partialIntervalSeconds))
        let ready = DispatchSemaphore(value: 0)
        engine.load { state in
            guard state == .ready else { print("remote not ready: \(state)"); exit(1) }
            ready.signal()
        }
        ready.wait()
        let startedAt = Date()
        func at() -> String { String(format: "+%6.2fs", Date().timeIntervalSince(startedAt)) }
        engine.onPartialEvent = { e in
            print(String(format: "%@ partial #%d  audio=%5.2fs  wav=%7d B  latency=%5d ms  chars=%3d  %@  %@",
                         at(), e.seq, e.audioSeconds, e.wavBytes, e.latencyMs, e.textChars, e.outcome,
                         String(e.text.suffix(40))))
        }
        engine.onFinalEvent = { e in
            print(String(format: "%@ FINAL  audio=%5.2fs  wav=%7d B  latency=%5d ms  chars=%3d  retries=%d",
                         at(), e.audioSeconds, e.wavBytes, e.latencyMs, e.textChars, e.retries))
        }
        engine.startSession(language: "zh-tw") { raw in
            print("\(at()) panel text <- \(String(TranscriptFormatter.format(raw, mode: "zh-tw").suffix(40)))")
        }
        let chunk = 1600 * MemoryLayout<Int16>.size
        var offset = pcm.startIndex
        while offset < pcm.endIndex {
            let end = min(offset + chunk, pcm.endIndex)
            engine.feed(pcm.subdata(in: offset..<end))
            offset = end
            Thread.sleep(forTimeInterval: 0.1)
        }
        let stopAt = Date()
        print("\(at()) hotkey stop: finish()")
        let done = DispatchSemaphore(value: 0)
        engine.finish { raw in
            let text = TranscriptFormatter.format(raw, mode: "zh-tw")
            print(String(format: "final text (%d chars, %.2fs after stop): %@", text.count, Date().timeIntervalSince(stopAt), text))
            done.signal()
        }
        done.wait()
        exit(0)
    }

    /// AirType --selftest-last-input [wav]: LastInputStore round trip under AIRTYPE_HOME (use a scratch dir), then, with a
    /// 16 kHz mono wav, the replay path: save the wav as the last input, load it back, and transcribe the loaded audio
    /// with the selected engine fed in 100 ms chunks (cancel -> startSession -> feed -> finish, as the panel button does).
    private static func runLastInputTest(wavPath: String?) -> Never {
        setvbuf(stdout, nil, _IONBF, 0)
        print("file: \(LastInputStore.fileURL.path)")
        var failed = 0
        func check(_ ok: Bool, _ label: String) {
            print((ok ? "ok   " : "FAIL ") + label)
            if !ok { failed += 1 }
        }
        try? FileManager.default.removeItem(at: LastInputStore.fileURL)
        check(!LastInputStore.hasPrevious, "no previous before first save")
        check(LastInputStore.load() == nil, "load() is nil before first save")
        LastInputStore.save(pcm: Data())
        check(!LastInputStore.hasPrevious, "empty audio is not stored")
        let first = Data((0..<32_000).flatMap { i -> [UInt8] in
            let v = Int16(truncatingIfNeeded: i % 2000 - 1000)
            return [UInt8(truncatingIfNeeded: v), UInt8(truncatingIfNeeded: v >> 8)]
        })
        LastInputStore.save(pcm: first)
        check(LastInputStore.hasPrevious, "hasPrevious after save")
        check(LastInputStore.load() == first, "load returns the saved PCM byte for byte (\(first.count) bytes)")
        let second = first.prefix(16_000) + Data(repeating: 7, count: 100)
        LastInputStore.save(pcm: Data(second))
        check(LastInputStore.load() == Data(second), "second save overwrites the first")
        let header = (try? Data(contentsOf: LastInputStore.fileURL).prefix(4)).map { String(decoding: $0, as: UTF8.self) }
        check(header == "RIFF", "file is a WAV")
        guard let wavPath else { exit(failed == 0 ? 0 : 1) }

        guard let data = FileManager.default.contents(atPath: wavPath), let pcm = LabRecordingStore.pcmFromWav(data) else {
            print("cannot read 16 kHz mono 16-bit wav \(wavPath)")
            exit(2)
        }
        LastInputStore.save(pcm: pcm)
        guard let loaded = LastInputStore.load() else { print("FAIL load after wav save"); exit(1) }
        check(loaded == pcm, "wav PCM round trip")
        let kind = ASREngineKind.current
        if kind.isRemote {
            let store = ConfigStore()
            try? store.load()
            RemoteWhisperSettings.configure(backend: store.config.backend, auth: store.config.webui.auth, remoteASR: store.config.remoteASR)
        }
        let engine = kind.makeEngine()
        print("engine: \(engine.kind.rawValue)")
        let ready = DispatchSemaphore(value: 0)
        engine.load { state in
            guard state == .ready else { print("load failed: \(state)"); exit(1) }
            ready.signal()
        }
        ready.wait()
        let started = Date()
        // Simulates the live session that the click replaces, then swaps it for the stored audio.
        engine.startSession(language: kind.isRemote ? "zh-tw" : "zh") { _ in }
        engine.feed(Data(repeating: 0, count: 3_200))
        engine.cancel()
        engine.startSession(language: kind.isRemote ? "zh-tw" : "zh") { _ in }
        let chunk = 1600 * MemoryLayout<Int16>.size
        var offset = loaded.startIndex
        while offset < loaded.endIndex {
            let end = min(offset + chunk, loaded.endIndex)
            engine.feed(loaded.subdata(in: offset..<end))
            offset = end
        }
        let done = DispatchSemaphore(value: 0)
        engine.finish { raw in
            let text = TranscriptFormatter.format(raw, mode: "zh-tw")
            print(String(format: "[replay result after %.2fs] %@", Date().timeIntervalSince(started), text))
            check(!text.isEmpty, "replay produced a transcript")
            done.signal()
        }
        done.wait()
        exit(failed == 0 ? 0 : 1)
    }

    /// AirType --selftest-dashboard: WordCounter cases, then opens history.sqlite under AIRTYPE_HOME (point it at a COPY),
    /// which runs the schema migration + word_count backfill, and prints the Dashboard aggregates with timing.
    private static func runDashboardTest() -> Never {
        let cases: [(String, Int)] = [
            ("", 0),
            ("今天天氣很好。", 6),
            ("Hello, world!", 2),
            ("我用 Swift 寫 app", 5),
            ("don't stop-gap 2026", 3),
            ("こんにちは 世界", 7),
            ("  ，。！？  ", 0)
        ]
        var failed = 0
        for (text, expected) in cases {
            let got = WordCounter.count(text)
            if got != expected {
                failed += 1
                print("FAIL WordCounter(\(text)) = \(got), expected \(expected)")
            }
        }
        print("WordCounter: \(cases.count - failed)/\(cases.count) ok")
        print("db: \(AirTypeHome.historyDB.path)")
        let store = HistoryStore.shared
        if CommandLine.arguments.contains("--insert-sample") {
            // Writes one row through the real insert path (only use with AIRTYPE_HOME pointing at a copy).
            store.recordVoiceAsync(
                asrText: "selftest 測試 sample", llmText: nil, asrBackend: "local", asrEngine: "selftest",
                asrModel: "selftest", asrEndpoint: nil, llmEnabled: false, llmModel: nil, llmEndpoint: nil,
                result: "COMPLETE", durationMs: 2000, appName: "SelfTestApp", appBundleID: "com.apple.TextEdit"
            )
        }
        for run in 1...2 {
            let s = store.dashboardStats()
            print(String(format: "run %d: %.1f ms", run, s.queryMs))
            if run == 2 {
                print("words total=\(s.wordsTotal) today=\(s.wordsToday) week=\(s.wordsWeek) month=\(s.wordsMonth)")
                print("dictations total=\(s.dictationsTotal) week=\(s.dictationsWeek)")
                print("pace wpm=\(s.wordsPerMinute.map { String(format: "%.1f", $0) } ?? "nil") (words=\(s.pacedWords) ms=\(s.pacedDurationMs))")
                print(String(format: "time saved total=%.0fs week=%.0fs", s.timeSavedSecondsTotal, s.timeSavedSecondsWeek))
                print("streak current=\(s.currentStreak) longest=\(s.longestStreak) activeDays=\(s.days.count)")
                print("apps=\(s.apps.count): " + s.apps.prefix(6).map { "\($0.name.isEmpty ? "Unknown" : $0.name)=\($0.words)" }.joined(separator: ", "))
                print("recent=\(s.recent.count): " + s.recent.map { "\($0.createdAt) \($0.appName ?? "-") \($0.words)w \($0.durationMs ?? -1)ms" }.joined(separator: " | "))
            }
        }
        exit(failed == 0 ? 0 : 1)
    }

    private static func runConfigTest() -> Never {
        let store = ConfigStore()
        do { try store.load() } catch { print("load failed: \(error)"); exit(1) }
        let remote = store.config.remoteASR
        let target = RemoteASRTarget(
            endpoint: RemoteWhisperSettings.normalize(remote.endpoint) ?? store.config.backend.remoteEndpoint,
            protocolKind: RemoteASRProtocol(rawValue: remote.protocolName) ?? .webuiIME,
            model: remote.model, apiKey: remote.apiKey, auth: store.config.webui.auth)
        let done = DispatchSemaphore(value: 0)
        Task.detached {
            let list = await BackendClient().listRemoteModels(target: target)
            print("models endpoint=\(target.endpoint) protocol=\(list.detectedProtocol?.rawValue ?? "none") count=\(list.models.count)")
            print("models: \(list.models.joined(separator: ", "))")
            print("note: \(list.note)")
            done.signal()
        }
        done.wait()
        store.replaceAndSave(store.config)
        print("saved: \(store.filePath)")
        exit(0)
    }
}
