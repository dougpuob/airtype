import Foundation
import Darwin

// Standalone test (Package.swift has no test target; same style as ObsidianImportCompletionTests.swift):
//   swiftc -swift-version 5 sources/AirType/AirTypeHome.swift sources/AirType/SingleInstanceLock.swift \
//     tests/SingleInstanceLockTests.swift -o /tmp/single-instance-lock-tests && /tmp/single-instance-lock-tests
// Uses a temp lock path only; never touches ~/.airtype.

var failed = 0
func check(_ condition: Bool, _ message: String) {
    if condition {
        print("PASS \(message)")
    } else {
        failed += 1
        print("FAIL \(message)")
    }
}

@main
struct SingleInstanceLockTestMain {
    static func main() {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("airtype-lock-test-\(UUID().uuidString)", isDirectory: true)
        let lockURL = dir.appendingPathComponent("nested", isDirectory: true)
            .appendingPathComponent("airtype-localapp.lock")
        defer { try? FileManager.default.removeItem(at: dir) }

        // 1. First acquire creates the directory and takes the lock, writing our PID.
        let first = SingleInstanceLock(url: lockURL)
        check(first.acquire() == .acquired, "first acquire succeeds (and creates missing parent dirs)")
        check(first.isHeld, "first lock reports held")
        check(SingleInstanceLock.readPID(at: lockURL) == getpid(), "lock file records the holding PID")

        // 2. A second concurrent acquire on the same path is rejected and reports the holder PID.
        let second = SingleInstanceLock(url: lockURL)
        let secondResult = second.acquire()
        check(secondResult == .heldByOther(pid: getpid()), "second concurrent acquire is rejected with holder PID (got \(secondResult))")
        check(!second.isHeld, "rejected lock is not marked held")

        // 3. Re-acquiring on the holder itself is idempotent.
        check(first.acquire() == .acquired, "holder re-acquire is idempotent")

        // 4. After release, a new acquire succeeds.
        first.release()
        check(!first.isHeld, "released lock reports not held")
        let third = SingleInstanceLock(url: lockURL)
        check(third.acquire() == .acquired, "acquire succeeds after release")
        check(second.acquire() == .heldByOther(pid: getpid()), "another instance is rejected again while re-held")
        third.release()

        // 5. The lock disappears when the holding process exits (simulated with a child process).
        let child = Process()
        child.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        child.arguments = ["-c", """
        import fcntl, os, sys, time
        fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0); os.write(fd, str(os.getpid()).encode())
        print("locked", flush=True)
        time.sleep(30)
        """, lockURL.path]
        let pipe = Pipe()
        child.standardOutput = pipe
        do {
            try child.run()
            _ = pipe.fileHandleForReading.availableData
            let blocked = SingleInstanceLock(url: lockURL)
            let blockedResult = blocked.acquire()
            check(blockedResult == .heldByOther(pid: child.processIdentifier),
                  "acquire is rejected while a child process holds the lock, reporting the child PID (got \(blockedResult))")
            child.terminate()
            child.waitUntilExit()
            let afterExit = SingleInstanceLock(url: lockURL)
            check(afterExit.acquire() == .acquired, "acquire succeeds after the holding process exits")
            afterExit.release()
        } catch {
            check(false, "child process test could not start: \(error)")
        }

        // 6. Default path points at ~/.airtype/airtype-localapp.lock (or $AIRTYPE_HOME).
        check(SingleInstanceLock.defaultURL.lastPathComponent == "airtype-localapp.lock"
              && SingleInstanceLock.defaultURL.deletingLastPathComponent().standardizedFileURL
                 == AirTypeHome.root.standardizedFileURL,
              "default lock path is <AirType home>/airtype-localapp.lock")

        if failed == 0 {
            print("All single-instance lock tests passed")
            exit(0)
        }
        print("\(failed) single-instance lock test(s) failed")
        exit(1)
    }
}
