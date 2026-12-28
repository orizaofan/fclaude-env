// Runs only on the user's Mac. Data is limited to a session label and a known event.
import AppKit
import CoreServices
import UserNotifications

let labels = ["done": "回复已完成", "error": "翻译失败", "approval": "等待授权", "test": "测试通知已送达"]
let lines = String(data: FileHandle.standardInput.readDataToEndOfFile(), encoding: .utf8)?.components(separatedBy: "\n") ?? []
guard lines.count == 2, let label = labels[lines[1]], lines[0].count <= 24,
      lines[0].range(of: #"^[\p{L}\p{N}_ -]+$"#, options: .regularExpression) != nil else { exit(2) }
_ = NSApplication.shared
LSRegisterURL(Bundle.main.bundleURL as CFURL, true)
let center = UNUserNotificationCenter.current()
func send() {
    let content = UNMutableNotificationContent()
    content.title = "Prism 棱镜"
    content.body = lines[0] + " · " + label
    let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
    center.add(request) { error in
        if error != nil { exit(4) }
        center.getDeliveredNotifications { notes in
            exit(notes.contains { $0.request.identifier == request.identifier } ? 0 : 5)
        }
    }
}
center.getNotificationSettings { settings in
    switch settings.authorizationStatus {
    case .authorized, .provisional:
        send()
    case .notDetermined:
        center.requestAuthorization(options: [.alert]) { allowed, error in
            if let problem = error { fputs(problem.localizedDescription, stderr); exit(4) }
            if allowed { send() } else { exit(3) }
        }
    default:
        exit(3)
    }
}
dispatchMain()
