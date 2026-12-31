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
    try require(
      FrameWebLaunch.revokeTokenArguments(tokenName: "vibecrafted-app-abc123")
        == ["web", "--revoke-token", "vibecrafted-app-abc123"],
      "Unexpected revokeTokenArguments"
    )
    try require(
      FrameWebLaunch.listTokensArguments() == ["web", "--list-tokens"],
      "Unexpected listTokensArguments"
    )

    let uniqueA = FrameWebLaunch.makeUniqueTokenName()
    let uniqueB = FrameWebLaunch.makeUniqueTokenName()
    try require(uniqueA != uniqueB, "makeUniqueTokenName must produce distinct names")
    try require(FrameWebLaunch.isManagedTokenName(uniqueA), "Unique token name must be managed")
    try require(FrameWebLaunch.isManagedTokenName(FrameWebLaunch.defaultTokenName), "Legacy default token name must be managed")
    try require(!FrameWebLaunch.isManagedTokenName("private-browser"), "Unrelated user token must not be managed")

    // Dedicated persistent WKWebsiteDataStore identifier
    let storeID = FrameWebLaunch.frameWebsiteDataStoreIdentifier
    let dedicatedA = FrameWebAuthBootstrapper.persistentWebsiteDataStore()
    let dedicatedB = FrameWebAuthBootstrapper.persistentWebsiteDataStore()
    try require(dedicatedA !== WKWebsiteDataStore.default(), "Frame store must never be WKWebsiteDataStore.default()")
    try require(dedicatedA.isPersistent, "Dedicated Frame store must be persistent")
    try require(dedicatedA.identifier == storeID, "Dedicated Frame store identifier mismatch")
    try require(dedicatedB.identifier == storeID, "Dedicated Frame store identifier must be deterministic")

    // Per-app-copy managed token prefix + bidirectional isolation
    try require(
      FrameWebLaunch.managedTokenPrefix(forBundleIdentifier: nil) == "vibecrafted-app",
      "Nil bundle ID must use stable prefix"
    )
    try require(
      FrameWebLaunch.managedTokenPrefix(forBundleIdentifier: "io.vetcoders.vibecrafted") == "vibecrafted-app",
      "Stable bundle ID must use vibecrafted-app prefix"
    )
    try require(
      FrameWebLaunch.managedTokenPrefix(forBundleIdentifier: "io.vetcoders.vibecrafted.dev") == "vibecrafted-app-dev",
      "Dev bundle ID must use vibecrafted-app-dev prefix"
    )
    try require(
      FrameWebLaunch.managedTokenPrefix(forBundleIdentifier: "io.vetcoders.vibecrafted.nightly")
        == "vibecrafted-app-nightly",
      "Nightly bundle ID must use vibecrafted-app-nightly prefix"
    )
    let devToken = FrameWebLaunch.makeUniqueTokenName(prefix: "vibecrafted-app-dev")
    let nightlyToken = FrameWebLaunch.makeUniqueTokenName(prefix: "vibecrafted-app-nightly")
    try require(
      FrameWebLaunch.isManagedTokenName(devToken, prefix: "vibecrafted-app-dev"),
      "Dev token must match dev prefix"
    )
    try require(
      !FrameWebLaunch.isManagedTokenName(devToken, prefix: "vibecrafted-app"),
      "Stable prefix must NEVER match Dev token (would revoke Dev session!)"
    )
    try require(
      !FrameWebLaunch.isManagedTokenName(nightlyToken, prefix: "vibecrafted-app"),
      "Stable prefix must NEVER match Nightly token"
    )
    try require(
      !FrameWebLaunch.isManagedTokenName(uniqueA, prefix: "vibecrafted-app-dev"),
      "Dev prefix must NEVER match Stable token (would revoke Stable session!)"
    )
    try require(
      !FrameWebLaunch.isManagedTokenName("vibecrafted-app", prefix: "vibecrafted-app-dev"),
      "Dev prefix must NEVER match legacy Stable default token"
    )

    let listed = FrameWebLaunch.parseListedTokenNames(
      "vibecrafted-app-aaa111: created at 2026-12-30 10:00:00\n"
        + "private-browser: created at 2026-12-30 09:00:00 [READ-ONLY]\n"
    )
    try require(
      listed == ["vibecrafted-app-aaa111", "private-browser"],
      "Unexpected parseListedTokenNames result: \(listed)"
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

    // Bare `/` causes vc-frame web to spawn random animal sessions; sessionURL must require a session name.
    try require(
      FrameWebLaunch.sessionURL(origin: loopback, sessionName: nil) == nil,
      "Nil sessionName must be rejected so vc-frame web never spawns random sessions at '/'"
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
    try require(FrameWebLaunch.versionArguments() == ["--version"], "versionArguments mismatch")
    try require(
      FrameWebLaunch.parseBinaryVersion("vc-frame 4.7.0+gaa409839\n") == "4.7.0+gaa409839",
      "parseBinaryVersion failed on real vc-frame --version output"
    )
    try require(
      FrameWebLaunch.parseBinaryVersion("vc-frame 4.7.0\n") == "4.7.0",
      "parseBinaryVersion failed on plain semver output"
    )
    for badVersion in ["", "nginx 1.25.0\n", "vc-frame\n", "vc-frame 4.7.0 extra\n", "<html>4.7.0</html>"] {
      try require(
        FrameWebLaunch.parseBinaryVersion(badVersion) == nil,
        "parseBinaryVersion must reject '\(badVersion)'"
      )
    }
    try require(
      FrameWebLaunch.matchesVersionResponse("4.7.0\n", expectedBinaryVersion: "4.7.0+gaa409839"),
      "Real vc-frame web /info/version (core semver) must match binary version with +build suffix"
    )
    try require(
      FrameWebLaunch.matchesVersionResponse("4.7.0+fixture", expectedBinaryVersion: "4.7.0+fixture"),
      "Exact binary version match must succeed"
    )
    for mismatched in [
      "", "4.6.0", "9.9.9", "4.7.0+other", "<!doctype html><html>dev</html>",
      #"{"version":"4.7.0"}"#, "4.7.0\nextra", "ok",
    ] {
      try require(
        !FrameWebLaunch.matchesVersionResponse(mismatched, expectedBinaryVersion: "4.7.0+gaa409839"),
        "matchesVersionResponse must reject '\(mismatched)'"
      )
    }
    try require(
      !FrameWebLaunch.matchesVersionResponse("4.7.0+other", expectedBinaryVersion: "4.7.0"),
      "Plain binary version must not accept arbitrary +build metadata"
    )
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
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: "s", modifiers: [.command, .control])
        == .appShell(.toggleSidebar),
      "Ctrl+Cmd+S must route to toggleSidebar to match AppDelegate"
    )
    try require(
      TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: "\\", modifiers: [.command])
        == .appShell(.toggleSidebar),
      "Cmd+\\ must route to toggleSidebar"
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

    // Comma-joined multi Set-Cookie: foreign Domain on unrelated cookie must NOT reject our session_token.
    let multiWithForeignOther = FrameWebCookieParser.extractSessionCookie(
      headers: [
        "Set-Cookie": "other=1; Domain=other.example; Path=/, session_token=sess_live_99; HttpOnly; Path=/"
      ],
      for: origin
    )
    try require(
      multiWithForeignOther?.value == "sess_live_99",
      "Foreign Domain on unrelated Set-Cookie entry must not reject session_token"
    )

    let multiWithForeignSession = FrameWebCookieParser.extractSessionCookie(
      headers: [
        "Set-Cookie": "session_token=bad; Domain=evil.example; Path=/, other=1; Path=/"
      ],
      for: origin
    )
    try require(
      multiWithForeignSession == nil,
      "Foreign Domain on session_token in multi Set-Cookie must still be rejected"
    )

    // Comma inside Expires= attribute must not break cookie splitting.
    let withExpiresComma = FrameWebCookieParser.extractSessionCookie(
      headers: [
        "Set-Cookie": "session_token=sess_live_99; Expires=Wed, 30 Dec 2099 12:00:00 GMT; HttpOnly; Path=/"
      ],
      for: origin
    )
    try require(
      withExpiresComma?.value == "sess_live_99",
      "Expires attribute containing comma must parse cleanly"
    )
  }

  static func liveWebBootstrapAndPersistenceContract(_ origin: URL) async throws {
    let store = WKWebsiteDataStore.nonPersistent()
    var mintCalls = 0
    var revokedNames: [String] = []
    let bootstrapper = FrameWebAuthBootstrapper(
      websiteDataStore: store,
      expectedVersion: { "4.7.0+gfixture" },
      mintToken: {
        mintCalls += 1
        return FrameWebMintedToken(name: FrameWebLaunch.makeUniqueTokenName(), secret: "tok_live_fixture_42")
      },
      cleanupPriorTokens: { keeping in
        revokedNames.append("kept:\(keeping)")
      },
      revokeToken: { name in
        revokedNames.append("revoked:\(name)")
      },
      versionProbeAttempts: 5,
      versionProbeDelay: .milliseconds(50)
    )

    // 0. Non-loopback origin MUST be refused before minting or transmitting any local token.
    for remote in ["http://example.com:8082/", "https://10.0.0.5:8082/"] {
      let remoteResult = await bootstrapper.bootstrap(origin: URL(string: remote)!)
      if case .serviceUnreachable = remoteResult {
        // expected
      } else {
        throw Failure(message: "Non-loopback origin \(remote) must fail before auth, got \(remoteResult)")
      }
    }
    try require(mintCalls == 0, "Non-loopback origin must never invoke mintToken (got \(mintCalls))")

    let controller = FrameWebSurfaceController(
      websiteDataStore: store,
      bootstrapper: bootstrapper
    )
    try require(controller.backendKind == .frameWeb, "Expected .frameWeb backendKind")
    // Live UAT fix: Frame WKWebView disables opaque white drawsBackground to prevent
    // white bottom strip under integer-row xterm.js, while console sessions keep drawsBackground == true.
    try require(
      (controller.session.webView.value(forKey: "drawsBackground") as? Bool) == false,
      "FrameWebSurfaceController WKWebView must set drawsBackground = false"
    )
    let consoleSession = WebConsoleSession(role: .console, websiteDataStore: .nonPersistent())
    try require(
      (consoleSession.webView.value(forKey: "drawsBackground") as? Bool) == true,
      "Console WebConsoleSession must preserve drawsBackground = true"
    )

    // 0b. Connecting with sessionName == nil records currentOrigin and stays .idle
    //     without minting a token or loading bare '/' (which spawns random sessions).
    controller.connect(origin: origin, sessionName: nil)
    try require(controller.phase == .idle, "Nil sessionName must stay .idle, got \(controller.phase)")
    try require(controller.currentOrigin == origin, "Nil sessionName must still record currentOrigin")
    try require(controller.activeSessionName == nil, "Nil sessionName must clear activeSessionName")
    try require(controller.session.webView.url == nil, "Nil sessionName must never navigate WKWebView to '/'")
    try require(mintCalls == 0, "Nil sessionName must never mint a token (got \(mintCalls))")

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
    try require(
      revokedNames.count == 1 && revokedNames[0].hasPrefix("kept:vibecrafted-app-"),
      "Expected cleanupPriorTokens invoked once with kept token name, got \(revokedNames)"
    )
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

    // 5. Invalid token fails cleanly, revokes orphan token, and NEVER leaks secret token text into phase reason
    let badStore = WKWebsiteDataStore.nonPersistent()
    let secretToken = "tok_secret_must_never_leak_777"
    var orphanRevoked: [String] = []
    let badBootstrapper = FrameWebAuthBootstrapper(
      websiteDataStore: badStore,
      expectedVersion: { "4.7.0+gfixture" },
      mintToken: { FrameWebMintedToken(name: "vibecrafted-app-orphan", secret: secretToken) },
      revokeToken: { orphanRevoked.append($0) },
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
    try require(
      orphanRevoked == ["vibecrafted-app-orphan"],
      "Failed login must revoke newly minted orphan token, got \(orphanRevoked)"
    )

    // 6. Default controller uses dedicated persistent store (never WKWebsiteDataStore.default()).
    let defaultStoreBoot = FrameWebAuthBootstrapper(
      expectedVersion: { "4.7.0+gfixture" },
      mintToken: { FrameWebMintedToken(name: FrameWebLaunch.makeUniqueTokenName(), secret: "tok_live_fixture_42") }
    )
    let defaultStoreController = FrameWebSurfaceController(bootstrapper: defaultStoreBoot)
    try require(
      defaultStoreController.session.websiteDataStore !== WKWebsiteDataStore.default(),
      "Default FrameWebSurfaceController must never share WKWebsiteDataStore.default()"
    )
    try require(
      defaultStoreController.session.websiteDataStore.identifier == FrameWebLaunch.frameWebsiteDataStoreIdentifier,
      "Default FrameWebSurfaceController must use FrameWebLaunch.frameWebsiteDataStoreIdentifier"
    )

    // 7. Retry recovery returns keyboard firstResponder to WKWebView.
    let retryStore = WKWebsiteDataStore.nonPersistent()
    var retryAttempt = 0
    let retryBootstrapper = FrameWebAuthBootstrapper(
      websiteDataStore: retryStore,
      expectedVersion: { "4.7.0+gfixture" },
      mintToken: {
        retryAttempt += 1
        if retryAttempt == 1 {
          return FrameWebMintedToken(name: FrameWebLaunch.makeUniqueTokenName(), secret: "tok_bad_first_attempt")
        }
        return FrameWebMintedToken(name: FrameWebLaunch.makeUniqueTokenName(), secret: "tok_live_fixture_42")
      },
      versionProbeAttempts: 5,
      versionProbeDelay: .milliseconds(25)
    )
    let retryController = FrameWebSurfaceController(
      websiteDataStore: retryStore,
      bootstrapper: retryBootstrapper
    )
    let retryWindow = NSWindow(
      contentRect: NSRect(x: 60, y: 60, width: 640, height: 420),
      styleMask: [.titled, .closable, .resizable],
      backing: .buffered,
      defer: false
    )
    retryWindow.isReleasedWhenClosed = false
    let splitContainer = NSView(frame: NSRect(x: 0, y: 0, width: 640, height: 420))
    let siblingField = NSTextField(frame: NSRect(x: 10, y: 380, width: 200, height: 24))
    let retryHosting = NSHostingView(
      rootView: FrameWebDeckView(
        controller: retryController,
        onShellShortcut: { _ in }
      )
    )
    retryHosting.frame = NSRect(x: 0, y: 0, width: 640, height: 370)
    splitContainer.addSubview(siblingField)
    splitContainer.addSubview(retryHosting)
    retryWindow.contentView = splitContainer
    retryWindow.orderFront(nil)
    defer { retryWindow.close() }

    retryController.connect(origin: origin, sessionName: "x9bus")
    try await waitFor(timeout: 10) {
      if case .failed = retryController.phase { return true }
      return false
    }
    try require(retryWindow.makeFirstResponder(siblingField), "Expected sibling field to hold focus before Retry")
    retryController.reconnect()
    try await waitFor(timeout: 10) {
      if case .ready = retryController.phase { return true }
      return false
    }
    let recoveredResponder = retryWindow.firstResponder as? NSView
    try require(
      recoveredResponder === retryController.session.webView
        || (recoveredResponder?.isDescendant(of: retryController.session.webView) ?? false),
      "Retry recovery to .ready must return keyboard focus to WKWebView, got \(String(describing: retryWindow.firstResponder))"
    )

    // 8. Invalid sessionName on initial connect records currentOrigin without ever loading '/',
    //    reconnect() with nil activeSessionName stays .idle, and focusSession(_:) recovers cleanly.
    let invalidFirstStore = WKWebsiteDataStore.nonPersistent()
    let invalidFirstBoot = FrameWebAuthBootstrapper(
      websiteDataStore: invalidFirstStore,
      expectedVersion: { "4.7.0+gfixture" },
      mintToken: { FrameWebMintedToken(name: FrameWebLaunch.makeUniqueTokenName(), secret: "tok_live_fixture_42") },
      versionProbeAttempts: 5,
      versionProbeDelay: .milliseconds(25)
    )
    let invalidFirstController = FrameWebSurfaceController(
      websiteDataStore: invalidFirstStore,
      bootstrapper: invalidFirstBoot
    )
    invalidFirstController.connect(origin: origin, sessionName: "../bad")
    if case .failed = invalidFirstController.phase {
      // expected
    } else {
      throw Failure(message: "Invalid initial sessionName must enter .failed phase")
    }
    try require(
      invalidFirstController.currentOrigin == origin,
      "Invalid initial sessionName must still record currentOrigin so recovery works"
    )
    try require(invalidFirstController.activeSessionName == nil, "Invalid sessionName must clear activeSessionName")
    invalidFirstController.reconnect()
    try require(
      invalidFirstController.phase == .idle && invalidFirstController.session.webView.url == nil,
      "reconnect() without an activeSessionName must stay .idle and never navigate to '/'"
    )
    invalidFirstController.focusSession("x9bus")
    try await waitFor(timeout: 10) {
      if case .ready(let url) = invalidFirstController.phase {
        return url.path == "/x9bus"
      }
      return false
    }

    // 9. Cancelled bootstrap task must not run cleanupPriorTokens.
    let cancelStore = WKWebsiteDataStore.nonPersistent()
    var cleanupCalledAfterCancel = false
    let cancelBoot = FrameWebAuthBootstrapper(
      websiteDataStore: cancelStore,
      expectedVersion: { "4.7.0+gfixture" },
      mintToken: { FrameWebMintedToken(name: FrameWebLaunch.makeUniqueTokenName(), secret: "tok_live_fixture_42") },
      cleanupPriorTokens: { _ in cleanupCalledAfterCancel = true },
      versionProbeAttempts: 5,
      versionProbeDelay: .milliseconds(25)
    )
    let cancelledTask = Task { @MainActor in
      withUnsafeCurrentTask { $0?.cancel() }
      return await cancelBoot.bootstrap(origin: origin)
    }
    _ = await cancelledTask.value
    try require(!cleanupCalledAfterCancel, "Cancelled bootstrap task must never invoke cleanupPriorTokens")
  }

  static func foreignServerVersionRejectionContract(
    foreignOrigin: URL, wrongVersionOrigin: URL, failingBinary: URL
  ) async throws {
    // Seed a valid-looking session_token cookie for BOTH foreign origins so a bug in
    // version verification would leak the cookie to /api/fleet/status!
    for target in [foreignOrigin, wrongVersionOrigin] {
      let store = WKWebsiteDataStore.nonPersistent()
      if let cookie = FrameWebCookieParser.extractSessionCookie(
        headers: ["Set-Cookie": "session_token=sess_secret_must_not_leak; HttpOnly; Path=/"],
        for: target
      ) {
        await store.httpCookieStore.setCookie(cookie)
      }
      var mintCalls = 0
      let boot = FrameWebAuthBootstrapper(
        websiteDataStore: store,
        expectedVersion: { "4.7.0+gfixture" },
        mintToken: {
          mintCalls += 1
          return FrameWebMintedToken(name: FrameWebLaunch.makeUniqueTokenName(), secret: "tok_must_not_leak")
        },
        versionProbeAttempts: 3,
        versionProbeDelay: .milliseconds(25)
      )
      let res = await boot.bootstrap(origin: target)
      if case .serviceUnreachable = res {
        // expected
      } else {
        throw Failure(message: "Foreign/mismatched server \(target) must fail closed, got \(res)")
      }
      try require(mintCalls == 0, "Foreign/mismatched server \(target) must NEVER mint a token (got \(mintCalls))")
    }

    // If local vc-frame --version itself fails, bootstrap MUST fail closed without sending cookie or token.
    let failingVersion = FrameWebAuthBootstrapper.defaultExpectedVersion(
      frameBinary: failingBinary,
      environment: ProcessInfo.processInfo.environment
    )
    try require(await failingVersion() == nil, "Failing binary --version must return nil")
    var failVerMints = 0
    let failVerBoot = FrameWebAuthBootstrapper(
      websiteDataStore: .nonPersistent(),
      expectedVersion: failingVersion,
      mintToken: {
        failVerMints += 1
        return FrameWebMintedToken(name: "should-not-mint", secret: "tok_must_not_leak")
      },
      versionProbeAttempts: 2,
      versionProbeDelay: .milliseconds(25)
    )
    let failRes = await failVerBoot.bootstrap(origin: foreignOrigin)
    if case .serviceUnreachable = failRes {
      // expected
    } else {
      throw Failure(message: "Unavailable local binary version must fail closed, got \(failRes)")
    }
    try require(failVerMints == 0, "Unavailable local binary version must never mint a token")
  }

  static func defaultTokenMinterAndLifecycleContract(
    origin: URL, mockBinary: URL, failingBinary: URL
  ) async throws {
    let env = ProcessInfo.processInfo.environment
    let stableLifecycle = FrameWebAuthBootstrapper.defaultTokenLifecycle(
      frameBinary: mockBinary,
      environment: env,
      tokenPrefix: FrameWebLaunch.managedTokenPrefix(forBundleIdentifier: "io.vetcoders.vibecrafted")
    )

    // First cold bootstrap with unique-enforcing mock vc-frame:
    // revokes legacy "vibecrafted-app", keeps newly minted unique token + preserves "private-browser" + dev token.
    let store1 = WKWebsiteDataStore.nonPersistent()
    let boot1 = FrameWebAuthBootstrapper(
      websiteDataStore: store1,
      expectedVersion: stableLifecycle.expectedVersion,
      mintToken: stableLifecycle.mintToken,
      cleanupPriorTokens: stableLifecycle.cleanupPriorTokens,
      revokeToken: stableLifecycle.revokeToken,
      versionProbeAttempts: 5,
      versionProbeDelay: .milliseconds(25)
    )
    let r1 = await boot1.bootstrap(origin: origin)
    try require(r1 == .authenticated(cookieName: "session_token"), "Cycle 1 real-CLI bootstrap failed: \(r1)")

    // Second cold bootstrap (fresh data store simulating cookie expiry 4 weeks later):
    // MUST succeed with a NEW unique token name (never DuplicateName exit 2) and revoke cycle 1's token!
    let store2 = WKWebsiteDataStore.nonPersistent()
    let boot2 = FrameWebAuthBootstrapper(
      websiteDataStore: store2,
      expectedVersion: stableLifecycle.expectedVersion,
      mintToken: stableLifecycle.mintToken,
      cleanupPriorTokens: stableLifecycle.cleanupPriorTokens,
      revokeToken: stableLifecycle.revokeToken,
      versionProbeAttempts: 5,
      versionProbeDelay: .milliseconds(25)
    )
    let r2 = await boot2.bootstrap(origin: origin)
    try require(r2 == .authenticated(cookieName: "session_token"), "Cycle 2 re-login after cookie expiry failed: \(r2)")

    // Dev copy bootstrap MUST only revoke prior Dev tokens and NEVER revoke Stable's live token!
    let devLifecycle = FrameWebAuthBootstrapper.defaultTokenLifecycle(
      frameBinary: mockBinary,
      environment: env,
      tokenPrefix: FrameWebLaunch.managedTokenPrefix(forBundleIdentifier: "io.vetcoders.vibecrafted.dev")
    )
    let devStore = WKWebsiteDataStore.nonPersistent()
    let devBoot = FrameWebAuthBootstrapper(
      websiteDataStore: devStore,
      expectedVersion: devLifecycle.expectedVersion,
      mintToken: devLifecycle.mintToken,
      cleanupPriorTokens: devLifecycle.cleanupPriorTokens,
      revokeToken: devLifecycle.revokeToken,
      versionProbeAttempts: 5,
      versionProbeDelay: .milliseconds(25)
    )
    let rDev = await devBoot.bootstrap(origin: origin)
    try require(rDev == .authenticated(cookieName: "session_token"), "Dev copy real-CLI bootstrap failed: \(rDev)")

    let failingMinter = FrameWebAuthBootstrapper.defaultTokenMinter(
      frameBinary: failingBinary,
      environment: env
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
    let foreignOrigin = URL(string: CommandLine.arguments[4])!
    let wrongVersionOrigin = URL(string: CommandLine.arguments[5])!
    try require(
      origin.scheme == "http" && origin.host == "127.0.0.1" && origin.port != nil,
      "Fixture origin must be loopback HTTP"
    )
    try launchHelpersContract()
    try keyboardFocusPolicyContract()
    try cookieParserContract(origin)
    try await foreignServerVersionRejectionContract(
      foreignOrigin: foreignOrigin,
      wrongVersionOrigin: wrongVersionOrigin,
      failingBinary: failingBinary
    )
    try await defaultTokenMinterAndLifecycleContract(
      origin: origin, mockBinary: mockBinary, failingBinary: failingBinary
    )
    try await liveWebBootstrapAndPersistenceContract(origin)
    print("TerminalSurfaceTests passed")
  }
}
