import Foundation

/// Merged from localapp (AirTypeMac): Remote ASR through the AirType WebUI, which forwards the WAV to
/// whisper.cpp `whisper-server` (`POST {endpoint}/api/transcribe/ime`, multipart, HTTP Basic from [webui.auth]).
/// This app never starts uvicorn itself (no BackendProcessManager): the WebUI must already be running at the
/// selected endpoint (e.g. https://airtype.dougpuob.uk on msm4max, or http://localhost:8003).
///
/// Not streaming. PCM is buffered while recording and uploaded once on stop; that final text is what gets pasted
/// (Live Typing is disabled while Remote is selected). Test feature: while recording, every partialIntervalSeconds
/// (default 5 s, env AIRTYPE_REMOTE_PARTIAL_SEC, 0 = off) the WHOLE recording so far is uploaded as a preview
/// (0-5 s, 0-10 s, 0-15 s ...). Previews have no retries, are skipped while the previous one is still in flight,
/// and only feed the floating panel (onUpdate), never the target app.

/// Wire protocol of the remote server.
enum RemoteASRProtocol: String, CaseIterable {
    /// AirType WebUI `/api/transcribe/ime` (whisper.cpp behind it), HTTP Basic from [webui.auth].
    case webuiIME = "webui-ime"
    /// OpenAI-compatible `POST /v1/audio/transcriptions` (e.g. oMLX + mlx-audio STT model),
    /// `model` + Bearer API key from [localapp.remote-asr].
    case openAITranscriptions = "openai"

    var title: String {
        switch self {
        case .webuiIME: return "AirType WebUI"
        case .openAITranscriptions: return "OpenAI Compatible"
        }
    }
}

/// Everything needed to talk to one remote ASR server.
struct RemoteASRTarget {
    var endpoint: String
    var protocolKind: RemoteASRProtocol
    var model: String
    var apiKey: String
    var auth: WebUIAuthConfig
    /// Optional OpenAI transcriptions `prompt` (empty = omit).
    var prompt: String = ""
}

/// Remote endpoint choices + auth, populated by the coordinator from the config
/// ([localapp.backend-endpoint] remote_endpoint / local_endpoint, [webui.auth]) and UserDefaults.
/// Read and written on the main thread only.
enum RemoteWhisperSettings {
    static let endpointDefaultsKey = "asrRemoteEndpoint"
    /// Env override: AIRTYPE_REMOTE_ENDPOINT=https://host (always listed first and selected).
    static var envEndpoint: String? {
        let raw = ProcessInfo.processInfo.environment["AIRTYPE_REMOTE_ENDPOINT"]?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return raw.isEmpty ? nil : normalize(raw)
    }

    static let profileDefaultsKey = "asrRemoteProfile"
    static var endpoints: [String] = []
    static var defaultEndpoint = ""
    static var auth = WebUIAuthConfig()
    /// Named profiles from [[localapp.remote-asr]]. The menu shows `name`, not the URL.
    static var profiles: [RemoteASRConfig] = []
    /// Active profile from config (`default-remote-asr-name`) before the menu overrides it.
    static var remoteASR = RemoteASRConfig()

    static func configure(
        backend: BackendConfig,
        auth: WebUIAuthConfig,
        remoteASR: RemoteASRConfig = RemoteASRConfig(),
        profiles: [RemoteASRConfig] = []
    ) {
        self.remoteASR = remoteASR
        let named = profiles.filter { normalize($0.endpoint) != nil }
        if named.isEmpty, normalize(remoteASR.endpoint) != nil {
            self.profiles = [remoteASR]
        } else {
            self.profiles = named
        }
        // Legacy URL list, used only when there is no named profile.
        var list: [String] = []
        for candidate in [envEndpoint, normalize(remoteASR.endpoint), normalize(backend.remoteEndpoint), normalize(backend.localEndpoint)] {
            guard let value = candidate, !value.isEmpty, !list.contains(value) else { continue }
            list.append(value)
        }
        endpoints = list
        let configPreferred = backend.mode.lowercased() == "local" ? backend.remoteEndpoint : backend.selectedEndpoint
        defaultEndpoint = envEndpoint ?? normalize(remoteASR.endpoint) ?? normalize(configPreferred) ?? list.first ?? ""
        if defaultEndpoint.isEmpty { defaultEndpoint = list.first ?? "" }
        self.auth = auth
    }

    /// Menu / Behavior rows. Named profiles win; bare backend URLs are only a fallback.
    static var menuProfiles: [RemoteASRConfig] {
        if !profiles.isEmpty { return profiles }
        return endpoints.map { endpoint in
            var profile = RemoteASRConfig()
            profile.name = endpoint
            profile.endpoint = endpoint
            return profile
        }
    }

    static func title(for profile: RemoteASRConfig) -> String {
        let name = profile.name.trimmingCharacters(in: .whitespacesAndNewlines)
        return name.isEmpty ? (normalize(profile.endpoint) ?? "") : name
    }

    /// Env override > menu profile name > legacy stored URL > config's active profile.
    static var selectedProfile: RemoteASRConfig {
        if let env = envEndpoint {
            if let match = profiles.first(where: { normalize($0.endpoint) == env && $0.name == storedProfileName }) {
                return match
            }
            if let match = profiles.first(where: { normalize($0.endpoint) == env }) {
                return match
            }
            var synthetic = RemoteASRConfig()
            synthetic.name = env
            synthetic.endpoint = env
            return synthetic
        }
        if let name = storedProfileName, let match = profiles.first(where: { $0.name == name }) {
            return match
        }
        if let stored = UserDefaults.standard.string(forKey: endpointDefaultsKey),
           let endpoint = normalize(stored) {
            if let match = profiles.first(where: { $0.name == remoteASR.name && normalize($0.endpoint) == endpoint }) {
                return match
            }
            if let match = profiles.first(where: { normalize($0.endpoint) == endpoint }) {
                return match
            }
        }
        if let match = profiles.first(where: { $0.name == remoteASR.name }) {
            return match
        }
        return profiles.first ?? remoteASR
    }

    /// Env override > menu choice (UserDefaults, if still configured) > config remote_endpoint.
    static var selectedEndpoint: String {
        normalize(selectedProfile.endpoint) ?? defaultEndpoint
    }

    static func select(_ endpoint: String) {
        UserDefaults.standard.set(endpoint, forKey: endpointDefaultsKey)
        if let match = profiles.first(where: { normalize($0.endpoint) == normalize(endpoint) }) {
            UserDefaults.standard.set(match.name, forKey: profileDefaultsKey)
        }
    }

    static func select(profile name: String) {
        UserDefaults.standard.set(name, forKey: profileDefaultsKey)
        if let match = menuProfiles.first(where: { $0.name == name }),
           let endpoint = normalize(match.endpoint) {
            UserDefaults.standard.set(endpoint, forKey: endpointDefaultsKey)
        }
    }

    static func target(for profile: RemoteASRConfig) -> RemoteASRTarget {
        let endpoint = normalize(profile.endpoint) ?? profile.endpoint
        return RemoteASRTarget(
            endpoint: endpoint,
            protocolKind: RemoteASRProtocol(rawValue: profile.protocolName) ?? .webuiIME,
            model: profile.model,
            apiKey: profile.apiKey,
            auth: auth,
            prompt: profile.prompt
        )
    }

    /// Protocol / model / key for an endpoint. The selected profile wins when several share one URL.
    static func target(for endpoint: String) -> RemoteASRTarget {
        if let configured = normalize(selectedProfile.endpoint), configured == normalize(endpoint) {
            return target(for: selectedProfile)
        }
        if let profile = profiles.first(where: { normalize($0.endpoint) == normalize(endpoint) }) {
            return target(for: profile)
        }
        return RemoteASRTarget(endpoint: endpoint, protocolKind: .webuiIME, model: "", apiKey: "", auth: auth)
    }

    private static var storedProfileName: String? {
        let raw = UserDefaults.standard.string(forKey: profileDefaultsKey)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return raw.isEmpty ? nil : raw
    }

    /// OpenAI `language` (ISO-639-1); nil lets the server auto-detect.
    static func openAILanguage(forMode mode: String) -> String? {
        switch mode {
        case "en": return "en"
        case "zh-tw", "zh-cn": return "zh"
        default: return nil
        }
    }

    static func normalize(_ raw: String) -> String? {
        var value = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        while value.hasSuffix("/") { value.removeLast() }
        return value.isEmpty ? nil : value
    }

    /// WebUI only knows "zh-tw" / "zh-cn" (it maps both to whisper "zh" and runs OpenCC s2twp / t2s);
    /// other values are passed straight to whisper-server. So:
    ///   zh-tw, auto-tw → zh-tw;  zh-cn, auto-cn → zh-cn;  en → en (best effort, no OpenCC on the server).
    /// Auto is not sent as "auto" because the WebUI would skip its script conversion; local
    /// TranscriptFormatter still applies the app's own OpenCC / numerals / polish afterwards.
    static func webuiLanguage(forMode mode: String) -> String {
        switch mode {
        case "en": return "en"
        case "zh-cn", "auto-cn": return "zh-cn"
        default: return "zh-tw"
        }
    }
}

/// One partial (preview) upload, for the evaluation log and --selftest-remote-partial.
struct RemotePartialEvent {
    var seq: Int
    var audioSeconds: Double
    var wavBytes: Int
    var latencyMs: Int
    var textChars: Int
    /// applied | skipped_in_flight | skipped_too_short | skipped_empty | stale_older | stale_session_ended | failed
    var outcome: String
    var text: String
}

/// The final (hotkey stop) upload.
struct RemoteFinalEvent {
    var audioSeconds: Double
    var wavBytes: Int
    var latencyMs: Int
    var textChars: Int
    var retries: Int
    var text: String
}

final class RemoteWhisperEngine: ASREngine {
    let kind: ASREngineKind = .remoteWhisper
    private(set) var state: ASREngineState = .notLoaded
    let endpoint: String
    let target: RemoteASRTarget
    private let client = BackendClient()
    private let lock = NSLock()
    private var pcm = Data()
    private var language = "zh-tw"
    private var openAILanguage: String?
    private var sessionID = 0
    private var task: Task<Void, Never>?
    /// Called on the main queue just before each retry (1...3) after a failed ASR request.
    var onRetry: ((Int) -> Void)?
    /// Evaluation hooks (any thread). Every partial / final request is also written to the run log.
    var onPartialEvent: ((RemotePartialEvent) -> Void)?
    var onFinalEvent: ((RemoteFinalEvent) -> Void)?

    /// Seconds between partial uploads while recording.
    static let partialIntervalDefaultSeconds: Double = 5
    /// AIRTYPE_REMOTE_PARTIAL_SEC overrides the default; 0 disables partials. Unset, negative or unparsable = default.
    static var partialIntervalSeconds: Double {
        guard let raw = ProcessInfo.processInfo.environment["AIRTYPE_REMOTE_PARTIAL_SEC"]?
            .trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty,
              let value = Double(raw), value >= 0 else { return partialIntervalDefaultSeconds }
        return value
    }

    // Partial-upload state, all guarded by lock.
    private var onUpdate: ((String) -> Void)?
    private var partialActive = false
    private var partialInterval: Double = 0
    private var partialTimer: DispatchSourceTimer?
    private var partialTask: Task<Void, Never>?
    private var partialInFlight = false
    private var partialSeq = 0
    private var newestAppliedSeq = 0
    private let partialQueue = DispatchQueue(label: "airtype.remote-asr.partial")

    private static let sampleRate = 16_000
    /// Same guard as AudioRecorder.stopAndMakeWav: under ~1 s of audio is not worth a round trip.
    private static let minimumPCMBytes = sampleRate * MemoryLayout<Int16>.size

    init(endpoint: String = RemoteWhisperSettings.selectedEndpoint) {
        self.endpoint = endpoint
        self.target = RemoteWhisperSettings.target(for: endpoint)
    }

    func load(completion: @escaping (ASREngineState) -> Void) {
        state = .loading
        guard !endpoint.isEmpty else {
            state = .failed("no remote endpoint configured ([localapp.backend-endpoint].remote_endpoint)")
            completion(state)
            return
        }
        Self.checkHealth(target: target) { [weak self] ok, detail in
            guard let self else { return }
            self.state = ok ? .ready : .failed(detail)
            Logger.shared.log("Remote ASR health: endpoint=\(self.endpoint), protocol=\(self.target.protocolKind.rawValue), "
                + "model=\(self.target.model), ok=\(ok), detail=\(detail)")
            completion(self.state)
        }
    }

    /// `language` here is the app's chinese-mode value (zh-tw / zh-cn / en / auto-tw / auto-cn).
    func startSession(language: String, onUpdate: @escaping (String) -> Void) {
        lock.lock()
        sessionID += 1
        pcm = Data()
        self.language = RemoteWhisperSettings.webuiLanguage(forMode: language)
        self.openAILanguage = RemoteWhisperSettings.openAILanguage(forMode: language)
        stopPartialsLocked()
        partialSeq = 0
        newestAppliedSeq = 0
        self.onUpdate = onUpdate
        partialInterval = Self.partialIntervalSeconds
        partialActive = partialInterval > 0
        lock.unlock()
    }

    func feed(_ data: Data) {
        lock.lock()
        pcm.append(data)
        // The partial clock starts with the first audio, so the ticks line up with the recording.
        if partialActive, partialTimer == nil {
            let session = sessionID
            let timer = DispatchSource.makeTimerSource(queue: partialQueue)
            timer.schedule(deadline: .now() + partialInterval, repeating: partialInterval)
            timer.setEventHandler { [weak self] in self?.partialTick(session: session) }
            partialTimer = timer
            timer.resume()
        }
        lock.unlock()
    }

    /// Stops the partial timer and cancels an in-flight partial request. Caller holds lock.
    private func stopPartialsLocked() {
        partialActive = false
        partialTimer?.cancel()
        partialTimer = nil
        partialTask?.cancel()
        partialTask = nil
        partialInFlight = false
    }

    private func partialTick(session: Int) {
        lock.lock()
        guard partialActive, session == sessionID else { lock.unlock(); return }
        partialSeq += 1
        let seq = partialSeq
        let recorded = pcm
        let audioSeconds = Double(recorded.count) / Double(Self.sampleRate * MemoryLayout<Int16>.size)
        if partialInFlight || recorded.count <= Self.minimumPCMBytes {
            lock.unlock()
            let outcome = recorded.count <= Self.minimumPCMBytes ? "skipped_too_short" : "skipped_in_flight"
            report(partial: RemotePartialEvent(seq: seq, audioSeconds: audioSeconds, wavBytes: 0, latencyMs: 0,
                                               textChars: 0, outcome: outcome, text: ""))
            return
        }
        partialInFlight = true
        let language = self.language
        let openAILanguage = self.openAILanguage
        let target = target
        let client = client
        // The Task body takes lock when it finishes, so it cannot get ahead of the assignment below.
        partialTask = Task { [weak self] in
            let wav = Self.makeWav(pcm: recorded, sampleRate: Self.sampleRate)
            let started = Date()
            var text = ""
            var failed = false
            do {
                // One attempt only: a failed preview is simply dropped.
                text = Self.flattenSegments(try await client.transcribe(
                    wavData: wav, target: target, webuiLanguage: language, openAILanguage: openAILanguage))
            } catch {
                failed = true
            }
            let latencyMs = Int(Date().timeIntervalSince(started) * 1000)
            self?.partialFinished(session: session, seq: seq, audioSeconds: audioSeconds, wavBytes: wav.count,
                                  latencyMs: latencyMs, text: text, failed: failed)
        }
        lock.unlock()
    }

    private func partialFinished(session: Int, seq: Int, audioSeconds: Double, wavBytes: Int,
                                 latencyMs: Int, text: String, failed: Bool) {
        lock.lock()
        let live = partialActive && session == sessionID
        var outcome: String
        var deliver: ((String) -> Void)?
        if !live {
            outcome = "stale_session_ended"
        } else {
            partialInFlight = false
            partialTask = nil
            if failed {
                outcome = "failed"
            } else if text.isEmpty {
                outcome = "skipped_empty"
            } else if seq <= newestAppliedSeq {
                outcome = "stale_older"
            } else {
                newestAppliedSeq = seq
                outcome = "applied"
                deliver = onUpdate
            }
        }
        lock.unlock()
        report(partial: RemotePartialEvent(seq: seq, audioSeconds: audioSeconds, wavBytes: wavBytes, latencyMs: latencyMs,
                                           textChars: text.count, outcome: outcome, text: text))
        deliver?(text)
    }

    private func report(partial e: RemotePartialEvent) {
        Logger.shared.log(String(
            format: "Remote partial #%d: audio_sec=%.2f, wav_bytes=%d, latency_ms=%d, text_chars=%d, result=%@",
            e.seq, e.audioSeconds, e.wavBytes, e.latencyMs, e.textChars, e.outcome))
        onPartialEvent?(e)
    }

    func finish(completion: @escaping (String) -> Void) {
        lock.lock()
        let recorded = pcm
        pcm = Data()
        let language = self.language
        let openAILanguage = self.openAILanguage
        let session = sessionID
        // Hotkey stop: no more previews, and an in-flight preview is cancelled so it cannot compete with the final upload.
        stopPartialsLocked()
        onUpdate = nil
        lock.unlock()

        guard recorded.count > Self.minimumPCMBytes else {
            Logger.shared.log("Remote Whisper skipped: recording too short, pcm_bytes=\(recorded.count)")
            completion("")
            return
        }
        let wav = Self.makeWav(pcm: recorded, sampleRate: Self.sampleRate)
        let target = target
        let client = client
        let audioSeconds = Double(recorded.count) / Double(Self.sampleRate * MemoryLayout<Int16>.size)
        let finalStartedAt = Date()
        task = Task { [weak self] in
            var text = ""
            let maxRetries = 3
            var retries = 0
            while true {
                do {
                    text = try await client.transcribe(wavData: wav, target: target,
                                                       webuiLanguage: language, openAILanguage: openAILanguage)
                    text = Self.flattenSegments(text)
                    break
                } catch {
                    Logger.shared.log("Remote ASR failed: endpoint=\(target.endpoint), error=\(error.localizedDescription)")
                    guard let self else { return }
                    if !self.isCurrent(session) || Task.isCancelled { return }
                    if retries >= maxRetries { break }
                    retries += 1
                    Logger.shared.log("Remote ASR retry \(retries)/\(maxRetries): endpoint=\(target.endpoint)")
                    let retryNumber = retries
                    await MainActor.run {
                        self.onRetry?(retryNumber)
                    }
                }
            }
            guard let self else { return }
            if !self.isCurrent(session) || Task.isCancelled { return }
            let latencyMs = Int(Date().timeIntervalSince(finalStartedAt) * 1000)
            Logger.shared.log(String(
                format: "Remote final: audio_sec=%.2f, wav_bytes=%d, latency_ms=%d, text_chars=%d, retries=%d",
                audioSeconds, wav.count, latencyMs, text.count, retries))
            self.onFinalEvent?(RemoteFinalEvent(audioSeconds: audioSeconds, wavBytes: wav.count, latencyMs: latencyMs,
                                                textChars: text.count, retries: retries, text: text))
            completion(text)
        }
    }

    private func isCurrent(_ session: Int) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return session == sessionID
    }

    func cancel() {
        lock.lock()
        sessionID += 1
        pcm = Data()
        stopPartialsLocked()
        onUpdate = nil
        lock.unlock()
        task?.cancel()
        task = nil
    }

    /// webui-ime: GET {endpoint}/api/health. openai: GET {endpoint}/v1/models (must be a JSON model list).
    static func checkHealth(target: RemoteASRTarget, completion: @escaping (Bool, String) -> Void) {
        let path = target.protocolKind == .openAITranscriptions ? "/v1/models" : "/api/health"
        guard let url = URL(string: target.endpoint + path) else {
            completion(false, "invalid endpoint \(target.endpoint)")
            return
        }
        var request = URLRequest(url: url, timeoutInterval: 5)
        BackendClient.applyAuth(target: target, to: &request)
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let error {
                completion(false, "unreachable: \(error.localizedDescription)")
                return
            }
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            guard (200..<300).contains(status) else {
                completion(false, "\(path) status=\(status)")
                return
            }
            if target.protocolKind == .openAITranscriptions, BackendClient.parseOpenAIModelIDs(data ?? Data()) == nil {
                completion(false, "\(path) is not an OpenAI model list")
                return
            }
            completion(true, "\(path) status=\(status)")
        }.resume()
    }

    /// Some models (e.g. VibeVoice-ASR) return a JSON array of segments as the text.
    /// Join their "Content" fields, skipping bracketed tags like [Silence].
    static func flattenSegments(_ raw: String) -> String {
        let t = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard t.hasPrefix("["), let d = t.data(using: .utf8),
              let arr = try? JSONSerialization.jsonObject(with: d) as? [[String: Any]] else { return raw }
        let parts = arr.compactMap { seg -> String? in
            guard let c = (seg["Content"] ?? seg["content"] ?? seg["text"]) as? String else { return nil }
            let s = c.trimmingCharacters(in: .whitespacesAndNewlines)
            if s.isEmpty || (s.hasPrefix("[") && s.hasSuffix("]")) { return nil }
            return s
        }
        return parts.isEmpty && !arr.isEmpty ? "" : parts.joined(separator: " ")
    }

    static func makeWav(pcm: Data, sampleRate: Int) -> Data {
        var data = Data()
        data.appendString("RIFF")
        data.appendLittleEndian(UInt32(36 + pcm.count))
        data.appendString("WAVE")
        data.appendString("fmt ")
        data.appendLittleEndian(UInt32(16))
        data.appendLittleEndian(UInt16(1))           // PCM
        data.appendLittleEndian(UInt16(1))           // mono
        data.appendLittleEndian(UInt32(sampleRate))
        data.appendLittleEndian(UInt32(sampleRate * 2))
        data.appendLittleEndian(UInt16(2))           // block align
        data.appendLittleEndian(UInt16(16))          // bits per sample
        data.appendString("data")
        data.appendLittleEndian(UInt32(pcm.count))
        data.append(pcm)
        return data
    }
}
