import AppKit
import Foundation
import SwiftUI
import WebKit

/// Executable PR 2 contract harness for `TerminalSurface`, `FrameWebLaunch`,
/// `FrameWebAuthBootstrap`, `WebConsoleHost`, and `FrameWebDeckView`.
/// All network traffic targets the loopback fixture started by
/// `tests/tui/test_terminal_surface_contract.py`.
@main
@MainActor
struct TerminalSurfaceTests {
  struct Failure: Error { let message: String }

  static func require(_ value: Bool, _ message: String, line: UInt = #line) throws {
    if !value { throw Failure(message: "Line \(line): \(message)") }
  }

  static func waitFor(timeout: TimeInterval = 10, line: UInt = #line, _ condition: () -> Bool) async throws {
    let deadline = Date().addingTimeInterval(timeout)
    while !condition() {
      if Date() > deadline {
        throw Failure(message: "Timed out waiting for condition at line \(line)")
      }
      try await Task.sleep(for: .milliseconds(25))
    }
  }

  static func launchHelpersContract() throws {
    let loopback = URL(string: "http://127.0.0.1:8082/")!
    let bind = FrameWebLaunch.bind(url: loopback)
    try require(bind == FrameWebLaunch.Bind(host: "127.0.0.1", port: 8082), "Loopback bind failed")
    try require(bind?.startArguments == ["web", "--ip", "127.0.0.1", "--port", "8082"], "Unexpected startArguments")
    try require(FrameWebLaunch.bind(url: URL(string: "https://127.0.0.1:8082/")!) == nil, "HTTPS must not bind")
    try require(FrameWebLaunch.bind(url: URL(string: "http://example.com:8082/")!) == nil, "Remote host must not bind")

    try require(
      FrameWebLaunch.createTokenArguments() == ["web", "--create-token", "--token-name", "vibecrafted-app"],
      "Unexpected default createTokenArguments"
    )
    try require(
      FrameWebLaunch.createTokenArguments(tokenName: "custom-app")
        == ["web", "--create-token", "--token-name", "custom-app"],
      "Unexpected custom createTokenArguments"
    )

    let multiLine = "Created token successfully\n\nvibecrafted-app: tok_live_fixture_42\n"
    try require(
      FrameWebLaunch.parseCreatedTokenOutput(multiLine) == "tok_live_fixture_42",
      "Failed to parse multi-line --create-token stdout"
    )
    try require(
      FrameWebLaunch.parseCreatedTokenOutput("vibecrafted-app: tok_single_99\n") == "tok_single_99",
      "Failed to parse single-line --create-token stdout"
    )
    try require(FrameWebLaunch.parseCreatedTokenOutput("") == nil, "Empty output must return nil")
    try require(FrameWebLaunch.parseCreatedTokenOutput("Created token successfully\n") == nil, "Header-only output must return nil")
    try require(FrameWebLaunch.parseCreatedTokenOutput("vibecrafted-app:   \n") == nil, "Blank token must return nil")

    try require(
      FrameWebLaunch.sessionURL(origin: loopback, sessionName: nil)?.absoluteString == "http://127.0.0.1:8082/",
      "Nil session URL mismatch"
    )
    try require(
      FrameWebLaunch.sessionURL(origin: loopback, sessionName: "x9bus")?.absoluteString == "http://127.0.0.1:8082/x9bus",
      "Named session URL mismatch"
    )
    try require(
      FrameWebLaunch.sessionURL(origin: loopback, sessionName: "vc-frame")?.absoluteString == "http://127.0.0.1:8082/vc-frame",
      "Hyphenated session URL mismatch"
    )
    for unsafe in ["../admin", "..", ".", "a/b", "a\\b", "foo?bar=1", "foo#frag", "  "] {
      try require(
        FrameWebLaunch.sessionURL(origin: loopback, sessionName: unsafe) == nil,
        "Unsafe session name '\(unsafe)' must be rejected"
      )
    }

    try require(FrameWebLaunch.versionProbeURL(origin: loopback)?.absoluteString == "http://127.0.0.1:8082/info/version", "versionProbeURL mismatch")
    try require(FrameWebLaunch.loginURL(origin: loopback)?.absoluteString == "http://127.0.0.1:8082/command/login", "loginURL mismatch")
    try require(FrameWebLaunch.authProbeURL(origin: loopback)?.absoluteString == "http://127.0.0.1:8082/api/fleet/status", "authProbeURL mismatch")
    try require(FrameWebLaunch.fleetURL(origin: loopback)?.absoluteString == "http://127.0.0.1:8082/fleet", "fleetURL mismatch")

    let ipv6 = URL(string: "http://[::1]:8082/")!
    try require(
      FrameWebLaunch.bind(url: ipv6) == FrameWebLaunch.Bind(host: "::1", port: 8082),
      "IPv6 loopback bind failed"
    )
    try require(
      FrameWebLaunch.sessionURL(origin: ipv6, sessionName: "x9bus")?.absoluteString == "http://[::1]:8082/x9bus",
      "IPv6 sessionURL mismatch"
    )
    try require(
      FrameWebLaunch.loginURL(origin: ipv6)?.absoluteString == "http://[::1]:8082/command/login",
      "IPv6 loginURL mismatch"
    )
  }

  static func keyboardFocusPolicyContract() throws {
    // AppKit shell shortcuts
    for digit in 1...9 {
      let target = TerminalKeyboardFocusPolicy.route(
        charactersIgnoringModifiers: String(digit),
        modifiers: [.command]
      )
      try require(target == .appShell(.switchAgent(digit)), "Cmd+\(digit) must route to switchAgent(\(digit))")
    }
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: "e", modifiers: [.command])
        == .appShell(.toggleCodeDiff),
      "Cmd+E must route to toggleCodeDiff"
    )
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: ",", modifiers: [.command])
        == .appShell(.openSettings),
      "Cmd+, must route to openSettings"
    )
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: "w", modifiers: [.command])
        == .appShell(.closeWindow),
      "Cmd+W must route to closeWindow"
    )
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: "t", modifiers: [.command])
        == .appShell(.newTab),
      "Cmd+T must route to newTab"
    )
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: "]", modifiers: [.command, .shift])
        == .appShell(.nextTab),
      "Cmd+Shift+] must route to nextTab"
    )
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: "[", modifiers: [.command, .shift])
        == .appShell(.previousTab),
      "Cmd+Shift+[ must route to previousTab"
    )

    // vc-frame Key Contract v3: Control and Option shortcuts MUST pass to terminal!
    for key in ["g", "p", "t", "n", "h", "s", "o", "c", "d", "l", "r"] {
      let target = TerminalKeyboardFocusPolicy.route(
        charactersIgnoringModifiers: key,
        modifiers: [.control]
      )
      try require(target == .terminal, "Ctrl+\(key) must pass through to terminal")
    }
    for key in ["n", "h", "j", "k", "l", "+", "-", "f"] {
      let target = TerminalKeyboardFocusPolicy.route(
        charactersIgnoringModifiers: key,
        modifiers: [.option]
      )
      try require(target == .terminal, "Option+\(key) must pass through to terminal")
    }
    // Standard terminal clipboard/text keys and extra-modifier combos stay in terminal
    for key in ["c", "v", "a", "k", "+", "-", "0"] {
      try require(
        TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: key, modifiers: [.command]) == .terminal,
        "Cmd+\(key) must pass through to terminal"
      )
    }
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: "1", modifiers: [.command, .control]) == .terminal,
      "Cmd+Ctrl+1 must not hijack terminal"
    )
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: "a", modifiers: []) == .terminal,
      "Plain key must pass to terminal"
    )
  }

  static func cookieParserContract(_ origin: URL) throws {
    let headers = [
      "Set-Cookie": "session_token=sess_live_99; HttpOnly; SameSite=Strict; Path=/; Max-Age=2419200"
    ]
    let parsed = FrameWebCookieParser.extractSessionCookie(headers: headers, for: origin)
    try require(parsed?.name == "session_token", "Expected session_token cookie")
    try require(parsed?.value == "sess_live_99", "Expected sess_live_99 value")
    try require(parsed?.isHTTPOnly == true, "Expected HttpOnly preserved")

    let foreign = FrameWebCookieParser.extractSessionCookie(
      headers: ["Set-Cookie": "session_token=bad; Domain=evil.example; Path=/"],
      for: origin
    )
    try require(foreign == nil, "Foreign domain cookie must be rejected")

    let missing = FrameWebCookieParser.extractSessionCookie(
      headers: ["Set-Cookie": "other=123; Path=/"],
      for: origin
    )
    try require(missing == nil, "Non-session_token cookie must be ignored")

    let ipv6Origin = URL(string: "http://[::1]:8082/")!
    let ipv6Parsed = FrameWebCookieParser.extractSessionCookie(headers: headers, for: ipv6Origin)
    try require(ipv6Parsed?.value == "sess_live_99", "IPv6 loopback session_token cookie must be accepted")
  }

  static func liveWebBootstrapAndPersistenceContract(_ origin: URL) async throws {
    let store = WKWebsiteDataStore.nonPersistent()
    var mintCalls = 0
    let bootstrapper = FrameWebAuthBootstrapper(
      websiteDataStore: store,
      mintToken: {
        mintCalls += 1
        return "tok_live_fixture_42"
      },
      versionProbeAttempts: 5,
      versionProbeDelay: .milliseconds(50)
    )

    let controller = FrameWebSurfaceController(
      websiteDataStore: store,
      bootstrapper: bootstrapper
    )
    try require(controller.backendKind == .frameWeb, "Expected .frameWeb backendKind")

    // Mount FrameWebDeckView inside a real NSWindow so WKWebView renders and persists.
    let window = NSWindow(
      contentRect: NSRect(x: 0, y: 0, width: 960, height: 640),
      styleMask: [.titled, .closable, .resizable],
      backing: .buffered,
      defer: false
    )
    window.isReleasedWhenClosed = false
    var receivedShortcuts: [AppShellShortcut] = []
    let hosting = NSHostingView(
      rootView: FrameWebDeckView(
        controller: controller,
        onShellShortcut: { receivedShortcuts.append($0) }
      )
    )
    window.contentView = hosting
    window.orderFront(nil)
    defer { window.close() }

    let initialWebViewID = ObjectIdentifier(controller.session.webView)

    // 1. Cold connect -> auto-mint token once, POST /command/login, inject HttpOnly cookie, load /x9bus (X-Frame-Options: DENY)
    controller.connect(origin: origin, sessionName: "x9bus")
    try await waitFor(timeout: 12) {
      if case .ready = controller.phase { return true }
      return false
    }
    try require(mintCalls == 1, "Expected exactly 1 token mint on cold bootstrap, got \(mintCalls)")
    try require(controller.activeSessionName == "x9bus", "Expected activeSessionName == x9bus")
    try require(controller.session.webView.window === window, "WKWebView must be mounted in window")

    let auth1 = try await controller.session.webView.evaluateJavaScript("document.body.dataset.auth") as? String
    let sess1 = try await controller.session.webView.evaluateJavaScript("document.body.dataset.session") as? String
    try require(auth1 == "true", "Expected authenticated document on first load, got \(String(describing: auth1))")
    try require(sess1 == "/x9bus", "Expected /x9bus document, got \(String(describing: sess1))")

    // 2. Focus another session on the SAME origin -> no new WKWebView, no new token mint, authenticated /vc-frame
    controller.focusSession("vc-frame")
    try await waitFor(timeout: 10) {
      if case .ready(let url) = controller.phase {
        return url.path == "/vc-frame"
      }
      return false
    }
    try require(
      ObjectIdentifier(controller.session.webView) == initialWebViewID,
      "Switching sessions must keep the exact same persistent WKWebView"
    )
    try require(mintCalls == 1, "Switching sessions must reuse httpCookieStore cookie without re-minting token")
    let auth2 = try await controller.session.webView.evaluateJavaScript("document.body.dataset.auth") as? String
    let sess2 = try await controller.session.webView.evaluateJavaScript("document.body.dataset.session") as? String
    try require(auth2 == "true", "Expected authenticated document after session switch")
    try require(sess2 == "/vc-frame", "Expected /vc-frame after focusSession, got \(String(describing: sess2))")

    // 3. Second controller sharing the same WKWebsiteDataStore reuses existing valid cookie (0 new mints!)
    let secondController = FrameWebSurfaceController(
      websiteDataStore: store,
      bootstrapper: bootstrapper
    )
    secondController.connect(origin: origin, sessionName: "x9bus")
    try await waitFor(timeout: 10) {
      if case .ready(let url) = secondController.phase {
        return url.path == "/x9bus"
      }
      return false
    }
    try require(mintCalls == 1, "Existing valid cookie in httpCookieStore must skip token minting (got \(mintCalls))")

    // 4. Scoped live NSEvent key routing: intercepts shell chords ONLY while terminal owns firstResponder.
    let makeKeyEvent: (String, NSEvent.ModifierFlags, Int) -> NSEvent = { chars, flags, winNum in
      NSEvent.keyEvent(
        with: .keyDown,
        location: .zero,
        modifierFlags: flags,
        timestamp: ProcessInfo.processInfo.systemUptime,
        windowNumber: winNum,
        context: nil,
        characters: chars,
        charactersIgnoringModifiers: chars,
        isARepeat: false,
        keyCode: 0
      )!
    }
    try require(
      window.makeFirstResponder(controller.session.webView),
      "Expected window to focus WKWebView"
    )
    NSApp.sendEvent(makeKeyEvent("1", [.command], window.windowNumber))
    NSApp.sendEvent(makeKeyEvent("g", [.control], window.windowNumber))
    NSApp.sendEvent(makeKeyEvent("e", [.command], window.windowNumber))
    try require(
      receivedShortcuts == [.switchAgent(1), .toggleCodeDiff],
      "Expected only shell chords while terminal focused, got \(receivedShortcuts)"
    )

    // Focus a sibling non-terminal control in another window -> shortcut monitor must NOT hijack it.
    let otherWindow = NSWindow(
      contentRect: NSRect(x: 40, y: 40, width: 320, height: 120),
      styleMask: [.titled, .closable],
      backing: .buffered,
      defer: false
    )
    otherWindow.isReleasedWhenClosed = false
    let otherField = NSTextField(frame: NSRect(x: 10, y: 10, width: 200, height: 24))
    otherWindow.contentView?.addSubview(otherField)
    otherWindow.orderFront(nil)
    defer { otherWindow.close() }
    _ = otherWindow.makeFirstResponder(otherField)
    NSApp.sendEvent(makeKeyEvent("2", [.command], otherWindow.windowNumber))
    try require(
      receivedShortcuts == [.switchAgent(1), .toggleCodeDiff],
      "Shortcut monitor must not intercept events from other windows, got \(receivedShortcuts)"
    )

    // 5. Invalid token fails cleanly and NEVER leaks secret token text into phase reason
    let badStore = WKWebsiteDataStore.nonPersistent()
    let secretToken = "tok_secret_must_never_leak_777"
    let badBootstrapper = FrameWebAuthBootstrapper(
      websiteDataStore: badStore,
      mintToken: { secretToken },
      versionProbeAttempts: 2,
      versionProbeDelay: .milliseconds(25)
    )
    let badController = FrameWebSurfaceController(
      websiteDataStore: badStore,
      bootstrapper: badBootstrapper
    )
    badController.connect(origin: origin, sessionName: "x9bus")
    try await waitFor(timeout: 10) {
      if case .failed = badController.phase { return true }
      return false
    }
    if case .failed(let reason) = badController.phase {
      try require(!reason.isEmpty, "Failure reason must be non-empty")
      try require(!reason.contains(secretToken), "Failure reason must never leak raw auth token")
    }
  }

  static func defaultTokenMinterContract(mockBinary: URL, failingBinary: URL) async throws {
    let minter = FrameWebAuthBootstrapper.defaultTokenMinter(
      frameBinary: mockBinary,
      environment: ProcessInfo.processInfo.environment
    )
    let token = try await minter()
    try require(token == "tok_live_fixture_42", "defaultTokenMinter returned unexpected token: \(token)")

    let failingMinter = FrameWebAuthBootstrapper.defaultTokenMinter(
      frameBinary: failingBinary,
      environment: ProcessInfo.processInfo.environment
    )
    var failedAsExpected = false
    do {
      _ = try await failingMinter()
    } catch {
      failedAsExpected = true
    }
    try require(failedAsExpected, "failing defaultTokenMinter must throw")
  }

  static func main() async throws {
    _ = NSApplication.shared
    let origin = URL(string: CommandLine.arguments[1])!
    let mockBinary = URL(fileURLWithPath: CommandLine.arguments[2])
    let failingBinary = URL(fileURLWithPath: CommandLine.arguments[3])
    try require(
      origin.scheme == "http" && origin.host == "127.0.0.1" && origin.port != nil,
      "Fixture origin must be loopback HTTP"
    )
    try launchHelpersContract()
    try keyboardFocusPolicyContract()
    try cookieParserContract(origin)
    try await defaultTokenMinterContract(mockBinary: mockBinary, failingBinary: failingBinary)
    try await liveWebBootstrapAndPersistenceContract(origin)
    print("TerminalSurfaceTests passed")
  }
}
