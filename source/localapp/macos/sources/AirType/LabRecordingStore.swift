import AVFoundation
import Foundation

/// Saved Lab recordings: WAV 16 kHz mono Int16 (the same container the remote ASR path uploads) under
/// ~/.airtype/lab/recordings/ (or $AIRTYPE_HOME/lab/recordings). Keeps only the newest `keepCount` files;
/// older `lab-*.wav` files in that folder are deleted. Other files and folders are never touched.
enum LabRecordingStore {
    struct Recording {
        let url: URL
        let date: Date
        let seconds: Double
        let pcm: Data
    }

    static let keepCount = 3
    private static let fileDateFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyyMMdd-HHmmss"
        return f
    }()

    static var defaultDirectory: URL {
        AirTypeHome.root.appendingPathComponent("lab/recordings", isDirectory: true)
    }

    /// Lab recording files, newest first. Name `lab-yyyyMMdd-HHmmss.wav` (+ `-N` if same second).
    static func files(in directory: URL) -> [URL] {
        let names = (try? FileManager.default.contentsOfDirectory(atPath: directory.path)) ?? []
        let mine = names.filter { $0.hasPrefix("lab-") && $0.hasSuffix(".wav") }
        return mine.sorted { a, b in
            let da = date(of: directory.appendingPathComponent(a))
            let db = date(of: directory.appendingPathComponent(b))
            if da != db { return da > db }
            return a > b
        }.map { directory.appendingPathComponent($0) }
    }

    private static func date(of url: URL) -> Date {
        let name = url.deletingPathExtension().lastPathComponent
        let stamp = String(name.dropFirst(4).prefix(15))
        if let d = fileDateFormatter.date(from: stamp) { return d }
        let attrs = try? FileManager.default.attributesOfItem(atPath: url.path)
        return (attrs?[.creationDate] as? Date) ?? (attrs?[.modificationDate] as? Date) ?? .distantPast
    }

    /// Saves the 16 kHz Int16 PCM as WAV, then prunes to the newest `keepCount`.
    @discardableResult
    static func save(pcm: Data, date: Date = Date(), in directory: URL = defaultDirectory) throws -> URL {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let base = "lab-" + fileDateFormatter.string(from: date)
        var url = directory.appendingPathComponent(base + ".wav")
        var suffix = 2
        while FileManager.default.fileExists(atPath: url.path) {
            url = directory.appendingPathComponent("\(base)-\(suffix).wav")
            suffix += 1
        }
        try RemoteWhisperEngine.makeWav(pcm: pcm, sampleRate: 16_000).write(to: url, options: .atomic)
        prune(in: directory)
        return url
    }

    /// Deletes the oldest Lab recordings beyond `keepCount`.
    static func prune(in directory: URL = defaultDirectory) {
        let list = files(in: directory)
        guard list.count > keepCount else { return }
        for url in list[keepCount...] {
            try? FileManager.default.removeItem(at: url)
        }
    }

    /// All kept recordings with their PCM (files that cannot be read as 16 kHz mono 16-bit WAV are skipped), newest first.
    static func loadAll(in directory: URL = defaultDirectory) -> [Recording] {
        files(in: directory).prefix(keepCount).compactMap { url in
            guard let data = FileManager.default.contents(atPath: url.path), let pcm = pcmFromWav(data) else { return nil }
            return Recording(url: url, date: date(of: url), seconds: Double(pcm.count) / 32_000.0, pcm: pcm)
        }
    }

    /// Finds the "data" chunk and checks 16 kHz mono 16-bit PCM in "fmt ". Returns nil for other formats.
    static func pcmFromWav(_ data: Data) -> Data? {
        guard data.count > 12, data[data.startIndex..<data.startIndex + 4] == Data("RIFF".utf8) else { return nil }
        var offset = data.startIndex + 12
        var formatOK = false
        while offset + 8 <= data.endIndex {
            let id = data[offset..<offset + 4]
            let size = Int(data[offset + 4..<offset + 8].enumerated().reduce(UInt32(0)) { $0 | (UInt32($1.element) << (8 * UInt32($1.offset))) })
            let body = offset + 8
            if id == Data("fmt ".utf8), body + 16 <= data.endIndex {
                func u16(_ i: Int) -> Int { Int(data[i]) | (Int(data[i + 1]) << 8) }
                func u32(_ i: Int) -> Int { u16(i) | (u16(i + 2) << 16) }
                formatOK = u16(body) == 1 && u16(body + 2) == 1 && u32(body + 4) == 16_000 && u16(body + 14) == 16
            }
            if id == Data("data".utf8) {
                guard formatOK else { return nil }
                let end = min(body + size, data.endIndex)
                return Data(data[body..<end])
            }
            offset = body + size + (size % 2)
        }
        return nil
    }
}

