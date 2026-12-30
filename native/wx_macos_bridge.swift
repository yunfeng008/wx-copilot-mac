import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import IOKit.pwr_mgt
import ScreenCaptureKit
import Vision

// MARK: - 通用 JSON 输出工具

func emitJSON(_ object: Any) {
    if let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]),
       let str = String(data: data, encoding: .utf8) {
        print(str)
    } else {
        print("{\"ok\":false,\"status\":\"error\",\"detail\":\"JSON 序列化失败\"}")
    }
}

func randomSleepMs(_ minMs: Int, _ maxMs: Int) {
    let ms = Int.random(in: minMs...max(minMs, maxMs))
    Thread.sleep(forTimeInterval: Double(ms) / 1000.0)
}

// MARK: - 系统状态、锁屏/息屏检测、空闲检测与微信进程查找

let wechatBundleID = "com.tencent.xinWeChat"
let notificationCenterBundleID = "com.apple.notificationcenterui"

struct SystemDisplayState {
    let screenLocked: Bool
    let displayAsleep: Bool
    let screenSaverActive: Bool
    let onConsole: Bool

    /// 返回阻碍 GUI 发送的原因；返回 nil 表示屏幕亮起且已解锁，可正常操作。
    func blockReason() -> String? {
        if screenLocked {
            return "Mac 处于锁屏状态，微信客户端可能被挂起，请亮屏解锁后重试"
        }
        if displayAsleep {
            return "Mac 屏幕处于息屏/黑屏状态，微信客户端可能被挂起，请亮屏解锁后重试"
        }
        if screenSaverActive {
            return "Mac 处于屏幕保护状态，微信客户端可能被遮挡或挂起，请亮屏解锁后重试"
        }
        if !onConsole {
            return "当前会话不在前台桌面，微信客户端可能被挂起，请亮屏解锁后重试"
        }
        return nil
    }
}

func isScreenSaverOrLoginWindowActive() -> Bool {
    if let frontBundle = NSWorkspace.shared.frontmostApplication?.bundleIdentifier {
        if frontBundle == "com.apple.loginwindow" || frontBundle == "com.apple.ScreenSaver.Engine" {
            return true
        }
    }
    guard let infoList = CGWindowListCopyWindowInfo(
        [.optionOnScreenOnly, .excludeDesktopElements],
        kCGNullWindowID
    ) as? [[String: Any]] else {
        return false
    }
    for info in infoList {
        let owner = (info[kCGWindowOwnerName as String] as? String) ?? ""
        let layer = (info[kCGWindowLayer as String] as? Int) ?? 0
        if owner == "ScreenSaverEngine" && layer >= 1000 {
            return true
        }
    }
    return false
}

/// 仅当屏幕处于单纯息屏/屏保（未锁屏）时，尝试通过 IOKit 声明用户活动唤醒屏幕。
/// 若已锁屏则绝不盲目等待，直接返回锁屏拦截原因。
func ensureDisplayAwakeAndUnlocked(timeoutSec: Double = 0.85) -> String? {
    let initial = currentDisplayState()
    if initial.screenLocked || !initial.onConsole {
        return initial.blockReason()
    }
    if !initial.displayAsleep && !initial.screenSaverActive {
        return nil
    }

    var assertionID: IOPMAssertionID = 0
    let wakeErr = IOPMAssertionDeclareUserActivity(
        "wx_bot wake display for send" as CFString,
        kIOPMUserActiveLocal,
        &assertionID
    )
    if wakeErr == kIOReturnSuccess {
        IOPMAssertionRelease(assertionID)
    }

    let deadline = Date().addingTimeInterval(timeoutSec)
    while Date() < deadline {
        Thread.sleep(forTimeInterval: 0.1)
        let st = currentDisplayState()
        if st.screenLocked || !st.onConsole {
            return st.blockReason()
        }
        if !st.displayAsleep && !st.screenSaverActive {
            return nil
        }
    }
    return currentDisplayState().blockReason()
}

func currentDisplayState() -> SystemDisplayState {
    var locked = false
    var onConsole = false
    if let dict = CGSessionCopyCurrentDictionary() as? [String: Any] {
        if let v = dict["CGSSessionScreenIsLocked"] as? Bool {
            locked = v
        } else if let n = dict["CGSSessionScreenIsLocked"] as? NSNumber {
            locked = n.boolValue
        }
        if let v = dict["kCGSSessionOnConsoleKey"] as? Bool {
            onConsole = v
        } else if let n = dict["kCGSSessionOnConsoleKey"] as? NSNumber {
            onConsole = n.boolValue
        } else {
            onConsole = true
        }
    }

    // 检查所有在线显示器：仅当无可用显示器或全部在线显示器均处于休眠时判为息屏
    var displayAsleep = false
    var onlineCount: UInt32 = 0
    let countErr = CGGetOnlineDisplayList(0, nil, &onlineCount)
    if countErr != .success || onlineCount == 0 {
        let mainId = CGMainDisplayID()
        displayAsleep = (mainId == kCGNullDirectDisplay) || (CGDisplayIsAsleep(mainId) != 0)
    } else {
        var displays = Array(repeating: CGDirectDisplayID(0), count: Int(onlineCount))
        var actualCount: UInt32 = 0
        if CGGetOnlineDisplayList(onlineCount, &displays, &actualCount) == .success && actualCount > 0 {
            let activeSlice = displays.prefix(Int(actualCount))
            displayAsleep = activeSlice.allSatisfy { CGDisplayIsAsleep($0) != 0 }
        } else {
            let mainId = CGMainDisplayID()
            displayAsleep = (mainId == kCGNullDirectDisplay) || (CGDisplayIsAsleep(mainId) != 0)
        }
    }

    let screenSaverActive = isScreenSaverOrLoginWindowActive()
    return SystemDisplayState(
        screenLocked: locked,
        displayAsleep: displayAsleep,
        screenSaverActive: screenSaverActive,
        onConsole: onConsole
    )
}

func findRunningApp(bundleID: String) -> NSRunningApplication? {
    return NSWorkspace.shared.runningApplications.first { $0.bundleIdentifier == bundleID }
}

func hasVisibleMainWindow(pid: pid_t) -> Bool {
    guard let infoList = CGWindowListCopyWindowInfo(
        [.optionOnScreenOnly, .excludeDesktopElements],
        kCGNullWindowID
    ) as? [[String: Any]] else {
        return false
    }
    for info in infoList {
        guard let ownerPID = info[kCGWindowOwnerPID as String] as? pid_t,
              ownerPID == pid else {
            continue
        }
        let layer = (info[kCGWindowLayer as String] as? Int) ?? 0
        if layer != 0 {
            continue
        }
        let alpha = (info[kCGWindowAlpha as String] as? Double) ?? 1.0
        if alpha <= 0.01 {
            continue
        }
        if let bounds = info[kCGWindowBounds as String] as? [String: Any],
           let w = (bounds["Width"] as? NSNumber)?.doubleValue,
           let h = (bounds["Height"] as? NSNumber)?.doubleValue,
           w >= 300.0 && h >= 200.0 {
            return true
        }
    }
    return false
}

/// 读取最顶层可见主窗口所属 PID（绕过 CLI 无主事件循环时 NSWorkspace 缓存滞后的问题）。
func topmostNormalWindowPID() -> pid_t? {
    guard let infoList = CGWindowListCopyWindowInfo(
        [.optionOnScreenOnly, .excludeDesktopElements],
        kCGNullWindowID
    ) as? [[String: Any]] else {
        return nil
    }
    for info in infoList {
        let layer = (info[kCGWindowLayer as String] as? Int) ?? 0
        if layer != 0 {
            continue
        }
        let alpha = (info[kCGWindowAlpha as String] as? Double) ?? 1.0
        if alpha <= 0.01 {
            continue
        }
        if let bounds = info[kCGWindowBounds as String] as? [String: Any],
           let w = (bounds["Width"] as? NSNumber)?.doubleValue,
           let h = (bounds["Height"] as? NSNumber)?.doubleValue,
           w >= 300.0 && h >= 200.0,
           let ownerPID = info[kCGWindowOwnerPID as String] as? pid_t {
            return ownerPID
        }
    }
    return nil
}

/// 刷新当前线程 RunLoop 并判断微信是否真实处于前台（兼容无常驻事件循环的 CLI 进程）。
func isWeChatFrontmost(_ wechat: NSRunningApplication, pumpSec: Double = 0.02) -> Bool {
    if pumpSec > 0 {
        RunLoop.current.run(until: Date().addingTimeInterval(pumpSec))
    }
    let frontBundle = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
    if frontBundle == wechatBundleID || wechat.isActive {
        return true
    }
    // 兜底：NSWorkspace 仍滞后时，以 WindowServer 实时最顶层普通窗口 PID 为准
    return topmostNormalWindowPID() == wechat.processIdentifier
}

func ensureWeChatForegroundAndVisible(
    _ wechat: NSRunningApplication,
    timeoutSec: Double = 2.0
) -> (ok: Bool, status: String, detail: String) {
    if let reason = currentDisplayState().blockReason() {
        return (false, "screen_locked", reason)
    }
    if wechat.isTerminated {
        return (false, "wechat_inactive", "微信进程已退出，请重新打开并登录 Mac 微信")
    }
    if wechat.isHidden {
        wechat.unhide()
    }
    wechat.activate()

    let start = Date()
    let deadline = start.addingTimeInterval(timeoutSec)
    var retriedActivate = false
    while Date() < deadline {
        if let reason = currentDisplayState().blockReason() {
            return (false, "screen_locked", reason)
        }
        if wechat.isTerminated {
            return (false, "wechat_inactive", "微信进程已退出，请重新打开并登录 Mac 微信")
        }
        // 必须泵 RunLoop，否则 CLI 进程里 NSWorkspace.frontmostApplication/isActive 会永远停留在旧缓存
        let isFront = isWeChatFrontmost(wechat, pumpSec: 0.04)
        let hasWin = hasVisibleMainWindow(pid: wechat.processIdentifier)
        if isFront && hasWin {
            return (true, "ok", "")
        }
        if !retriedActivate && Date().timeIntervalSince(start) > 0.5 {
            retriedActivate = true
            if wechat.isHidden {
                wechat.unhide()
            }
            wechat.activate()
        }
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
    }

    if let reason = currentDisplayState().blockReason() {
        return (false, "screen_locked", reason)
    }
    return (
        false,
        "wechat_inactive",
        "无法将微信激活到前台或未检测到可见聊天窗口（微信客户端可能被挂起、最小化或处于锁屏状态，请亮屏解锁并保持微信窗口可见）"
    )
}

func currentIdleSeconds() -> Double {
    let anyEvent = CGEventType(rawValue: ~0)!
    return CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: anyEvent)
}

func currentMouseLocation() -> CGPoint? {
    return CGEvent(source: nil)?.location
}

func distance(_ a: CGPoint, _ b: CGPoint) -> Double {
    let dx = Double(a.x - b.x)
    let dy = Double(a.y - b.y)
    return (dx * dx + dy * dy).squareRoot()
}

// MARK: - 剪贴板备份与安全还原

final class ClipboardGuard {
    private let pasteboard = NSPasteboard.general
    private let savedString: String?

    init() {
        self.savedString = pasteboard.string(forType: .string)
    }

    func setText(_ text: String) {
        pasteboard.clearContents()
        pasteboard.setString(text, forType: .string)
    }

    func restore() {
        pasteboard.clearContents()
        if let prev = savedString {
            pasteboard.setString(prev, forType: .string)
        }
    }
}

// MARK: - 硬件级键鼠拟人化事件（免疫中英文输入法干扰）

func postKey(keyCode: CGKeyCode, flags: CGEventFlags = []) {
    guard let src = CGEventSource(stateID: .hidSystemState),
          let keyDown = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true),
          let keyUp = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false) else {
        return
    }
    keyDown.flags = flags
    keyUp.flags = flags
    keyDown.post(tap: .cghidEventTap)
    randomSleepMs(18, 42)
    keyUp.post(tap: .cghidEventTap)
}

func typeUnicodeString(_ text: String) {
    guard let src = CGEventSource(stateID: .hidSystemState) else { return }
    let utf16 = Array(text.utf16)
    guard let keyDown = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true),
          let keyUp = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false) else {
        return
    }
    keyDown.keyboardSetUnicodeString(stringLength: utf16.count, unicodeString: utf16)
    keyUp.keyboardSetUnicodeString(stringLength: utf16.count, unicodeString: utf16)
    keyDown.post(tap: .cghidEventTap)
    randomSleepMs(20, 45)
    keyUp.post(tap: .cghidEventTap)
}

func pasteText(_ text: String, clipboard: ClipboardGuard) {
    clipboard.setText(text)
    randomSleepMs(45, 90)
    // Virtual key 9 = 'v'
    postKey(keyCode: 9, flags: .maskCommand)
}

// MARK: - AXUIElement 辅助功能树只读工具

func copyAXAttribute(_ element: AXUIElement, _ attr: String) -> AnyObject? {
    var value: AnyObject?
    let err = AXUIElementCopyAttributeValue(element, attr as CFString, &value)
    return err == .success ? value : nil
}

func stringAttr(_ element: AXUIElement, _ attr: String) -> String {
    guard let val = copyAXAttribute(element, attr) else { return "" }
    if let s = val as? String {
        return s
    }
    return ""
}

func frameAttr(_ element: AXUIElement) -> [String: Double]? {
    var posVal: AnyObject?
    var sizeVal: AnyObject?
    let e1 = AXUIElementCopyAttributeValue(element, kAXPositionAttribute as CFString, &posVal)
    let e2 = AXUIElementCopyAttributeValue(element, kAXSizeAttribute as CFString, &sizeVal)
    guard e1 == .success, e2 == .success,
          let pObj = posVal, let sObj = sizeVal,
          CFGetTypeID(pObj) == AXValueGetTypeID(),
          CFGetTypeID(sObj) == AXValueGetTypeID() else {
        return nil
    }
    var pt = CGPoint.zero
    var sz = CGSize.zero
    AXValueGetValue(pObj as! AXValue, .cgPoint, &pt)
    AXValueGetValue(sObj as! AXValue, .cgSize, &sz)
    return [
        "x": Double(pt.x),
        "y": Double(pt.y),
        "w": Double(sz.width),
        "h": Double(sz.height),
    ]
}

func truncateText(_ s: String, limit: Int) -> String {
    let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.count <= limit {
        return trimmed
    }
    let idx = trimmed.index(trimmed.startIndex, offsetBy: limit)
    return String(trimmed[..<idx]) + "…"
}

func collectAXNodes(
    from root: AXUIElement,
    maxDepth: Int,
    maxNodes: Int,
    onlyText: Bool,
    textLimit: Int
) -> [[String: Any]] {
    var results: [[String: Any]] = []

    func walk(_ elem: AXUIElement, depth: Int) {
        if depth > maxDepth || results.count >= maxNodes {
            return
        }
        let role = stringAttr(elem, kAXRoleAttribute as String)
        let subrole = stringAttr(elem, kAXSubroleAttribute as String)
        let title = stringAttr(elem, kAXTitleAttribute as String)
        let desc = stringAttr(elem, kAXDescriptionAttribute as String)
        let value = stringAttr(elem, kAXValueAttribute as String)

        let combined = [title, desc, value]
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }

        if !onlyText || !combined.isEmpty {
            var item: [String: Any] = [
                "depth": depth,
                "role": role,
            ]
            if !subrole.isEmpty { item["subrole"] = subrole }
            if !title.isEmpty { item["title"] = truncateText(title, limit: textLimit) }
            if !desc.isEmpty { item["description"] = truncateText(desc, limit: textLimit) }
            if !value.isEmpty { item["value"] = truncateText(value, limit: textLimit) }
            if let frame = frameAttr(elem) { item["frame"] = frame }
            results.append(item)
        }

        if let children = copyAXAttribute(elem, kAXChildrenAttribute as String) as? [AXUIElement] {
            for child in children {
                if results.count >= maxNodes {
                    break
                }
                walk(child, depth: depth + 1)
            }
        }
    }

    walk(root, depth: 0)
    return results
}

// MARK: - 真实聊天记录回查（AX 优先 + ScreenCaptureKit & Vision OCR 回退）

struct ChatSnapshot {
    let ok: Bool
    let status: String
    let detail: String
    let method: String
    let chatTitle: String
    let historyLines: [String]
    let inputLines: [String]
}

func stripZeroWidth(_ s: String) -> String {
    let scalars = s.unicodeScalars.filter { scalar in
        scalar != "\u{200B}" && scalar != "\u{200C}" && scalar != "\u{200D}" && scalar != "\u{FEFF}"
    }
    return String(String.UnicodeScalarView(scalars))
}

/// 标准化文本用于抗 OCR 抖动比对（去零宽字符、空白、标点，保留汉字/字母/数字并转小写）。
func normalizeForMatch(_ raw: String) -> String {
    let clean = stripZeroWidth(raw)
    let alnum = clean.unicodeScalars.filter {
        CharacterSet.letters.contains($0) || CharacterSet.decimalDigits.contains($0)
    }
    let normalized = String(String.UnicodeScalarView(alnum)).lowercased()
    if !normalized.isEmpty {
        return normalized
    }
    // 纯符号/表情兜底：仅去空白字符
    let nonWs = clean.unicodeScalars.filter { !CharacterSet.whitespacesAndNewlines.contains($0) }
    return String(String.UnicodeScalarView(nonWs)).lowercased()
}

func stripGroupMemberCount(_ title: String) -> String {
    let trimmed = title.trimmingCharacters(in: .whitespacesAndNewlines)
    guard let regex = try? NSRegularExpression(pattern: "\\s*[\\(（]\\d+[\\)）]\\s*$") else {
        return trimmed
    }
    let range = NSRange(trimmed.startIndex..<trimmed.endIndex, in: trimmed)
    return regex.stringByReplacingMatches(in: trimmed, options: [], range: range, withTemplate: "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
}

func headerMatchesTarget(header: String, chatName: String) -> Bool {
    let headerClean = stripGroupMemberCount(header)
    let targetClean = stripGroupMemberCount(chatName)
    let hNorm = normalizeForMatch(headerClean)
    let tNorm = normalizeForMatch(targetClean)
    // 标题识别过短或为空时不误判为切群失败，交给消息正文回查判定
    if hNorm.count < 2 || tNorm.count < 2 {
        return true
    }
    if ["微信", "wechat", "搜索", "聊天信息"].contains(hNorm) {
        return true
    }
    if hNorm.contains(tNorm) || tNorm.contains(hNorm) {
        return true
    }
    let hPrefix = String(hNorm.prefix(2))
    let tPrefix = String(tNorm.prefix(2))
    if hNorm.contains(tPrefix) || tNorm.contains(hPrefix) {
        return true
    }
    let hSet = Set(hNorm)
    let tSet = Set(tNorm)
    let overlap = hSet.intersection(tSet).count
    let denom = max(1, min(hSet.count, tSet.count))
    return Double(overlap) / Double(denom) >= 0.5
}

func countOccurrences(of needle: String, in haystack: String) -> Int {
    guard !needle.isEmpty, !haystack.isEmpty else { return 0 }
    var count = 0
    var searchStart = haystack.startIndex
    while searchStart < haystack.endIndex,
          let range = haystack.range(of: needle, range: searchStart..<haystack.endIndex) {
        count += 1
        searchStart = range.upperBound
    }
    return count
}

func bigramRecall(needle: String, in haystack: String) -> Double {
    let chars = Array(needle)
    guard chars.count >= 2 else {
        return haystack.contains(needle) ? 1.0 : 0.0
    }
    var total = 0
    var hit = 0
    for i in 0..<(chars.count - 1) {
        let bg = String([chars[i], chars[i + 1]])
        total += 1
        if haystack.contains(bg) {
            hit += 1
        }
    }
    return total > 0 ? Double(hit) / Double(total) : 0.0
}

/// 通过发送前后聊天记录快照对比，确认目标消息确实新出现在聊天记录区（排除输入框残留与旧消息误判）。
func verifyMessageAppeared(before: ChatSnapshot?, after: ChatSnapshot, needleRaw: String) -> Bool {
    guard after.ok else { return false }
    let fullNeedle = normalizeForMatch(needleRaw)
    guard !fullNeedle.isEmpty else { return false }

    let beforeJoined = normalizeForMatch((before?.historyLines ?? []).joined())
    let afterJoined = normalizeForMatch(after.historyLines.joined())
    guard !afterJoined.isEmpty else { return false }

    let inputJoined = normalizeForMatch(after.inputLines.joined())
    let checkNeedle = fullNeedle.count <= 24 ? fullNeedle : String(fullNeedle.suffix(20))

    let beforeCount = countOccurrences(of: checkNeedle, in: beforeJoined)
    let afterCount = countOccurrences(of: checkNeedle, in: afterJoined)
    if afterCount > beforeCount {
        return true
    }

    // 超长消息兜底检查头部片段（防止末尾被底部边界轻微裁切）
    if fullNeedle.count > 24 {
        let headNeedle = String(fullNeedle.prefix(20))
        if countOccurrences(of: headNeedle, in: afterJoined) > countOccurrences(of: headNeedle, in: beforeJoined) {
            return true
        }
    }

    // 处理发送与历史重复的文案且旧文案刚好滚出顶部的场景：要求聊天历史确实发生变化且底部出现目标文案，同时未残留在输入框
    let historyChanged = (before == nil) || (afterJoined != beforeJoined)
    let afterBottom = normalizeForMatch(after.historyLines.suffix(6).joined())
    let beforeBottom = normalizeForMatch((before?.historyLines.suffix(6) ?? []).joined())
    let stillInInput = !inputJoined.isEmpty && inputJoined.contains(checkNeedle)

    if historyChanged && afterCount > 0 && afterBottom.contains(checkNeedle) && !stillInInput {
        return true
    }

    // OCR 单字识别容错（仅限 5 字以上且聊天历史确实发生变化、输入框未残留的场景）
    if historyChanged && !stillInInput && checkNeedle.count >= 5 {
        let afterScore = bigramRecall(needle: checkNeedle, in: afterBottom)
        let beforeScore = bigramRecall(needle: checkNeedle, in: beforeBottom)
        if afterScore >= 0.70 && (before == nil || beforeScore < 0.70 || after.historyLines.count > (before?.historyLines.count ?? 0)) {
            return true
        }
    }

    return false
}

/// 尝试通过 AX 辅助功能树读取微信右侧聊天记录（WeChat 4.2.0 Qt 默认禁用内部 AX 树时会返回 nil 并回退 OCR）。
func readChatSnapshotViaAX(wechat: NSRunningApplication) -> ChatSnapshot? {
    let appElem = AXUIElementCreateApplication(wechat.processIdentifier)
    AXUIElementSetAttributeValue(appElem, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
    AXUIElementSetAttributeValue(appElem, "AXManualAccessibility" as CFString, kCFBooleanTrue)
    let windows = (copyAXAttribute(appElem, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
    guard let mainWin = windows.first, let winFrame = frameAttr(mainWin) else {
        return nil
    }
    let winX = winFrame["x"] ?? 0.0
    let winY = winFrame["y"] ?? 0.0
    let winW = winFrame["w"] ?? 1000.0
    let winH = winFrame["h"] ?? 700.0
    guard winW >= 300.0 && winH >= 200.0 else {
        return nil
    }

    let nodes = collectAXNodes(from: mainWin, maxDepth: 12, maxNodes: 400, onlyText: true, textLimit: 300)
    if nodes.count <= 8 {
        // 仅暴露外层窗口 chrome（如 WeChat 4.2.0 Qt 的 5 个节点），说明内部 AX 不可读
        return nil
    }

    let splitX = winX + min(330.0, max(winW * 0.25, winW * 0.36))
    let headerBottomY = winY + min(75.0, max(45.0, winH * 0.11))
    let inputTopY = winY + winH - min(180.0, max(130.0, winH * 0.24))

    var headerCandidates: [(Double, String)] = []
    var historyEntries: [(Double, String)] = []
    var inputLines: [String] = []

    for node in nodes {
        let role = (node["role"] as? String) ?? ""
        let text = ((node["value"] as? String) ?? (node["title"] as? String) ?? (node["description"] as? String) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { continue }
        guard let frame = node["frame"] as? [String: Double] else { continue }
        let nx = frame["x"] ?? 0.0
        let ny = frame["y"] ?? 0.0
        if nx < splitX {
            continue
        }
        if role == "AXTextArea" || role == "AXTextField" || ny >= inputTopY {
            inputLines.append(text)
        } else if ny <= headerBottomY {
            headerCandidates.append((ny, text))
        } else {
            historyEntries.append((ny, text))
        }
    }

    guard !historyEntries.isEmpty else {
        return nil
    }

    headerCandidates.sort { $0.0 < $1.0 }
    historyEntries.sort { $0.0 < $1.0 }
    let chatTitle = headerCandidates.first?.1 ?? stringAttr(mainWin, kAXTitleAttribute as String)

    return ChatSnapshot(
        ok: true,
        status: "ok",
        detail: "",
        method: "ax",
        chatTitle: chatTitle,
        historyLines: historyEntries.map { $0.1 },
        inputLines: inputLines
    )
}

/// 通过 ScreenCaptureKit 截取微信主窗口 + Apple Vision 中文 OCR 读取真实聊天记录区。
func readChatSnapshotViaOCR(wechat: NSRunningApplication) -> ChatSnapshot {
    guard CGPreflightScreenCaptureAccess() else {
        return ChatSnapshot(
            ok: false,
            status: "screen_recording_denied",
            detail: "无法读取微信真实聊天记录进行发送回查（未授予 macOS「屏幕录制」权限且微信未暴露辅助功能聊天树）；请在 系统设置 -> 隐私与安全性 -> 屏幕录制 中勾选 WxBot 并重启应用后重试",
            method: "",
            chatTitle: "",
            historyLines: [],
            inputLines: []
        )
    }

    let pid = wechat.processIdentifier
    let semList = DispatchSemaphore(value: 0)
    var targetWindow: SCWindow?
    var listError: Error?

    SCShareableContent.getExcludingDesktopWindows(false, onScreenWindowsOnly: true) { content, error in
        listError = error
        if let windows = content?.windows {
            targetWindow = windows
                .filter { $0.owningApplication?.processID == pid && $0.frame.width >= 300 && $0.frame.height >= 200 }
                .max(by: { ($0.frame.width * $0.frame.height) < ($1.frame.width * $1.frame.height) })
        }
        semList.signal()
    }
    if semList.wait(timeout: .now() + 2.0) == .timedOut {
        return ChatSnapshot(
            ok: false,
            status: "verify_failed",
            detail: "获取微信窗口截图列表超时（微信客户端可能被挂起，请亮屏解锁并检查微信）",
            method: "",
            chatTitle: "",
            historyLines: [],
            inputLines: []
        )
    }
    guard let win = targetWindow else {
        let errHint = listError.map { " (\($0.localizedDescription))" } ?? ""
        return ChatSnapshot(
            ok: false,
            status: "wechat_inactive",
            detail: "未找到可见的微信主窗口，无法回查聊天记录（微信客户端可能被挂起或最小化，请亮屏解锁并保持微信可见）\(errHint)",
            method: "",
            chatTitle: "",
            historyLines: [],
            inputLines: []
        )
    }

    let filter = SCContentFilter(desktopIndependentWindow: win)
    let config = SCStreamConfiguration()
    // 兼顾 OCR 识别精度与速度：1.5x 分辨率且限制最大宽度，减少单次 Vision 耗时避免触发接口超时
    let scale = min(1.5, 1600.0 / max(1.0, Double(win.frame.width)))
    config.width = max(1, Int(Double(win.frame.width) * max(1.0, scale)))
    config.height = max(1, Int(Double(win.frame.height) * max(1.0, scale)))
    config.showsCursor = false
    config.scalesToFit = true

    let semShot = DispatchSemaphore(value: 0)
    var capturedImage: CGImage?
    var shotError: Error?
    SCScreenshotManager.captureImage(contentFilter: filter, configuration: config) { image, error in
        capturedImage = image
        shotError = error
        semShot.signal()
    }
    if semShot.wait(timeout: .now() + 2.5) == .timedOut || capturedImage == nil {
        let errHint = shotError.map { " (\($0.localizedDescription))" } ?? ""
        return ChatSnapshot(
            ok: false,
            status: "verify_failed",
            detail: "截取微信聊天窗口失败，无法回查发送结果（请确认亮屏解锁并授予 WxBot「屏幕录制」权限）\(errHint)",
            method: "",
            chatTitle: "",
            historyLines: [],
            inputLines: []
        )
    }

    guard let fullImg = capturedImage else {
        return ChatSnapshot(
            ok: false,
            status: "verify_failed",
            detail: "微信窗口图像为空，无法回查聊天记录",
            method: "",
            chatTitle: "",
            historyLines: [],
            inputLines: []
        )
    }

    // 仅裁剪右侧聊天面板，排除左侧图标栏与会话列表，杜绝列表摘要误匹配
    let winW = max(Double(win.frame.width), 400.0)
    let winH = max(Double(win.frame.height), 400.0)
    let leftCutRatio = min(0.38, max(0.24, 310.0 / winW))
    let cropX = Int(Double(fullImg.width) * leftCutRatio)
    let cropW = max(1, fullImg.width - cropX)
    let cropRect = CGRect(x: cropX, y: 0, width: cropW, height: fullImg.height)
    let rightPaneImg = fullImg.cropping(to: cropRect) ?? fullImg

    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    req.usesLanguageCorrection = true

    let handler = VNImageRequestHandler(cgImage: rightPaneImg, options: [:])
    do {
        try handler.perform([req])
    } catch {
        return ChatSnapshot(
            ok: false,
            status: "verify_failed",
            detail: "微信聊天记录 OCR 识别失败: \(error.localizedDescription)",
            method: "",
            chatTitle: "",
            historyLines: [],
            inputLines: []
        )
    }

    let observations = (req.results ?? []).sorted { a, b in
        if abs(a.boundingBox.midY - b.boundingBox.midY) > 0.015 {
            return a.boundingBox.midY > b.boundingBox.midY
        }
        return a.boundingBox.minX < b.boundingBox.minX
    }

    // Vision 归一化坐标系：y=1.0 为顶部标题栏，y=0.0 为底部输入框
    let topHeaderRatio = min(0.14, max(0.07, 62.0 / winH))
    let bottomInputRatio = min(0.28, max(0.20, 165.0 / winH))

    var headerLines: [String] = []
    var historyLines: [String] = []
    var inputLines: [String] = []

    for obs in observations {
        guard let candidate = obs.topCandidates(1).first else { continue }
        let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { continue }
        let box = obs.boundingBox
        if box.midY >= (1.0 - topHeaderRatio) {
            headerLines.append(text)
        } else if box.midY <= bottomInputRatio {
            inputLines.append(text)
        } else if box.midY < 0.34 && box.maxX < 0.45 {
            // 额外兜底：若用户手动拉高输入框，左下角未发出的短文本归入输入框，不计为已发气泡
            inputLines.append(text)
        } else {
            historyLines.append(text)
        }
    }

    // 过滤顶部栏纯符号（如 "..." 菜单按钮），优先取有效会话标题
    let chatTitle = headerLines.first(where: { !normalizeForMatch(stripGroupMemberCount($0)).isEmpty }) ?? (headerLines.first ?? "")
    return ChatSnapshot(
        ok: true,
        status: "ok",
        detail: "",
        method: "ocr",
        chatTitle: chatTitle,
        historyLines: historyLines,
        inputLines: inputLines
    )
}

func readWeChatChatSnapshot(wechat: NSRunningApplication) -> ChatSnapshot {
    if let reason = currentDisplayState().blockReason() {
        return ChatSnapshot(
            ok: false,
            status: "screen_locked",
            detail: reason,
            method: "",
            chatTitle: "",
            historyLines: [],
            inputLines: []
        )
    }
    if let axSnap = readChatSnapshotViaAX(wechat: wechat) {
        return axSnap
    }
    return readChatSnapshotViaOCR(wechat: wechat)
}

// MARK: - 子命令实现

func cmdCheckAuth() {
    let trusted = AXIsProcessTrusted()
    let wechat = findRunningApp(bundleID: wechatBundleID)
    let front = NSWorkspace.shared.frontmostApplication
    let disp = currentDisplayState()
    emitJSON([
        "ok": true,
        "trusted": trusted,
        "screen_recording_granted": CGPreflightScreenCaptureAccess(),
        "screen_locked": disp.screenLocked,
        "display_asleep": disp.displayAsleep,
        "screen_saver_active": disp.screenSaverActive,
        "on_console": disp.onConsole,
        "wechat_running": wechat != nil,
        "wechat_pid": wechat?.processIdentifier ?? -1,
        "wechat_visible_window": wechat.map { hasVisibleMainWindow(pid: $0.processIdentifier) } ?? false,
        "frontmost_bundle": front?.bundleIdentifier ?? "",
        "frontmost_name": front?.localizedName ?? "",
        "idle_seconds": currentIdleSeconds(),
    ])
}

func cmdIdle() {
    emitJSON([
        "ok": true,
        "idle_seconds": currentIdleSeconds(),
    ])
}

func cmdProbe() {
    let trusted = AXIsProcessTrusted()
    guard trusted else {
        emitJSON([
            "ok": false,
            "status": "not_trusted",
            "detail": "尚未授予终端辅助功能权限：请在 系统设置 -> 隐私与安全性 -> 辅助功能 中勾选当前终端应用",
        ])
        return
    }

    guard let wechat = findRunningApp(bundleID: wechatBundleID) else {
        emitJSON([
            "ok": false,
            "status": "wechat_not_running",
            "detail": "微信当前未运行，请先打开并登录 Mac 微信",
        ])
        return
    }

    let appElem = AXUIElementCreateApplication(wechat.processIdentifier)
    // 尝试通过标准 macOS 辅助功能属性唤醒 Qt 4.x 内部无障碍树（与 VoiceOver 机制一致，零入侵）
    let errEnhanced = AXUIElementSetAttributeValue(
        appElem, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue
    )
    let errManual = AXUIElementSetAttributeValue(
        appElem, "AXManualAccessibility" as CFString, kCFBooleanTrue
    )
    Thread.sleep(forTimeInterval: 0.15)
    let windows = (copyAXAttribute(appElem, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []

    var windowSummaries: [[String: Any]] = []
    for (idx, win) in windows.enumerated() {
        let title = stringAttr(win, kAXTitleAttribute as String)
        let nodes = collectAXNodes(from: win, maxDepth: 10, maxNodes: 250, onlyText: false, textLimit: 60)
        let textNodes = nodes.filter {
            $0["title"] != nil || $0["description"] != nil || $0["value"] != nil
        }
        windowSummaries.append([
            "index": idx,
            "title": title,
            "frame": frameAttr(win) ?? [:],
            "total_nodes_sampled": nodes.count,
            "text_nodes_sampled": textNodes.count,
            "sample_all_nodes": Array(nodes.prefix(20)),
            "sample_text_nodes": Array(textNodes.prefix(40)),
        ])
    }

    let nc = findRunningApp(bundleID: notificationCenterBundleID)
    var ncWindowsCount = 0
    if let ncApp = nc {
        let ncElem = AXUIElementCreateApplication(ncApp.processIdentifier)
        let ncWins = (copyAXAttribute(ncElem, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
        ncWindowsCount = ncWins.count
    }

    let disp = currentDisplayState()
    emitJSON([
        "ok": true,
        "trusted": trusted,
        "screen_recording_granted": CGPreflightScreenCaptureAccess(),
        "screen_locked": disp.screenLocked,
        "display_asleep": disp.displayAsleep,
        "screen_saver_active": disp.screenSaverActive,
        "on_console": disp.onConsole,
        "wechat_pid": wechat.processIdentifier,
        "ax_enhanced_err": errEnhanced.rawValue,
        "ax_manual_err": errManual.rawValue,
        "wechat_windows_count": windows.count,
        "windows": windowSummaries,
        "notification_center_running": nc != nil,
        "notification_center_windows": ncWindowsCount,
    ])
}

func cmdReadWeChatAX() {
    guard AXIsProcessTrusted() else {
        emitJSON(["ok": false, "status": "not_trusted", "nodes": []])
        return
    }
    guard let wechat = findRunningApp(bundleID: wechatBundleID) else {
        emitJSON(["ok": false, "status": "wechat_not_running", "nodes": []])
        return
    }
    let appElem = AXUIElementCreateApplication(wechat.processIdentifier)
    AXUIElementSetAttributeValue(appElem, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
    AXUIElementSetAttributeValue(appElem, "AXManualAccessibility" as CFString, kCFBooleanTrue)
    let windows = (copyAXAttribute(appElem, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
    guard let mainWin = windows.first else {
        emitJSON(["ok": true, "window_title": "", "window_frame": [:], "nodes": []])
        return
    }
    let nodes = collectAXNodes(from: mainWin, maxDepth: 12, maxNodes: 400, onlyText: true, textLimit: 300)
    emitJSON([
        "ok": true,
        "window_title": stringAttr(mainWin, kAXTitleAttribute as String),
        "window_frame": frameAttr(mainWin) ?? [:],
        "nodes": nodes,
    ])
}

func cmdReadChatHistory() {
    if let reason = currentDisplayState().blockReason() {
        emitJSON([
            "ok": false,
            "status": "screen_locked",
            "detail": reason,
            "messages": [],
            "input_texts": [],
        ])
        return
    }
    guard let wechat = findRunningApp(bundleID: wechatBundleID) else {
        emitJSON([
            "ok": false,
            "status": "wechat_inactive",
            "detail": "微信当前未运行，请先打开并登录 Mac 微信",
            "messages": [],
            "input_texts": [],
        ])
        return
    }
    let snap = readWeChatChatSnapshot(wechat: wechat)
    emitJSON([
        "ok": snap.ok,
        "status": snap.status,
        "detail": snap.detail,
        "method": snap.method,
        "chat_title": snap.chatTitle,
        "messages": snap.historyLines,
        "input_texts": snap.inputLines,
    ])
}

/// 静默截取单个微信窗口（主窗口或独立弹出的群聊窗口），返回带归一化坐标的 OCR 文本块。
/// 全程不激活微信、不移动鼠标、不抢夺前台窗口焦点。
func captureWindowOCRBlocks(win: SCWindow, isMainWindow: Bool) -> [String: Any]? {
    let filter = SCContentFilter(desktopIndependentWindow: win)
    let config = SCStreamConfiguration()
    let scale = min(1.5, 1600.0 / max(1.0, Double(win.frame.width)))
    config.width = max(1, Int(Double(win.frame.width) * max(1.0, scale)))
    config.height = max(1, Int(Double(win.frame.height) * max(1.0, scale)))
    config.showsCursor = false
    config.scalesToFit = true

    let semShot = DispatchSemaphore(value: 0)
    var capturedImage: CGImage?
    SCScreenshotManager.captureImage(contentFilter: filter, configuration: config) { image, _ in
        capturedImage = image
        semShot.signal()
    }
    if semShot.wait(timeout: .now() + 2.5) == .timedOut {
        return nil
    }
    guard let fullImg = capturedImage else {
        return nil
    }

    let winW = max(Double(win.frame.width), 300.0)
    let winH = max(Double(win.frame.height), 200.0)

    // 主窗口需裁掉左侧会话列表；双击弹出的独立群聊窗口没有左侧会话栏，整窗识别即可
    let paneImg: CGImage
    if isMainWindow {
        let leftCutRatio = min(0.38, max(0.24, 310.0 / winW))
        let cropX = Int(Double(fullImg.width) * leftCutRatio)
        let cropW = max(1, fullImg.width - cropX)
        let cropRect = CGRect(x: cropX, y: 0, width: cropW, height: fullImg.height)
        paneImg = fullImg.cropping(to: cropRect) ?? fullImg
    } else {
        paneImg = fullImg
    }

    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    req.usesLanguageCorrection = true

    let handler = VNImageRequestHandler(cgImage: paneImg, options: [:])
    do {
        try handler.perform([req])
    } catch {
        return nil
    }

    let observations = (req.results ?? []).sorted { a, b in
        if abs(a.boundingBox.midY - b.boundingBox.midY) > 0.012 {
            return a.boundingBox.midY > b.boundingBox.midY
        }
        return a.boundingBox.minX < b.boundingBox.minX
    }

    let topHeaderRatio = min(0.14, max(0.06, 60.0 / winH))
    let bottomInputRatio = min(0.28, max(0.18, 155.0 / winH))

    var headerLines: [String] = []
    var blocks: [[String: Any]] = []

    for obs in observations {
        guard let candidate = obs.topCandidates(1).first else { continue }
        let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { continue }
        let box = obs.boundingBox
        if box.midY >= (1.0 - topHeaderRatio) {
            headerLines.append(text)
            continue
        }
        if box.midY <= bottomInputRatio {
            continue
        }
        if box.midY < 0.33 && box.maxX < 0.45 && box.minX < 0.06 {
            continue
        }
        blocks.append([
            "text": text,
            "min_x": Double(box.minX),
            "max_x": Double(box.maxX),
            "mid_y": Double(box.midY),
            "height": Double(box.height),
        ])
    }

    let rawWinTitle = (win.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let headerTitle = headerLines.first(where: { !normalizeForMatch(stripGroupMemberCount($0)).isEmpty }) ?? (headerLines.first ?? "")
    let resolvedTitle: String
    if !isMainWindow && !rawWinTitle.isEmpty && rawWinTitle != "微信" && rawWinTitle != "WeChat" {
        resolvedTitle = stripGroupMemberCount(rawWinTitle)
    } else if !headerTitle.isEmpty {
        resolvedTitle = stripGroupMemberCount(headerTitle)
    } else {
        resolvedTitle = stripGroupMemberCount(rawWinTitle)
    }

    return [
        "window_id": Int(win.windowID),
        "window_title": rawWinTitle,
        "chat_title": resolvedTitle,
        "is_main": isMainWindow,
        "width": Double(win.frame.width),
        "height": Double(win.frame.height),
        "blocks": blocks,
    ]
}

/// 枚举并静默 OCR 扫描所有可见微信聊天窗口（含后台被遮挡的独立弹出群窗），绝不抢焦点。
func cmdReadChatWindows() {
    if let reason = currentDisplayState().blockReason() {
        emitJSON([
            "ok": false,
            "status": "screen_locked",
            "detail": reason,
            "windows": [],
        ])
        return
    }
    guard CGPreflightScreenCaptureAccess() else {
        emitJSON([
            "ok": false,
            "status": "screen_recording_denied",
            "detail": "未授予 macOS「屏幕录制」权限，无法后台静默扫描微信窗口",
            "windows": [],
        ])
        return
    }
    guard let wechat = findRunningApp(bundleID: wechatBundleID) else {
        emitJSON([
            "ok": false,
            "status": "wechat_inactive",
            "detail": "微信当前未运行",
            "windows": [],
        ])
        return
    }

    // 可选从 stdin 读取筛选参数：target_chats / include_main_window / max_windows
    var targetChats: [String] = []
    var includeMainWindow = true
    var maxWindows = 4
    let stdinData = FileHandle.standardInput.readDataToEndOfFile()
    if !stdinData.isEmpty,
       let obj = try? JSONSerialization.jsonObject(with: stdinData) as? [String: Any] {
        if let arr = obj["target_chats"] as? [String] {
            targetChats = arr.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
        }
        if let inc = obj["include_main_window"] as? Bool {
            includeMainWindow = inc
        }
        if let mw = obj["max_windows"] as? Int, mw > 0 {
            maxWindows = min(10, mw)
        }
    }
    let normalizedTargets = Set(targetChats.map { normalizeForMatch(stripGroupMemberCount($0)) }.filter { !$0.isEmpty })

    let pid = wechat.processIdentifier
    let semList = DispatchSemaphore(value: 0)
    var candidateWindows: [SCWindow] = []
    SCShareableContent.getExcludingDesktopWindows(false, onScreenWindowsOnly: true) { content, _ in
        if let windows = content?.windows {
            candidateWindows = windows.filter {
                $0.owningApplication?.processID == pid
                    && $0.frame.width >= 300
                    && $0.frame.height >= 200
            }
        }
        semList.signal()
    }
    if semList.wait(timeout: .now() + 2.0) == .timedOut {
        emitJSON([
            "ok": false,
            "status": "timeout",
            "detail": "枚举微信窗口列表超时",
            "windows": [],
        ])
        return
    }

    guard !candidateWindows.isEmpty else {
        emitJSON([
            "ok": true,
            "status": "no_windows",
            "detail": "未发现未最小化的微信聊天窗口",
            "windows": [],
        ])
        return
    }

    // 识别主窗口：优先标题为「微信/WeChat」且宽 >= 650 的最大窗口，其次取面积最大且宽 >= 650 的窗口
    let mainWindowID: CGWindowID? = {
        let titledMain = candidateWindows
            .filter {
                let t = ($0.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                return (t.isEmpty || t == "微信" || t == "WeChat") && $0.frame.width >= 650
            }
            .max(by: { ($0.frame.width * $0.frame.height) < ($1.frame.width * $1.frame.height) })
        if let m = titledMain {
            return m.windowID
        }
        if candidateWindows.count == 1, let only = candidateWindows.first, only.frame.width >= 650 {
            return only.windowID
        }
        return candidateWindows
            .filter { $0.frame.width >= 680 }
            .max(by: { ($0.frame.width * $0.frame.height) < ($1.frame.width * $1.frame.height) })?
            .windowID
    }()

    // 独立群聊窗口优先（精准对应目标群且无需裁左侧栏），主窗口排后作为兜底
    var selected: [(SCWindow, Bool)] = []
    for win in candidateWindows {
        let isMain = (win.windowID == mainWindowID)
        if isMain {
            continue
        }
        let rawTitle = (win.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let normTitle = normalizeForMatch(stripGroupMemberCount(rawTitle))
        if !normalizedTargets.isEmpty && !normTitle.isEmpty {
            let matched = normalizedTargets.contains { target in
                normTitle == target || normTitle.contains(target) || target.contains(normTitle)
            }
            if !matched {
                continue
            }
        }
        selected.append((win, false))
    }

    if includeMainWindow, let mID = mainWindowID, let mainWin = candidateWindows.first(where: { $0.windowID == mID }) {
        selected.append((mainWin, true))
    }

    var results: [[String: Any]] = []
    for (win, isMain) in selected.prefix(maxWindows) {
        if let item = captureWindowOCRBlocks(win: win, isMainWindow: isMain) {
            results.append(item)
        }
    }

    emitJSON([
        "ok": true,
        "status": "ok",
        "detail": "",
        "windows": results,
    ])
}

func cmdReadNotifications() {
    guard AXIsProcessTrusted() else {
        emitJSON(["ok": false, "status": "not_trusted", "items": []])
        return
    }
    guard let nc = findRunningApp(bundleID: notificationCenterBundleID) else {
        emitJSON(["ok": true, "items": []])
        return
    }
    let ncElem = AXUIElementCreateApplication(nc.processIdentifier)
    let windows = (copyAXAttribute(ncElem, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
    var items: [[String: Any]] = []
    for win in windows {
        let winTitle = stringAttr(win, kAXTitleAttribute as String)
        // 过滤桌面小组件窗口（如天气/时钟/日历），仅关注真实通知横幅窗口
        if winTitle.contains("::") || winTitle == "月" {
            continue
        }
        let nodes = collectAXNodes(from: win, maxDepth: 12, maxNodes: 200, onlyText: true, textLimit: 300)
        var texts: [String] = []
        for node in nodes {
            for key in ["title", "value", "description"] {
                if let s = node[key] as? String, !s.isEmpty, !texts.contains(s) {
                    texts.append(s)
                }
            }
        }
        if !texts.isEmpty {
            items.append([
                "window_title": winTitle,
                "texts": texts,
            ])
        }
    }
    emitJSON(["ok": true, "items": items])
}

struct SendRequest: Decodable {
    let chat_name: String
    let text: String
    let at_users: [String]?
    let at_all: Bool?
    let restore_app: Bool?
    let mouse_abort_px: Double?
    let verify: Bool?
    let verify_timeout_sec: Double?
    let verify_interval_sec: Double?
}

func cmdSend() {
    guard AXIsProcessTrusted() else {
        emitJSON([
            "ok": false,
            "verified": false,
            "status": "error",
            "detail": "缺少 macOS 辅助功能权限，无法执行拟人化发送",
        ])
        return
    }

    // 0. 锁屏/息屏前置硬拦截：单纯息屏（未锁屏）先尝试自动唤醒，已锁屏或唤醒失败绝不盲发
    if let reason = ensureDisplayAwakeAndUnlocked(timeoutSec: 0.85) {
        emitJSON([
            "ok": false,
            "verified": false,
            "status": "screen_locked",
            "detail": reason,
        ])
        return
    }

    let stdinData = FileHandle.standardInput.readDataToEndOfFile()
    guard let req = try? JSONDecoder().decode(SendRequest.self, from: stdinData) else {
        emitJSON([
            "ok": false,
            "verified": false,
            "status": "error",
            "detail": "发送参数 JSON 解析失败",
        ])
        return
    }

    guard let wechat = findRunningApp(bundleID: wechatBundleID) else {
        emitJSON([
            "ok": false,
            "verified": false,
            "status": "wechat_inactive",
            "detail": "微信当前未运行，请先打开并登录 Mac 微信",
        ])
        return
    }

    let verifyEnabled = req.verify ?? true
    let verifyTimeoutSec = max(1.0, min(15.0, req.verify_timeout_sec ?? 3.5))
    let verifyIntervalSec = max(0.2, min(1.5, req.verify_interval_sec ?? 0.45))

    let prevApp = NSWorkspace.shared.frontmostApplication
    let restoreApp = req.restore_app ?? true
    let abortThreshold = req.mouse_abort_px ?? 30.0
    let startMouse = currentMouseLocation()
    let clipboard = ClipboardGuard()

    func shouldAbort() -> Bool {
        guard let start = startMouse, let now = currentMouseLocation() else {
            return false
        }
        return distance(start, now) > abortThreshold
    }

    func finishAndRestore() {
        clipboard.restore()
        if restoreApp, let prev = prevApp, prev.bundleIdentifier != wechatBundleID {
            prev.activate()
        }
    }

    func fail(_ status: String, _ detail: String) {
        finishAndRestore()
        emitJSON([
            "ok": false,
            "verified": false,
            "status": status,
            "detail": detail,
        ])
    }

    func checkActiveOrFail() -> Bool {
        if let reason = currentDisplayState().blockReason() {
            fail("screen_locked", reason)
            return false
        }
        // 先泵 RunLoop 并结合 WindowServer 顶层窗口判断，避免 CLI 缓存误报失去前台焦点
        if !isWeChatFrontmost(wechat, pumpSec: 0.02) {
            fail("wechat_inactive", "发送过程中微信失去前台焦点（微信客户端可能被挂起或窗口被遮挡，请亮屏解锁并检查微信）")
            return false
        }
        return true
    }

    // 1. 激活微信并强校验确实处于前台且存在可见主窗口
    let activateRes = ensureWeChatForegroundAndVisible(wechat, timeoutSec: 2.0)
    if !activateRes.ok {
        fail(activateRes.status, activateRes.detail)
        return
    }
    randomSleepMs(120, 220)
    if shouldAbort() {
        fail("aborted_by_user", "检测到用户移动鼠标，已紧急刹车中止")
        return
    }

    // 2. Command + F 聚焦微信全局搜索框
    // Virtual key 3 = 'f'
    postKey(keyCode: 3, flags: .maskCommand)
    randomSleepMs(180, 280)
    if shouldAbort() {
        fail("aborted_by_user", "检测到用户移动鼠标，已紧急刹车中止")
        return
    }

    // 3. 粘贴目标会话名称并回车进入
    pasteText(req.chat_name, clipboard: clipboard)
    randomSleepMs(420, 620)
    if shouldAbort() {
        fail("aborted_by_user", "检测到用户移动鼠标，已紧急刹车中止")
        return
    }

    // Virtual key 36 = Return
    postKey(keyCode: 36)
    randomSleepMs(260, 380)
    if shouldAbort() {
        fail("aborted_by_user", "检测到用户移动鼠标，已紧急刹车中止")
        return
    }
    if !checkActiveOrFail() {
        return
    }

    // 3.5 发送前抓取目标群真实聊天记录基线快照，并确认回查通道可用且未串群
    var beforeSnap: ChatSnapshot? = nil
    if verifyEnabled {
        let snap = readWeChatChatSnapshot(wechat: wechat)
        if !snap.ok {
            fail(snap.status, snap.detail)
            return
        }
        if !headerMatchesTarget(header: snap.chatTitle, chatName: req.chat_name) {
            fail(
                "verify_failed",
                "目标会话切换校验失败：当前微信窗口为「\(snap.chatTitle)」，并非目标群「\(req.chat_name)」，已中止发送防止串群"
            )
            return
        }
        beforeSnap = snap
    }

    // 4. 处理 @所有人（需主号为群主或管理员）
    if req.at_all == true {
        typeUnicodeString("@")
        randomSleepMs(180, 280)
        pasteText("所有人", clipboard: clipboard)
        randomSleepMs(260, 400)
        if shouldAbort() {
            fail("aborted_by_user", "检测到用户移动鼠标，已紧急刹车中止")
            return
        }
        postKey(keyCode: 36)
        randomSleepMs(140, 240)
    }

    // 5. 处理 @指定群成员
    for user in (req.at_users ?? []) {
        let cleanUser = user.trimmingCharacters(in: .whitespacesAndNewlines)
        if cleanUser.isEmpty { continue }
        typeUnicodeString("@")
        randomSleepMs(180, 280)
        pasteText(cleanUser, clipboard: clipboard)
        randomSleepMs(280, 420)
        if shouldAbort() {
            fail("aborted_by_user", "检测到用户移动鼠标，已紧急刹车中止")
            return
        }
        postKey(keyCode: 36)
        randomSleepMs(140, 240)
    }

    // 6. 粘贴消息正文并回车发送
    if !req.text.isEmpty {
        pasteText(req.text, clipboard: clipboard)
        randomSleepMs(140, 260)
    }

    if shouldAbort() {
        fail("aborted_by_user", "检测到用户移动鼠标，已紧急刹车中止")
        return
    }
    if !checkActiveOrFail() {
        return
    }

    postKey(keyCode: 36)

    // 7. 真实聊天记录回查确认（切回原 App 前轮询，带超时与重试）
    if !verifyEnabled {
        randomSleepMs(150, 250)
        finishAndRestore()
        emitJSON([
            "ok": true,
            "verified": false,
            "status": "sent",
            "detail": "已执行按键发送（未开启聊天记录回查）",
        ])
        return
    }

    let trimmedText = stripZeroWidth(req.text).trimmingCharacters(in: .whitespacesAndNewlines)
    let verifyNeedle: String
    if !trimmedText.isEmpty {
        verifyNeedle = trimmedText
    } else if req.at_all == true {
        verifyNeedle = "所有人"
    } else if let firstAt = (req.at_users ?? []).first(where: { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }) {
        verifyNeedle = firstAt
    } else {
        fail("verify_failed", "发送内容为空，无法执行聊天记录回查校验")
        return
    }

    // 等待微信渲染刚发出的消息气泡
    Thread.sleep(forTimeInterval: 0.35)
    let verifyDeadline = Date().addingTimeInterval(verifyTimeoutSec)
    var attempts = 0
    var lastStatus = "verify_timeout"
    var lastDetail = ""

    while true {
        attempts += 1
        if let reason = currentDisplayState().blockReason() {
            fail("screen_locked", reason)
            return
        }

        let afterSnap = readWeChatChatSnapshot(wechat: wechat)
        if !afterSnap.ok {
            lastStatus = afterSnap.status
            lastDetail = afterSnap.detail
            if afterSnap.status == "screen_locked"
                || afterSnap.status == "wechat_inactive"
                || afterSnap.status == "screen_recording_denied"
            {
                fail(afterSnap.status, afterSnap.detail)
                return
            }
        } else if verifyMessageAppeared(before: beforeSnap, after: afterSnap, needleRaw: verifyNeedle) {
            finishAndRestore()
            emitJSON([
                "ok": true,
                "verified": true,
                "verify_method": afterSnap.method,
                "verify_attempts": attempts,
                "status": "sent",
                "detail": "已发送并在聊天记录中回查确认(\(afterSnap.method)，第 \(attempts) 次回查命中)",
            ])
            return
        }

        if Date() >= verifyDeadline {
            break
        }
        Thread.sleep(forTimeInterval: verifyIntervalSec)
    }

    let timeoutDetail = lastDetail.isEmpty
        ? "发送后在 \(String(format: "%.1f", verifyTimeoutSec))s 内回查聊天记录 \(attempts) 次未确认到该消息（微信客户端可能被挂起、未聚焦或发送失败，请亮屏解锁并检查微信）"
        : lastDetail
    fail(lastStatus == "ok" ? "verify_timeout" : lastStatus, timeoutDetail)
}

// MARK: - 主入口

let args = CommandLine.arguments
let command = args.count > 1 ? args[1] : "check-auth"

switch command {
case "check-auth":
    cmdCheckAuth()
case "idle":
    cmdIdle()
case "probe":
    cmdProbe()
case "read-wechat-ax":
    cmdReadWeChatAX()
case "read-chat-history":
    cmdReadChatHistory()
case "read-chat-windows":
    cmdReadChatWindows()
case "read-notifications":
    cmdReadNotifications()
case "send":
    cmdSend()
default:
    emitJSON([
        "ok": false,
        "status": "error",
        "detail": "未知子命令: \(command)。支持: check-auth, idle, probe, read-wechat-ax, read-chat-history, read-chat-windows, read-notifications, send",
    ])
}
