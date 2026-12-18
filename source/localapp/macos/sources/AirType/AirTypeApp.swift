import SwiftUI

@main
struct AirTypeApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate

    var body: some Scene {
        Settings {
            EmptyView()
        }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var coordinator: AirTypeCoordinator?

    func applicationDidFinishLaunching(_ notification: Notification) {
        if SelfTest.runIfRequested() { return }
        switch SingleInstanceLock.shared.acquire() {
        case .acquired:
            break
        case .heldByOther(let pid):
            let holder = pid.map { "PID \($0)" } ?? "unknown PID"
            let message = "[AirType] Another AirType Local App instance is already running (\(holder), lock \(SingleInstanceLock.defaultURL.path)); exiting PID \(ProcessInfo.processInfo.processIdentifier).\n"
            FileHandle.standardError.write(Data(message.utf8))
            // Append to the existing log; do not call startNewRunLog(), which would wipe the running instance's log.
            Logger.shared.log(String(message.dropFirst("[AirType] ".count)).trimmingCharacters(in: .newlines))
            exit(0)
        case .failed(let message):
            let text = "[AirType] Single-instance lock unavailable: \(message); continuing without lock.\n"
            FileHandle.standardError.write(Data(text.utf8))
            Logger.shared.log(String(text.dropFirst("[AirType] ".count)).trimmingCharacters(in: .newlines))
        }
        Logger.shared.startNewRunLog()
        NSApp.applicationIconImage = AirTypeIcon.appIcon()
        NSApp.setActivationPolicy(.accessory)
        coordinator = AirTypeCoordinator()
        coordinator?.start()
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        for url in urls {
            coordinator?.handleOpenURL(url)
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        coordinator?.stop()
    }
}
