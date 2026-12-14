import Foundation

/// localapp: optional "停錄後 LLM 整理" — after recording stops, send the final ASR text to the
/// LLM Endpoints profile chosen in Voice Input ▸ Behavior (or the default LLM profile when unset)
/// for typo / punctuation / proper-noun cleanup. Thinking follows that profile.
/// Any failure (network, timeout, empty / suspicious output) returns nil so the caller pastes the original ASR text.
enum TextPolisher {
    static let defaultsKey = "llmPolishEnabled"

    /// Menu toggle (default on). AIRTYPE_LLM_POLISH=0 forces it off.
    static var enabled: Bool {
        if ProcessInfo.processInfo.environment["AIRTYPE_LLM_POLISH"] == "0" { return false }
        return UserDefaults.standard.object(forKey: defaultsKey) as? Bool ?? true
    }

    /// Used when the chosen profile has no selected-model. AIRTYPE_LLM_POLISH_MODEL overrides either.
    static let defaultModel = "Qwen3.6-35B-A3B-MLX-6bit"

    /// Profile named in Voice Input ▸ Behavior.
    /// An empty or unknown name keeps the default LLM profile's endpoint and key, but clears
    /// `selectedModel` so polish stays on `defaultModel` until a profile is chosen.
    static func resolvedServer(named profileName: String, webui: WebUIConfig) -> LLMServerConfig {
        let servers = webui.llmServers.isEmpty ? [webui.llm] : webui.llmServers
        let wanted = profileName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !wanted.isEmpty, let match = servers.first(where: { $0.name == wanted }) {
            return match
        }
        let fallbackName = webui.selectedServerName.isEmpty ? webui.llm.name : webui.selectedServerName
        var fallback = servers.first(where: { $0.name == fallbackName }) ?? servers.first ?? webui.llm
        fallback.selectedModel = ""
        return fallback
    }

    /// Env override, then the profile's selected-model, then `defaultModel`.
    static func resolvedModel(for llm: LLMServerConfig) -> String {
        if let raw = ProcessInfo.processInfo.environment["AIRTYPE_LLM_POLISH_MODEL"]?
            .trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty {
            return raw
        }
        let selected = llm.selectedModel.trimmingCharacters(in: .whitespacesAndNewlines)
        return selected.isEmpty ? defaultModel : selected
    }

    static let systemPrompt = "你是中文語音輸入後處理。只修正明顯錯字、標點、專有名詞；若說話者提到「有幾點／幾項」、「第一、第二…」或「一是…二是…」等列舉，請在每一項前斷行，改成條列，每項一行，格式為「1. …」「2. …」，列表前的引言保留為獨立一行；沒有列舉就不要硬改成條列。口述常有重說、改口或換句話重講同一件事（例如「我想要你去。我想讓你去幫我做一件事情。」），遇到前後句意思相同或重疊時，請合併成一句自然的話（例：「我想讓你去幫我做一件事情。」），不要重複保留；以較完整、較後面的說法為主，若前句有後句沒有的細節則併入；不同的意思不可刪除，只去掉重複。保留中英夾雜與原意。數字保持阿拉伯數字。不要加標題、不要解釋、不要思考過程。只輸出整理後全文。"

    static var timeoutSeconds: TimeInterval {
        if let raw = ProcessInfo.processInfo.environment["AIRTYPE_LLM_POLISH_TIMEOUT"], let value = Double(raw), value > 0 {
            return value
        }
        return 15
    }

    /// Resolves the polish system prompt: trimmed override if non-empty, otherwise the built-in default.
    static func resolvedSystemPrompt(_ override: String?) -> String {
        let trimmed = (override ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? systemPrompt : trimmed
    }

    /// Builds the OpenAI-compatible /v1/chat/completions request used by LLM polish and by Settings > Lab merge.
    /// Returns nil when the endpoint URL or model is missing. Thinking follows the profile.
    static func chatRequest(
        llm: LLMServerConfig,
        systemPrompt: String,
        user: String,
        timeout: TimeInterval
    ) -> (request: URLRequest, model: String)? {
        let model = resolvedModel(for: llm)
        var base = llm.endpoint.trimmingCharacters(in: .whitespacesAndNewlines)
        while base.hasSuffix("/") { base.removeLast() }
        let urlString = base.hasSuffix("/v1") ? "\(base)/chat/completions" : "\(base)/v1/chat/completions"
        guard !model.isEmpty, let url = URL(string: urlString) else { return nil }

        let thinking = llm.thinking
        let body: [String: Any] = [
            "model": model,
            "stream": false,
            "temperature": 0.2,
            "messages": [
                ["role": "system", "content": systemPrompt],
                ["role": "user", "content": user],
            ],
            // Prefer config thinking; polish defaults to off when unset/false for speed.
            "chat_template_kwargs": ["enable_thinking": thinking],
            "think": thinking,
        ]
        var request = URLRequest(url: url, timeoutInterval: timeout)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        // Cloudflare in front of omlx.dougpuob.uk may challenge non-browser user agents.
        request.setValue(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36 AirType",
            forHTTPHeaderField: "User-Agent"
        )
        if !llm.apiKey.isEmpty {
            request.setValue("Bearer \(llm.apiKey)", forHTTPHeaderField: "Authorization")
        }
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        return (request, model)
    }

    /// choices[0].message.content of a chat-completions response, or nil.
    static func messageContent(from data: Data?) -> String? {
        guard let data,
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let choices = json["choices"] as? [[String: Any]],
              let message = choices.first?["message"] as? [String: Any],
              let content = message["content"] as? String else { return nil }
        return content
    }

    static func polish(_ text: String, llm: LLMServerConfig, systemPromptOverride: String? = nil, completion: @escaping (String?) -> Void) {
        let input = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !input.isEmpty else { completion(nil); return }
        guard let (request, model) = chatRequest(
            llm: llm,
            systemPrompt: resolvedSystemPrompt(systemPromptOverride),
            user: input,
            timeout: timeoutSeconds
        ) else {
            Logger.shared.log("LLM polish skipped: missing endpoint/model (profile=\(llm.name), endpoint=\(llm.endpoint), model=\(resolvedModel(for: llm)))")
            completion(nil)
            return
        }

        let started = Date()
        URLSession.shared.dataTask(with: request) { data, response, error in
            let elapsed = String(format: "%.2f", Date().timeIntervalSince(started))
            if let error {
                Logger.shared.log("LLM polish failed after \(elapsed)s: \(error.localizedDescription)")
                completion(nil)
                return
            }
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            guard status == 200, let content = messageContent(from: data) else {
                Logger.shared.log("LLM polish failed after \(elapsed)s: HTTP \(status), unexpected response")
                completion(nil)
                return
            }
            let cleaned = clean(content)
            guard isPlausible(cleaned, original: input) else {
                Logger.shared.log("LLM polish rejected after \(elapsed)s: implausible output chars=\(cleaned.count) vs input=\(input.count)")
                completion(nil)
                return
            }
            Logger.shared.log("LLM polish ok in \(elapsed)s profile=\(llm.name) model=\(model) chars \(input.count)->\(cleaned.count)")
            completion(cleaned)
        }.resume()
    }

    /// Drops any leaked reasoning (everything up to the last </think>) and wrapping code fences.
    static func clean(_ content: String) -> String {
        var text = content
        if let range = text.range(of: "</think>", options: .backwards) {
            text = String(text[range.upperBound...])
        }
        text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.hasPrefix("```") && text.hasSuffix("```") && text.count > 6 {
            text = String(text.dropFirst(3).dropLast(3))
            if let newline = text.firstIndex(of: "\n"), !text[..<newline].contains(" ") {
                text = String(text[text.index(after: newline)...])
            }
            text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return text
    }

    /// Cleanup should not change length much; reject answers / essays / truncations.
    private static func isPlausible(_ output: String, original: String) -> Bool {
        guard !output.isEmpty, !output.contains("<think>") else { return false }
        let maxCount = Int(Double(original.count) * 1.6) + 20
        let minCount = Int(Double(original.count) * 0.5)
        return output.count <= maxCount && output.count >= minCount
    }
}
