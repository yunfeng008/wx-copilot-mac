import AppKit
import ApplicationServices
import Foundation

// MARK: - WxBot 原生 macOS 顶部菜单栏常驻应用

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private var statusLineItem: NSMenuItem!
    private var healthLineItem: NSMenuItem!
    private var authLineItem: NSMenuItem!
    private var togglePauseItem: NSMenuItem!
    private var launchAtLoginItem: NSMenuItem!

    private var botProcess: Process?
    private var logHandle: FileHandle?
    private var pollTimer: Timer?
    private var healthTimer: Timer?
    private var chiefAlive = false
    private var shengwenAlive = false
    private var localApiAlive = false
    private var intentionalStop = false
    private var consecutiveCrashCount = 0

    // 项目根目录（从 Info.plist 的 WxBotProjectRoot 读取，便于把 App 移到 /Applications 后依然找到项目）
    private lazy var projectRoot: URL = {
        if let raw = Bundle.main.object(forInfoDictionaryKey: "WxBotProjectRoot") as? String,
           !raw.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return URL(fileURLWithPath: raw, isDirectory: true)
        }
        // 兜底：假设位于 <projectRoot>/dist/WxBot.app
        return Bundle.main.bundleURL
            .deletingLastPathComponent()
            .deletingLastPathComponent()
    }()

    private var configURL: URL { projectRoot.appendingPathComponent("config.toml") }
    private var exampleConfigURL: URL { projectRoot.appendingPathComponent("config.example.toml") }
    private var dataDirURL: URL { projectRoot.appendingPathComponent("data", isDirectory: true) }
    private var stateFileURL: URL { dataDirURL.appendingPathComponent("state.json") }
    private var logFileURL: URL { dataDirURL.appendingPathComponent("wxbot.log") }
    private var launchAgentURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/com.wxbot.menubar.plist")
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        ensureDataDirAndConfig()
        setupStatusBarMenu()
        startBotEngine()

        // 每 2 秒刷新一次状态栏显示（同步微信 /pause 或 CLI 控制的状态变化）
        pollTimer = Timer.scheduledTimer(withTimeInterval: 2.0, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.refreshUI()
            }
        }
        // 每 10 秒后台轻量探测一次关联服务端口（8096 / 控制塔默认 8099 / 8765）
        healthTimer = Timer.scheduledTimer(withTimeInterval: 10.0, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.refreshServiceHealth()
            }
        }
        refreshServiceHealth()
        refreshUI()
    }

    func applicationWillTerminate(_ notification: Notification) {
        pollTimer?.invalidate()
        healthTimer?.invalidate()
        stopBotEngine()
    }

    // MARK: - 菜单栏构建

    private func setupStatusBarMenu() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        updateStatusButton(running: false, paused: false, trusted: AXIsProcessTrusted())

        let menu = NSMenu()

        statusLineItem = NSMenuItem(title: "状态：初始化中…", action: nil, keyEquivalent: "")
        statusLineItem.isEnabled = false
        menu.addItem(statusLineItem)

        healthLineItem = NSMenuItem(title: "健康：探测中…", action: nil, keyEquivalent: "")
        healthLineItem.isEnabled = false
        menu.addItem(healthLineItem)

        authLineItem = NSMenuItem(title: "辅助功能权限：检测中…", action: #selector(openAccessibilitySettings), keyEquivalent: "")
        authLineItem.target = self
        menu.addItem(authLineItem)

        menu.addItem(.separator())

        let emergencyStopItem = NSMenuItem(title: "🛑 一键急停（清队列+停重试）", action: #selector(emergencyStop), keyEquivalent: "e")
        emergencyStopItem.target = self
        menu.addItem(emergencyStopItem)

        togglePauseItem = NSMenuItem(title: "⏸ 暂停机器人（由我接管）", action: #selector(togglePause), keyEquivalent: "p")
        togglePauseItem.target = self
        menu.addItem(togglePauseItem)

        let restartItem = NSMenuItem(title: "重启引擎（重新加载配置）", action: #selector(restartEngine), keyEquivalent: "r")
        restartItem.target = self
        menu.addItem(restartItem)

        menu.addItem(.separator())

        let doctorItem = NSMenuItem(title: "🩺 一键健康体检（含 LLM 探测）", action: #selector(runDoctorDialog), keyEquivalent: "d")
        doctorItem.target = self
        menu.addItem(doctorItem)

        let replayItem = NSMenuItem(title: "📊 查看最近发送耗时（replay）", action: #selector(runReplayDialog), keyEquivalent: "t")
        replayItem.target = self
        menu.addItem(replayItem)

        menu.addItem(.separator())

        let openWebUIItem = NSMenuItem(title: "打开配置网页（可视化管理）", action: #selector(openWebUI), keyEquivalent: ",")
        openWebUIItem.target = self
        menu.addItem(openWebUIItem)

        let openConfigItem = NSMenuItem(title: "打开原始配置文件 (config.toml)", action: #selector(openConfig), keyEquivalent: "")
        openConfigItem.target = self
        menu.addItem(openConfigItem)

        let openLogItem = NSMenuItem(title: "查看实时日志 (wxbot.log)", action: #selector(openLog), keyEquivalent: "l")
        openLogItem.target = self
        menu.addItem(openLogItem)

        let openDirItem = NSMenuItem(title: "打开项目文件夹", action: #selector(openProjectFolder), keyEquivalent: "")
        openDirItem.target = self
        menu.addItem(openDirItem)

        let openAuthItem = NSMenuItem(title: "打开系统辅助功能设置…", action: #selector(openAccessibilitySettings), keyEquivalent: "")
        openAuthItem.target = self
        menu.addItem(openAuthItem)

        menu.addItem(.separator())

        launchAtLoginItem = NSMenuItem(title: "开机自动启动", action: #selector(toggleLaunchAtLogin), keyEquivalent: "")
        launchAtLoginItem.target = self
        menu.addItem(launchAtLoginItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "退出 WxBot", action: #selector(quitApp), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        statusItem.menu = menu
    }

    private func updateStatusButton(running: Bool, paused: Bool, trusted: Bool) {
        guard let button = statusItem.button else { return }
        if !trusted {
            button.title = "WX!"
            button.toolTip = "WxBot：尚未授予辅助功能权限（点击打开系统设置）"
        } else if paused {
            button.title = "WX⏸"
            button.toolTip = "WxBot：已暂停（当前由你完全接管）"
        } else if running {
            button.title = "WX●"
            button.toolTip = "WxBot：后台运行中（空闲自动让路）"
        } else {
            button.title = "WX○"
            button.toolTip = "WxBot：引擎未运行"
        }
    }

    private func refreshUI() {
        let trusted = AXIsProcessTrusted()
        let running = botProcess?.isRunning ?? false
        let state = readStateJSON()
        let paused = (state["paused"] as? Bool) ?? false
        let takeovers = (state["human_takeover_until"] as? [String: Any])?.count ?? 0
        let todayCount = readTodaySendCount(from: state)
        let isDryRun = detectDryRunFromConfig()

        updateStatusButton(running: running, paused: paused, trusted: trusted)

        let modeText = isDryRun ? "演练模式" : "真实模式"
        if !running {
            statusLineItem.title = "状态：引擎已停止（\(modeText)）"
        } else if paused {
            statusLineItem.title = "状态：已暂停·人工接管（\(modeText)）"
        } else if takeovers > 0 {
            statusLineItem.title = "状态：运行中·\(takeovers)个群接管静默（\(modeText)）"
        } else {
            statusLineItem.title = "状态：运行中（\(modeText)）"
        }

        let apiDot = localApiAlive ? "🟢" : "🔴"
        let chiefDot = chiefAlive ? "🟢" : "🔴"
        let voiceDot = shengwenAlive ? "🟢" : "🔴"
        healthLineItem.title = "健康：今日已发 \(todayCount) 条 · 控制\(apiDot) 控制塔\(chiefDot) 声文\(voiceDot)"

        if trusted {
            authLineItem.title = "辅助功能权限：✅ 已授权"
            authLineItem.isEnabled = false
        } else {
            authLineItem.title = "辅助功能权限：⚠️ 未授权（点此去勾选 WxBot）"
            authLineItem.isEnabled = true
        }

        togglePauseItem.title = paused ? "▶ 恢复机器人运行" : "⏸ 暂停机器人（由我接管）"
        launchAtLoginItem.state = FileManager.default.fileExists(atPath: launchAgentURL.path) ? .on : .off
    }

    // MARK: - 托管 Python wx_bot 子进程

    private func ensureDataDirAndConfig() {
        try? FileManager.default.createDirectory(at: dataDirURL, withIntermediateDirectories: true)
        if !FileManager.default.fileExists(atPath: configURL.path),
           FileManager.default.fileExists(atPath: exampleConfigURL.path) {
            try? FileManager.default.copyItem(at: exampleConfigURL, to: configURL)
        }
    }

    private func resolvePythonPath() -> String {
        let candidates = [
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ]
        for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
            return path
        }
        return "/usr/bin/python3"
    }

    private func prepareLogHandle() -> FileHandle? {
        try? FileManager.default.createDirectory(at: dataDirURL, withIntermediateDirectories: true)
        let fm = FileManager.default
        if let attrs = try? fm.attributesOfItem(atPath: logFileURL.path),
           let size = attrs[.size] as? NSNumber,
           size.intValue > 5 * 1024 * 1024 {
            // 超过 5MB 时自动备份旧日志并新开文件，避免长期挂机占满硬盘
            let backup = dataDirURL.appendingPathComponent("wxbot.log.old")
            try? fm.removeItem(at: backup)
            try? fm.moveItem(at: logFileURL, to: backup)
        }
        if !fm.fileExists(atPath: logFileURL.path) {
            fm.createFile(atPath: logFileURL.path, contents: nil)
        }
        guard let fh = try? FileHandle(forWritingTo: logFileURL) else { return nil }
        _ = try? fh.seekToEnd()
        return fh
    }

    private func appendMenuLog(_ line: String) {
        guard let fh = prepareLogHandle() else { return }
        let df = DateFormatter()
        df.dateFormat = "HH:mm:ss"
        let msg = "\(df.string(from: Date())) [MENUBAR] \(line)\n"
        if let data = msg.data(using: .utf8) {
            try? fh.write(contentsOf: data)
        }
        try? fh.close()
    }

    private func startBotEngine() {
        if botProcess?.isRunning == true {
            return
        }
        intentionalStop = false
        ensureDataDirAndConfig()

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: resolvePythonPath())
        proc.arguments = ["-u", "-m", "wx_bot", "-c", configURL.path, "run"]
        proc.currentDirectoryURL = projectRoot

        var env = ProcessInfo.processInfo.environment
        let srcPath = projectRoot.appendingPathComponent("src").path
        let prevPyPath = env["PYTHONPATH"] ?? ""
        env["PYTHONPATH"] = prevPyPath.isEmpty ? srcPath : "\(srcPath):\(prevPyPath)"
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env

        let fh = prepareLogHandle()
        self.logHandle = fh
        if let fh {
            proc.standardOutput = fh
            proc.standardError = fh
        }

        proc.terminationHandler = { [weak self] finished in
            Task { @MainActor in
                guard let self else { return }
                // 仅处理当前活跃进程的退出事件，避免手动重启时旧进程回调引发重复拉起
                guard self.botProcess === finished else { return }

                try? self.logHandle?.close()
                self.logHandle = nil
                self.botProcess = nil

                if self.intentionalStop {
                    self.refreshUI()
                    return
                }

                self.consecutiveCrashCount += 1
                self.appendMenuLog("wx_bot 引擎意外退出（exit=\(finished.terminationStatus)，连续次数=\(self.consecutiveCrashCount)）")
                self.refreshUI()

                // 最多连续自动重启 5 次，避免配置错误时死循环狂拉
                if self.consecutiveCrashCount <= 5 {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 3.0) { [weak self] in
                        Task { @MainActor in
                            guard let self, !self.intentionalStop, self.botProcess == nil else { return }
                            self.appendMenuLog("正在自动重启 wx_bot 引擎…")
                            self.startBotEngine()
                        }
                    }
                }
            }
        }

        do {
            try proc.run()
            self.botProcess = proc
            // 稳定运行 15 秒后清零连续崩溃计数
            let startedPid = proc.processIdentifier
            DispatchQueue.main.asyncAfter(deadline: .now() + 15.0) { [weak self] in
                Task { @MainActor in
                    if self?.botProcess?.processIdentifier == startedPid, self?.botProcess?.isRunning == true {
                        self?.consecutiveCrashCount = 0
                    }
                }
            }
            appendMenuLog("已启动 wx_bot 引擎 (pid=\(proc.processIdentifier))")
        } catch {
            appendMenuLog("启动 wx_bot 引擎失败：\(error.localizedDescription)")
        }
        refreshUI()
    }

    private func stopBotEngine() {
        intentionalStop = true
        if let proc = botProcess, proc.isRunning {
            proc.terminate()
            let deadline = Date().addingTimeInterval(2.5)
            while proc.isRunning && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.05)
            }
            if proc.isRunning {
                kill(proc.processIdentifier, SIGKILL)
            }
        }
        botProcess = nil
        try? logHandle?.close()
        logHandle = nil
    }

    // MARK: - 状态文件读写（与 Python SafetyGuard 共享 data/state.json）

    private func readStateJSON() -> [String: Any] {
        guard let data = try? Data(contentsOf: stateFileURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return [:]
        }
        return obj
    }

    private func writePausedState(_ paused: Bool) {
        var state = readStateJSON()
        state["paused"] = paused
        if !paused {
            // 恢复运行时一并清空人工接管静默
            state["human_takeover_until"] = [String: Any]()
        }
        let df = DateFormatter()
        df.dateFormat = "yyyy-MM-dd HH:mm:ss"
        state["updated_at"] = df.string(from: Date())

        if let data = try? JSONSerialization.data(withJSONObject: state, options: [.prettyPrinted]) {
            let tmp = stateFileURL.appendingPathExtension("tmp")
            try? data.write(to: tmp, options: .atomic)
            try? FileManager.default.removeItem(at: stateFileURL)
            try? FileManager.default.moveItem(at: tmp, to: stateFileURL)
        }
    }

    private func detectDryRunFromConfig() -> Bool {
        guard let content = try? String(contentsOf: configURL, encoding: .utf8) else {
            return true
        }
        for line in content.split(separator: "\n") {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.hasPrefix("dry_run") {
                return trimmed.contains("true")
            }
        }
        return true
    }

    private func readTodaySendCount(from state: [String: Any]) -> Int {
        let df = DateFormatter()
        df.dateFormat = "yyyy-MM-dd"
        let today = df.string(from: Date())
        guard let dayKey = state["day_key"] as? String, dayKey == today else {
            return 0
        }
        return (state["day_count"] as? Int) ?? 0
    }

    nonisolated private static func isLocalPortOpen(_ port: UInt16, timeoutMs: Int32 = 350) -> Bool {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }

        let flags = fcntl(fd, F_GETFL, 0)
        _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK)

        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = port.bigEndian
        addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))

        let res = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                connect(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        if res == 0 { return true }
        if errno != EINPROGRESS { return false }

        var pfd = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
        guard poll(&pfd, 1, timeoutMs) > 0 else { return false }

        var soErr: Int32 = 0
        var soLen = socklen_t(MemoryLayout<Int32>.size)
        guard getsockopt(fd, SOL_SOCKET, SO_ERROR, &soErr, &soLen) == 0 else { return false }
        return soErr == 0
    }

    private func detectChiefPortFromConfig() -> UInt16 {
        guard let content = try? String(contentsOf: configURL, encoding: .utf8) else {
            return 8099
        }
        var inChief = false
        for line in content.split(separator: "\n") {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.hasPrefix("[") && trimmed.hasSuffix("]") {
                inChief = (trimmed == "[chief]")
                continue
            }
            if inChief && trimmed.hasPrefix("api_url") {
                if let range = trimmed.range(of: "\"") {
                    let rest = trimmed[range.upperBound...]
                    if let endRange = rest.range(of: "\"") {
                        let rawURL = String(rest[..<endRange.lowerBound])
                        if let parsed = URL(string: rawURL), let port = parsed.port, port > 0 && port < 65536 {
                            return UInt16(port)
                        }
                    }
                }
            }
        }
        return 8099
    }

    private func refreshServiceHealth() {
        let chiefPort = detectChiefPortFromConfig()
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let apiOk = AppDelegate.isLocalPortOpen(8096)
            let chiefOk = AppDelegate.isLocalPortOpen(chiefPort)
            let voiceOk = AppDelegate.isLocalPortOpen(8765)
            Task { @MainActor in
                guard let self else { return }
                self.localApiAlive = apiOk
                self.chiefAlive = chiefOk
                self.shengwenAlive = voiceOk
                self.refreshUI()
            }
        }
    }

    private func runCLIAndShowDialog(title: String, args: [String], width: CGFloat = 680, height: CGFloat = 300) {
        let python = resolvePythonPath()
        let root = projectRoot
        let cfgPath = configURL.path

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: python)
            proc.arguments = ["-m", "wx_bot", "-c", cfgPath] + args
            proc.currentDirectoryURL = root

            var env = ProcessInfo.processInfo.environment
            let srcPath = root.appendingPathComponent("src").path
            let prevPyPath = env["PYTHONPATH"] ?? ""
            env["PYTHONPATH"] = prevPyPath.isEmpty ? srcPath : "\(srcPath):\(prevPyPath)"
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            env["PYTHONUNBUFFERED"] = "1"
            proc.environment = env

            let outPipe = Pipe()
            let errPipe = Pipe()
            proc.standardOutput = outPipe
            proc.standardError = errPipe

            var outputText = ""
            do {
                try proc.run()
                proc.waitUntilExit()
                let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
                let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                let stdoutStr = String(data: outData, encoding: .utf8) ?? ""
                let stderrStr = String(data: errData, encoding: .utf8) ?? ""
                outputText = stdoutStr.trimmingCharacters(in: .whitespacesAndNewlines)
                if outputText.isEmpty {
                    outputText = stderrStr.trimmingCharacters(in: .whitespacesAndNewlines)
                }
                if outputText.isEmpty {
                    outputText = "执行完成（无输出，exit=\(proc.terminationStatus)）"
                }
            } catch {
                outputText = "执行失败：\(error.localizedDescription)"
            }

            Task { @MainActor in
                self?.showMonospaceAlert(title: title, content: outputText, width: width, height: height)
            }
        }
    }

    private func showMonospaceAlert(title: String, content: String, width: CGFloat = 680, height: CGFloat = 300) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = title
        alert.alertStyle = .informational
        alert.addButton(withTitle: "关闭")

        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        scroll.hasVerticalScroller = true
        scroll.hasHorizontalScroller = true
        scroll.borderType = .bezelBorder

        let textView = NSTextView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        textView.isEditable = false
        textView.isSelectable = true
        textView.font = NSFont.monospacedSystemFont(ofSize: 11.5, weight: .regular)
        textView.string = content
        textView.isHorizontallyResizable = true
        textView.textContainer?.widthTracksTextView = false
        textView.textContainer?.containerSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        scroll.documentView = textView

        alert.accessoryView = scroll
        alert.runModal()
    }

    // MARK: - 菜单栏点击事件

    @objc private func emergencyStop() {
        // 先落盘暂停再向托管子进程发 SIGUSR1，双保险立刻清队列、停重试定时器
        writePausedState(true)
        var via = "state.json"
        if let proc = botProcess, proc.isRunning {
            kill(proc.processIdentifier, SIGUSR1)
            via = "SIGUSR1(pid=\(proc.processIdentifier))"
        }
        appendMenuLog("用户在菜单栏点击：一键硬急停 [\(via)]")
        refreshUI()
        showMonospaceAlert(
            title: "🛑 已触发全局硬急停",
            content: "已立即执行：\n1. 全局暂停机器人（状态栏已切为 WX⏸）\n2. 通过 \(via) 清空排队发送并取消全部 6s 重试定时器\n\n确认安全后，再点菜单里的「▶ 恢复机器人运行」即可恢复。",
            width: 460,
            height: 120
        )
    }

    @objc private func runDoctorDialog() {
        appendMenuLog("用户在菜单栏点击：一键健康体检")
        runCLIAndShowDialog(title: "🩺 WxBot / 贾维斯健康体检", args: ["doctor", "--ping"], width: 660, height: 240)
    }

    @objc private func runReplayDialog() {
        appendMenuLog("用户在菜单栏点击：查看最近发送耗时")
        runCLIAndShowDialog(title: "📊 最近 12 条事件与耗时回放", args: ["replay", "--limit", "12"], width: 760, height: 300)
    }

    @objc private func togglePause() {
        let currentPaused = (readStateJSON()["paused"] as? Bool) ?? false
        let nextPaused = !currentPaused
        writePausedState(nextPaused)
        appendMenuLog(nextPaused ? "用户在菜单栏点击：全局暂停" : "用户在菜单栏点击：恢复运行")
        refreshUI()
    }

    @objc private func restartEngine() {
        appendMenuLog("用户在菜单栏点击：重启引擎")
        stopBotEngine()
        consecutiveCrashCount = 0
        startBotEngine()
    }

    @objc private func openWebUI() {
        ensureDataDirAndConfig()
        if let url = URL(string: "http://127.0.0.1:8096/") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openConfig() {
        ensureDataDirAndConfig()
        NSWorkspace.shared.open(configURL)
    }

    @objc private func openLog() {
        _ = prepareLogHandle()
        NSWorkspace.shared.open(logFileURL)
    }

    @objc private func openProjectFolder() {
        NSWorkspace.shared.open(projectRoot)
    }

    @objc private func openAccessibilitySettings() {
        // 主动向系统发起一次权限提示（若尚未列入清单）并跳转辅助功能面板
        let promptKey = "AXTrustedCheckOptionPrompt" as CFString
        let opts = [promptKey: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func toggleLaunchAtLogin() {
        let fm = FileManager.default
        if fm.fileExists(atPath: launchAgentURL.path) {
            try? fm.removeItem(at: launchAgentURL)
            appendMenuLog("已关闭开机自动启动")
        } else {
            let agentsDir = launchAgentURL.deletingLastPathComponent()
            try? fm.createDirectory(at: agentsDir, withIntermediateDirectories: true)
            let appPath = Bundle.main.bundleURL.path
            let plist: [String: Any] = [
                "Label": "com.wxbot.menubar",
                "ProgramArguments": ["/usr/bin/open", "-a", appPath],
                "RunAtLoad": true,
                "KeepAlive": false,
            ]
            if let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0) {
                try? data.write(to: launchAgentURL, options: .atomic)
                appendMenuLog("已开启开机自动启动 (\(appPath))")
            }
        }
        refreshUI()
    }

    @objc private func quitApp() {
        appendMenuLog("退出 WxBot 菜单栏应用")
        stopBotEngine()
        NSApplication.shared.terminate(nil)
    }
}

// MARK: - 启动入口

MainActor.assumeIsolated {
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let delegate = AppDelegate()
    app.delegate = delegate
    app.run()
}
