import Foundation

/// The last dictation's audio, kept by AirType itself (independent of the optional voice_audio_dir archive):
/// ~/.airtype/last-input.wav (or $AIRTYPE_HOME/last-input.wav), 16 kHz mono Int16 WAV, overwritten at the end of every
/// recording whether its transcription succeeded, failed or was cancelled. The floating panel's "previous input"
/// button feeds this audio to the selected ASR engine instead of the recording in progress.
/// All access goes through one serial queue, so a load always sees every earlier save.
enum LastInputStore {
    private static let queue = DispatchQueue(label: "airtype.last-input", qos: .utility)

    static var fileURL: URL { AirTypeHome.root.appendingPathComponent("last-input.wav") }

    /// Overwrites the stored audio (asynchronously, atomically). Empty audio is ignored.
    static func save(pcm: Data) {
        guard !pcm.isEmpty else { return }
        queue.async {
            do {
                try FileManager.default.createDirectory(at: AirTypeHome.root, withIntermediateDirectories: true)
                try RemoteWhisperEngine.makeWav(pcm: pcm, sampleRate: 16_000).write(to: fileURL, options: .atomic)
                Logger.shared.log("Last input saved: \(fileURL.path) pcm_bytes=\(pcm.count)")
            } catch {
                Logger.shared.log("Last input save failed: \(error.localizedDescription)")
            }
        }
    }

    /// The stored PCM, or nil when there is none (or the file is not 16 kHz mono 16-bit WAV).
    static func load() -> Data? {
        queue.sync {
            guard let data = FileManager.default.contents(atPath: fileURL.path),
                  let pcm = LabRecordingStore.pcmFromWav(data), !pcm.isEmpty else { return nil }
            return pcm
        }
    }

    static var hasPrevious: Bool {
        queue.sync {
            let size = (try? FileManager.default.attributesOfItem(atPath: fileURL.path)[.size] as? Int) ?? 0
            return size > 44
        }
    }
}
