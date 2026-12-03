// dream-panel — agent-dream 状态面板的原生 macOS 壳。
// 启动时拉起 tools/dream_dashboard.py --serve（随机空闲端口），WKWebView 加载，
// 窗口关闭时杀掉子进程。零第三方依赖，只用 Cocoa + WebKit。
//
// 构建：tools/dream-panel/build.sh
import Cocoa
import WebKit

// repo 路径解析顺序：命令行参数 > $DREAM_REPO > ~/Projects/agent-dream > 当前目录
func findRepo() -> URL {
    if CommandLine.arguments.count > 1 { return URL(fileURLWithPath: CommandLine.arguments[1]) }
    if let e = ProcessInfo.processInfo.environment["DREAM_REPO"] { return URL(fileURLWithPath: e) }
    let home = FileManager.default.homeDirectoryForCurrentUser
    let cand = home.appendingPathComponent("Projects/agent-dream")
    if FileManager.default.fileExists(atPath: cand.appendingPathComponent("tools/dream_dashboard.py").path) { return cand }
    return URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
}
let repoDir = findRepo()
let script = repoDir.appendingPathComponent("tools/dream_dashboard.py")

// 找一个空闲端口
func freePort() -> UInt16 {
    for _ in 0..<50 {
        let p = UInt16.random(in: 8800...9800)
        let s = socket(AF_INET, SOCK_STREAM, 0)
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = p.bigEndian
        addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
        let ok = withUnsafePointer(to: &addr) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(s, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) == 0 } }
        close(s)
        if ok { return p }
    }
    return 8765
}

let port = freePort()
let proc = Process()
proc.executableURL = URL(fileURLWithPath: "/usr/bin/env")
proc.arguments = ["python3", script.path, "--serve", String(port), "--no-browser"]
var env = ProcessInfo.processInfo.environment
let preferredPath = "/opt/homebrew/bin:/usr/local/bin"
let fallbackPath = "/usr/bin:/bin"
env["PATH"] = env["PATH"].map { "\(preferredPath):\($0):\(fallbackPath)" } ?? "\(preferredPath):\(fallbackPath)"
proc.environment = env
proc.standardOutput = FileHandle.nullDevice
proc.standardError = FileHandle.nullDevice
try? proc.run()

// 等服务起来
var up = false
for _ in 0..<40 {
    usleep(150_000)
    let s = socket(AF_INET, SOCK_STREAM, 0)
    var addr = sockaddr_in()
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = port.bigEndian
    addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
    let r = withUnsafePointer(to: &addr) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(s, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) } }
    close(s)
    if r == 0 { up = true; break }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)

// Dock 图标：画一个圆点
let icon = NSImage(size: NSSize(width: 256, height: 256))
icon.lockFocus()
NSColor.windowBackgroundColor.setFill()
NSBezierPath(roundedRect: NSRect(x: 24, y: 24, width: 208, height: 208), xRadius: 48, yRadius: 48).fill()
NSColor(calibratedRed: 0.18, green: 0.62, blue: 0.48, alpha: 1).setFill()
NSBezierPath(ovalIn: NSRect(x: 68, y: 68, width: 120, height: 120)).fill()
icon.unlockFocus()
app.applicationIconImage = icon

let menu = NSMenu()
let appItem = NSMenuItem()
let appMenu = NSMenu()
appMenu.addItem(withTitle: "关于 dream", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
appMenu.addItem(.separator())
appMenu.addItem(withTitle: "退出 dream", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
appItem.submenu = appMenu
menu.addItem(appItem)
let winItem = NSMenuItem()
let winMenu = NSMenu(title: "窗口")
winMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.miniaturize(_:)), keyEquivalent: "m")
winMenu.addItem(withTitle: "刷新", action: #selector(WebWindow.reload(_:)), keyEquivalent: "r")
winItem.submenu = winMenu
menu.addItem(winItem)
app.mainMenu = menu

class WebWindow: NSWindow {
    var web: WKWebView!
    @objc func reload(_ s: Any?) { web.reloadFromOrigin() }
    override func performClose(_ sender: Any?) {
        super.performClose(sender)
        NSApplication.shared.terminate(nil)
    }
}

let w = WebWindow(contentRect: NSRect(x: 160, y: 160, width: 1080, height: 700),
                  styleMask: [.titled, .closable, .miniaturizable, .resizable],
                  backing: .buffered, defer: false)
w.title = "dream"
w.minSize = NSSize(width: 760, height: 480)
let cfg = WKWebViewConfiguration()
let web = WKWebView(frame: w.contentView!.bounds, configuration: cfg)
web.autoresizingMask = [.width, .height]
w.contentView!.addSubview(web)
w.web = web

if up {
    web.load(URLRequest(url: URL(string: "http://127.0.0.1:\(port)/")!))
} else {
    web.loadHTMLString("<body style='font:14px -apple-system;padding:40px;color:#c8433a'>dashboard 服务未启动<br><code>\(script.path)</code></body>", baseURL: nil)
}
w.makeKeyAndOrderFront(nil)
app.activate(ignoringOtherApps: true)

signal(SIGTERM) { _ in exit(0) }
signal(SIGINT) { _ in exit(0) }
atexit { if proc.isRunning { proc.terminate() } }
app.run()
