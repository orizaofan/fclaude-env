import AppKit
import Foundation

let app = NSApplication.shared
let web = Bundle.main.bundleIdentifier == "local.prism.launch.console"
let local = Bundle.main.bundleIdentifier == "local.prism.launch.mac"
let label = local ? "棱镜本机" : (web ? "棱镜控制台" : "棱镜终端")
let root = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Projects/fclaude", isDirectory: true)
let manage = NSEvent.modifierFlags.contains(.shift) || CommandLine.arguments.contains("--servers")
let script = root.appendingPathComponent(manage && !web ? "scripts/PrismServers.command" : label + ".command")
func fail(_ detail: String) -> Never {
    app.setActivationPolicy(.accessory)
    app.activate(ignoringOtherApps: true)
    let alert = NSAlert()
    alert.messageText = label + "未能打开"
    alert.informativeText = detail
    alert.addButton(withTitle: "好")
    alert.runModal()
    exit(1)
}
guard FileManager.default.isExecutableFile(atPath: script.path) else {
    fail("请确认“\(label).command”仍在“~/Projects/fclaude”目录中，并有执行权限。")
}
let task = Process()
task.currentDirectoryURL = root
task.standardInput = FileHandle.nullDevice
task.standardOutput = FileHandle.nullDevice
task.standardError = FileHandle.nullDevice
if web {
    task.executableURL = URL(fileURLWithPath: "/bin/sh")
    task.arguments = [script.path] + (manage ? ["--servers"] : [])
} else {
    task.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    task.arguments = ["-b", "com.apple.Terminal", script.path]
}
do {
    try task.run()
    task.waitUntilExit()
    if task.terminationStatus != 0 {
        fail(web ? "无法打开已授权页面，请检查网络、SSH 和控制台服务后重试。" : "请检查系统终端能否打开棱镜启动脚本。")
    }
} catch { fail("请确认原启动脚本和系统终端可用。") }
