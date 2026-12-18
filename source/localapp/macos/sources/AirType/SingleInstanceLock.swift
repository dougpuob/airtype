import Foundation
import Darwin

/// Process-wide single-instance guard for the AirType Local App.
///
/// Uses a POSIX advisory lock (flock LOCK_EX | LOCK_NB) on
/// ~/.airtype/airtype-localapp.lock (or $AIRTYPE_HOME/airtype-localapp.lock).
/// The kernel releases the lock when the process exits, even on a crash,
/// so a stale lock file never blocks the next launch. Because the lock lives in
/// the file rather than in LaunchServices, it also works across the bundled
/// AirType.app and the bare swift build debug binary.
final class SingleInstanceLock {
    /// Lock held by the running app for its whole lifetime.
    static let shared = SingleInstanceLock(url: SingleInstanceLock.defaultURL)

    static var defaultURL: URL {
        AirTypeHome.root.appendingPathComponent("airtype-localapp.lock")
    }

    enum AcquireResult: Equatable {
        /// This process now holds the lock.
        case acquired
        /// Another live process holds the lock (its PID if it could be read).
        case heldByOther(pid: pid_t?)
        /// The lock file could not be opened or locked for another reason.
        case failed(message: String)
    }

    let url: URL
    private var fd: Int32 = -1

    init(url: URL) {
        self.url = url
    }

    var isHeld: Bool { fd >= 0 }

    /// Try to take the lock without blocking.
    func acquire() -> AcquireResult {
        if fd >= 0 { return .acquired }

        let directory = url.deletingLastPathComponent()
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        } catch {
            return .failed(message: "cannot create \(directory.path): \(error.localizedDescription)")
        }

        let opened = open(url.path, O_RDWR | O_CREAT | O_CLOEXEC, 0o644)
        guard opened >= 0 else {
            return .failed(message: "cannot open \(url.path): \(String(cString: strerror(errno)))")
        }

        if flock(opened, LOCK_EX | LOCK_NB) != 0 {
            let code = errno
            close(opened)
            if code == EWOULDBLOCK || code == EAGAIN {
                return .heldByOther(pid: Self.readPID(at: url))
            }
            return .failed(message: "flock \(url.path) failed: \(String(cString: strerror(code)))")
        }

        // Record our PID so a rejected second instance can report who holds the lock.
        let pidText = "\(getpid())\n"
        _ = ftruncate(opened, 0)
        _ = lseek(opened, 0, SEEK_SET)
        pidText.withCString { pointer in
            _ = write(opened, pointer, strlen(pointer))
        }

        fd = opened
        return .acquired
    }

    /// Release the lock (normally only needed by tests; process exit releases it).
    func release() {
        guard fd >= 0 else { return }
        _ = flock(fd, LOCK_UN)
        close(fd)
        fd = -1
    }

    /// PID written into the lock file by the process that holds it, if readable.
    static func readPID(at url: URL) -> pid_t? {
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { return nil }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let value = pid_t(trimmed), value > 0 else { return nil }
        return value
    }

    deinit {
        release()
    }
}
