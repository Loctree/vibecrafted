import AppKit
import Foundation
import Observation
import SwiftUI
import WebKit

/// Executable PR 3 contract harness for `CockpitRosterContract`,
/// `SingleFocusRosterRail`, `X9BusDockModel`, `X9BusDockView`, and
/// `CommandDeckShell` 70/30 cockpit layout wiring.
@MainActor
@Observable
final class StubRosterProvider: CockpitRosterProviding {
  var rooms: [CockpitRoom]
  var selectedRoomSlug: String
  var allAgents: [CockpitRosterAgent]
  var selectedAgentID: String?
  var selectedFrameSessionName: String?
  var frameSessions: [String]
  @ObservationIgnored var onFocusFrameSession: (@MainActor (String) -> Void)?

  var agents: [CockpitRosterAgent] {
    allAgents.filter { $0.roomSlug == selectedRoomSlug }.sorted { $0.channel < $1.channel }
  }

  var selectedAgent: CockpitRosterAgent? {
    guard let selectedAgentID else { return nil }
    return allAgents.first { $0.id == selectedAgentID }
  }

  init(rooms: [CockpitRoom], agents: [CockpitRosterAgent], frameSessions: [String]) {
    self.rooms = rooms
    self.selectedRoomSlug = rooms.first?.slug ?? "local"
    self.allAgents = agents
    self.selectedAgentID = agents.first?.id
    self.frameSessions = frameSessions
  }

  func selectRoom(_ slug: String) {
    selectedRoomSlug = slug
    selectedFrameSessionName = nil
    if let first = agents.first {
      selectAgent(id: first.id)
    } else {
      selectedAgentID = nil
    }
  }

  func selectAgent(channel: Int) {
    guard let match = agents.first(where: { $0.channel == channel }) else { return }
    selectAgent(id: match.id)
  }

  func selectAgent(id: String) {
    guard let match = allAgents.first(where: { $0.id == id }) else { return }
    selectedRoomSlug = match.roomSlug
    selectedAgentID = match.id
    selectedFrameSessionName = nil
    if let frameSession = match.frameSessionName {
      onFocusFrameSession?(frameSession)
    }
  }

  func selectFrameSession(_ name: String) {
    selectedAgentID = nil
    selectedFrameSessionName = name
    onFocusFrameSession?(name)
  }

  func refresh() {}
}

@main
@MainActor
struct CockpitLayoutAndX9BusDockTests {
  struct Failure: Error { let message: String }

  static func require(_ value: Bool, _ message: String, line: UInt = #line) throws {
    if !value { throw Failure(message: "Line \(line): \(message)") }
  }

  static func waitFor(timeout: TimeInterval = 5, line: UInt = #line, _ condition: () -> Bool) async throws {
    let deadline = Date().addingTimeInterval(timeout)
    while !condition() {
      if Date() > deadline {
        throw Failure(message: "Timed out waiting for condition at line \(line)")
      }
      try await Task.sleep(for: .milliseconds(25))
    }
  }

  static func commandBuilderAndValidationContract(ch6Bus: URL, bridgeHome: URL) throws {
    let validLocal = CockpitRosterAgent(
      roomSlug: "local",
      channel: 6,
      displayName: "Beta",
      audience: "beta",
      provider: "agy",
      providerSessionID: "sess-beta-6",
      leaseID: "66666666666666666666666666666666",
      busPath: ch6Bus,
      frameSessionName: "vibecrafted",
      isActive: true,
      hasUnread: false
    )
    let sampleID = X9BusCommandBuilder.makeMessageID()
    let sampleID2 = X9BusCommandBuilder.makeMessageID()
    try require(X9BusCommandBuilder.isValidMessageID(sampleID),
      "makeMessageID must return 24 lowercase hex chars, got \(sampleID)")
    try require(sampleID != sampleID2, "makeMessageID must produce distinct IDs")
    try require(!X9BusCommandBuilder.isValidMessageID("short"), "Short message ID must be rejected")
    try require(!X9BusCommandBuilder.isValidMessageID("ABCDEF0123456789ABCDEF01"), "Uppercase hex ID must be rejected")

    let localArgs = X9BusCommandBuilder.sendTextArguments(
      for: validLocal, messageID: sampleID, bridgeHome: bridgeHome
    )
    try require(localArgs != nil, "Valid local agent must produce --send-text arguments")
    try require(
      localArgs == [
        "--send-text", "--channel", "6",
        "--provider", "agy",
        "--session", "sess-beta-6",
        "--lease", "66666666666666666666666666666666",
        "--bus", ch6Bus.path,
        "--message-id", sampleID,
        "--bridge-home", bridgeHome.path,
        "--hold-seconds", "0",
      ],
      "Unexpected local --send-text argv: \(String(describing: localArgs))"
    )
    try require(
      X9BusCommandBuilder.sendTextArguments(for: validLocal, messageID: "not-valid-hex", bridgeHome: bridgeHome) == nil,
      "Malformed messageID must fail closed"
    )

    // Receipt verification MUST compare returned message_id against the sent messageID.
    let matchingReceipt = Data("{\"kind\":\"message_published\",\"message_id\":\"\(sampleID)\"}\n".utf8)
    let mismatchedReceipt = Data("{\"kind\":\"message_published\",\"message_id\":\"\(sampleID2)\"}\n".utf8)
    let missingIDReceipt = Data("{\"kind\":\"message_published\"}\n".utf8)
    try require(
      X9BusCommandBuilder.parsePublishedReceipt(matchingReceipt, expectedMessageID: sampleID) == sampleID,
      "Matching receipt message_id must confirm publication"
    )
    try require(
      X9BusCommandBuilder.parsePublishedReceipt(mismatchedReceipt, expectedMessageID: sampleID) == nil,
      "Mismatched receipt message_id must be rejected"
    )
    try require(
      X9BusCommandBuilder.parsePublishedReceipt(missingIDReceipt, expectedMessageID: sampleID) == nil,
      "Receipt missing message_id must be rejected when expectedMessageID is provided"
    )

    // Non-local room uses --room <slug> and MUST NOT combine --room with --bridge-home.
    let validRoom = CockpitRosterAgent(
      roomSlug: "others",
      channel: 4,
      displayName: "Claude",
      audience: "claude",
      provider: "remote-claude",
      providerSessionID: "sess-room-4",
      leaseID: "44444444444444444444444444444444",
      busPath: ch6Bus,
      frameSessionName: "others",
      isActive: true,
      hasUnread: false
    )
    let roomArgs = X9BusCommandBuilder.sendTextArguments(
      for: validRoom, messageID: sampleID, bridgeHome: bridgeHome
    )
    try require(roomArgs?.contains("--room") == true && roomArgs?.contains("others") == true,
      "Project room agent must pass --room <slug>: \(String(describing: roomArgs))")
    try require(roomArgs?.contains("--bridge-home") != true,
      "Project room agent must never combine --room with --bridge-home: \(String(describing: roomArgs))")

    // Fail-closed validation: missing/inactive/malformed lease, invalid channel, or missing busPath -> nil.
    let missingLease = CockpitRosterAgent(
      roomSlug: "local", channel: 6, displayName: "Beta", audience: "beta",
      provider: "agy", providerSessionID: "sess-beta-6", leaseID: nil,
      busPath: ch6Bus, frameSessionName: nil, isActive: false, hasUnread: false
    )
    try require(X9BusCommandBuilder.sendTextArguments(for: missingLease, messageID: sampleID) == nil,
      "Unleased agent must fail closed")

    let inactiveWithStaleLease = CockpitRosterAgent(
      roomSlug: "local", channel: 6, displayName: "Beta", audience: "beta",
      provider: "agy", providerSessionID: "sess-beta-6",
      leaseID: "66666666666666666666666666666666",
      busPath: ch6Bus, frameSessionName: nil, isActive: false, hasUnread: false
    )
    try require(X9BusCommandBuilder.sendTextArguments(for: inactiveWithStaleLease, messageID: sampleID) == nil,
      "Inactive agent with stale 32-hex lease ID must fail closed")

    let badLease = CockpitRosterAgent(
      roomSlug: "local", channel: 6, displayName: "Beta", audience: "beta",
      provider: "agy", providerSessionID: "sess-beta-6", leaseID: "not-32-hex!",
      busPath: ch6Bus, frameSessionName: nil, isActive: true, hasUnread: false
    )
    try require(X9BusCommandBuilder.sendTextArguments(for: badLease, messageID: sampleID) == nil,
      "Malformed lease ID must fail closed")

    let badChannel = CockpitRosterAgent(
      roomSlug: "local", channel: 12, displayName: "Bad", audience: "bad",
      provider: "agy", providerSessionID: "sess", leaseID: "66666666666666666666666666666666",
      busPath: ch6Bus, frameSessionName: nil, isActive: true, hasUnread: false
    )
    try require(X9BusCommandBuilder.sendTextArguments(for: badChannel, messageID: sampleID) == nil,
      "Out-of-range channel must fail closed")

    // Receipt parsing.
    let okReceipt = Data(#"{"kind":"message_published","message_id":"a1b2c3d4e5f60718293a4b5c"}"#.utf8)
    try require(X9BusCommandBuilder.parsePublishedReceipt(okReceipt) == "a1b2c3d4e5f60718293a4b5c",
      "Valid message_published receipt did not parse")
    let badReceipt = Data(#"{"kind":"error","reason":"refused"}"#.utf8)
    try require(X9BusCommandBuilder.parsePublishedReceipt(badReceipt) == nil,
      "Non-published receipt must return nil")
  }

  static func dockReadAndSendContract(
    bridgeHome: URL, ch4Bus: URL, ch6Bus: URL, mockX9Bus: URL
  ) async throws {
    let alpha = CockpitRosterAgent(
      roomSlug: "local", channel: 4, displayName: "Alpha", audience: "alpha",
      provider: "agy", providerSessionID: "sess-alpha-4",
      leaseID: "44444444444444444444444444444444", busPath: ch4Bus,
      frameSessionName: "x9bus", isActive: true, hasUnread: false
    )
    let beta = CockpitRosterAgent(
      roomSlug: "local", channel: 6, displayName: "Beta", audience: "beta",
      provider: "agy", providerSessionID: "sess-beta-6",
      leaseID: "66666666666666666666666666666666", busPath: ch6Bus,
      frameSessionName: "vibecrafted", isActive: true, hasUnread: true
    )

    let dock = X9BusDockModel(x9busExecutable: mockX9Bus, bridgeHome: bridgeHome)
    var customEnv = ProcessInfo.processInfo.environment
    customEnv["VC_DOCK_ENV_MARKER"] = "canonical-env-ok"
    dock.updateRuntime(environment: customEnv)
    dock.focus(agent: alpha)
    try await waitFor { dock.messages.count == 2 }
    try require(dock.messages[0].role == .user && dock.messages[0].text.contains("Liquid Glass"),
      "Expected user transcript entry first on ch4, got \(dock.messages)")
    try require(dock.messages[1].role == .agent && dock.messages[1].senderName == "Alpha",
      "Expected agent reply second on ch4 (ack filtered out), got \(dock.messages)")

    // Switching focus to 6 · Beta loads ch6 messages and filters out remote_outbound_receipt.
    dock.focus(agent: beta)
    try await waitFor { dock.messages.count == 2 && dock.messages[1].senderName == "Beta" }
    try require(dock.activeAgent?.channel == 6, "Dock activeAgent did not update to ch6")

    // Sending valid draft invokes mock x9bus --send-text (carrying runtime env) and clears draftText.
    dock.draftText = "Przelaczamy sie na PR 3"
    await dock.sendDraft()
    try require(dock.sendState == .idle, "Expected .idle after successful send, got \(dock.sendState)")
    try require(dock.draftText.isEmpty, "Successful send must clear draftText")

    // Sending failing draft keeps user's draftText intact and reports honest .failed state.
    dock.draftText = "FAIL_ME"
    await dock.sendDraft()
    guard case .failed(let reason) = dock.sendState, !reason.isEmpty else {
      throw Failure(message: "Failed send must transition to .failed with non-empty reason, got \(dock.sendState)")
    }
    try require(dock.draftText == "FAIL_ME", "Failed send must preserve user draftText")

    // Periodic 15s roster refresh updating metadata (e.g. hasUnread) for the SAME recipient
    // must NOT wipe an active .failed banner or draft.
    let betaRefreshed = CockpitRosterAgent(
      roomSlug: "local", channel: 6, displayName: "Beta", audience: "beta",
      provider: "agy", providerSessionID: "sess-beta-6",
      leaseID: "66666666666666666666666666666666", busPath: ch6Bus,
      frameSessionName: "vibecrafted", isActive: true, hasUnread: false
    )
    dock.focus(agent: betaRefreshed)
    try require(dock.sendState == .failed(reason),
      "Same-recipient refresh must preserve .failed banner, got \(dock.sendState)")
    try require(dock.draftText == "FAIL_ME", "Same-recipient refresh must preserve draftText")

    // Switching to another recipient clears the previous recipient's .failed banner,
    // and switching BACK preserves the pending draft + its idempotent --message-id for retry!
    dock.focus(agent: alpha)
    try require(dock.sendState == .idle, "Switching recipient must reset .failed state to .idle")
    dock.focus(agent: beta)
    try require(dock.draftText == "FAIL_ME", "Returning to recipient must restore failed draftText")

    // Retry of the failed draft MUST send the exact same --message-id (verified in Python log).
    await dock.sendDraft()
    guard case .failed = dock.sendState else {
      throw Failure(message: "Retried FAIL_ME must still report .failed, got \(dock.sendState)")
    }
    try require(dock.draftText == "FAIL_ME", "Retried failed send must keep draftText intact")

    // Editing the failed draft to new text rotates --message-id and succeeds cleanly.
    dock.draftText = "Przelaczamy sie na PR 3"
    await dock.sendDraft()
    try require(dock.sendState == .idle, "Edited draft send must succeed, got \(dock.sendState)")
    try require(dock.draftText.isEmpty, "Confirmed edited draft send must clear draftText")

    // Sending identical text a second time after confirmation mints a brand-new --message-id.
    dock.draftText = "Przelaczamy sie na PR 3"
    await dock.sendDraft()
    try require(dock.sendState == .idle, "Second confirmed send must succeed, got \(dock.sendState)")
    try require(dock.draftText.isEmpty, "Second confirmed send must clear draftText")

    // Receipt returning a different message_id than sent MUST fail and preserve the draft.
    dock.draftText = "WRONG_RECEIPT_ID"
    await dock.sendDraft()
    guard case .failed = dock.sendState else {
      throw Failure(message: "Mismatched receipt message_id must transition to .failed, got \(dock.sendState)")
    }
    try require(dock.draftText == "WRONG_RECEIPT_ID", "Mismatched receipt failure must preserve draftText")

    // Focusing an inactive agent even with a stale 32-hex lease must fail closed without invoking x9bus.
    let inactiveBeta = CockpitRosterAgent(
      roomSlug: "local", channel: 6, displayName: "Beta", audience: "beta",
      provider: "agy", providerSessionID: "sess-beta-6",
      leaseID: "66666666666666666666666666666666", busPath: ch6Bus,
      frameSessionName: "vibecrafted", isActive: false, hasUnread: false
    )
    dock.focus(agent: inactiveBeta)
    dock.draftText = "SHOULD_NOT_SEND"
    await dock.sendDraft()
    guard case .failed = dock.sendState else {
      throw Failure(message: "Inactive agent send must fail closed, got \(dock.sendState)")
    }
    try require(dock.draftText == "SHOULD_NOT_SEND", "Refused inactive send must preserve draftText")
  }

  static func unifiedCockpitLayoutAndSyncContract(
    bridgeHome: URL, ch4Bus: URL, ch6Bus: URL, mockX9Bus: URL
  ) async throws {
    let alpha = CockpitRosterAgent(
      roomSlug: "local", channel: 4, displayName: "Alpha", audience: "alpha",
      provider: "agy", providerSessionID: "sess-alpha-4",
      leaseID: "44444444444444444444444444444444", busPath: ch4Bus,
      frameSessionName: "x9bus", isActive: true, hasUnread: false
    )
    let beta = CockpitRosterAgent(
      roomSlug: "local", channel: 6, displayName: "Beta", audience: "beta",
      provider: "agy", providerSessionID: "sess-beta-6",
      leaseID: "66666666666666666666666666666666", busPath: ch6Bus,
      frameSessionName: "vibecrafted", isActive: true, hasUnread: true
    )
    let rooms = [
      CockpitRoom(slug: "local", title: "Local", frameSessionName: "x9bus", agentCount: 2),
      CockpitRoom(slug: "others", title: "Others", frameSessionName: "others", agentCount: 0),
    ]
    let roster = StubRosterProvider(
      rooms: rooms,
      agents: [alpha, beta],
      frameSessions: ["x9bus", "vibecrafted", "others"]
    )
    var focusedFrameSessions: [String] = []
    roster.onFocusFrameSession = { focusedFrameSessions.append($0) }

    let dock = X9BusDockModel(x9busExecutable: mockX9Bus, bridgeHome: bridgeHome)
    let model = AppModel(state: .online(URL(string: "http://127.0.0.1:18443/")!))
    let session = WebConsoleSession(role: .console, websiteDataStore: .nonPersistent())
    var settingsOpened = 0

    final class DummyActions: CommandDeckActionHandling {
      func handle(_ action: CommandDeckChromeAction) {}
    }
    let actions = DummyActions()

    var receivedShortcuts: [AppShellShortcut] = []
    var nativeVisibilityHistory: [Bool] = []
    let idleBoot = FrameWebAuthBootstrapper(
      websiteDataStore: .nonPersistent(),
      expectedVersion: { "4.7.0+test" },
      mintToken: { FrameWebMintedToken(name: "test", secret: "test") },
      versionProbeAttempts: 1,
      versionProbeDelay: .milliseconds(10)
    )
    let idleSurface = FrameWebSurfaceController(
      websiteDataStore: .nonPersistent(),
      bootstrapper: idleBoot
    )
    let nativeSpec = try NativeFrameLaunchSpec(
      frameExecutable: URL(fileURLWithPath: "/usr/bin/true"),
      workingDirectory: bridgeHome,
      environment: ProcessInfo.processInfo.environment,
      defaultSessionName: "vibecrafted",
      chromeless: true
    )
    let controller = MainWindowController(
      frameAutosaveName: nil,
      model: model,
      session: session,
      actions: actions,
      openSettings: { settingsOpened += 1 },
      roster: roster,
      frameSurface: idleSurface,
      x9busDock: dock,
      onShellShortcut: { receivedShortcuts.append($0) },
      nativeFrameSupported: true,
      onNativeFrameVisibilityChange: { nativeVisibilityHistory.append($0) }
    )
    controller.nativeFrameSpec = { nativeSpec }
    defer { controller.close() }
    controller.showWindow(nil)
    guard let window = controller.window else { throw Failure(message: "Main cockpit window missing") }
    window.setFrame(NSRect(x: 40, y: 40, width: 1320, height: 840), display: true)
    window.layoutIfNeeded()
    try await Task.sleep(for: .milliseconds(250))

    // Cockpit window WITH roster and NO [tools.vc-frame] URL (idleSurface):
    // Ctrl+Cmd+J (.commandDeckToggleTerminal) MUST open the native terminal and keep the exact
    // same mounted view alive even when the web frame surface becomes active in the background.
    func findMountedNativeDeckView(in root: NSView?) -> NSView? {
      guard let root else { return nil }
      if root.identifier?.rawValue == "vc.native-frame-deck" { return root }
      for child in root.subviews {
        if let hit = findMountedNativeDeckView(in: child) { return hit }
      }
      return nil
    }

    try require(nativeVisibilityHistory.last == false,
      "Native terminal should start hidden before Ctrl+Cmd+J, got \(nativeVisibilityHistory)")
    NotificationCenter.default.post(name: .commandDeckToggleTerminal, object: window)
    try await waitFor { nativeVisibilityHistory.last == true }
    try await waitFor { findMountedNativeDeckView(in: window.contentView) != nil }
    guard let mountedBeforeWeb = findMountedNativeDeckView(in: window.contentView) else {
      throw Failure(message: "NativeFrameDeckView mount anchor missing while native terminal is open")
    }
    let mountedNativeViewID = ObjectIdentifier(mountedBeforeWeb)

    // Now activate the web frame surface while the native terminal is open!
    // The visible native terminal MUST stay visible AND keep the exact same NSView instance.
    idleSurface.connect(origin: URL(string: "http://127.0.0.1:1/")!, sessionName: "x9bus")
    window.layoutIfNeeded()
    try await Task.sleep(for: .milliseconds(250))
    try require(nativeVisibilityHistory.last == true,
      "Activating web frame must NOT hide an already-open native terminal, got \(nativeVisibilityHistory)")
    guard let mountedAfterWeb = findMountedNativeDeckView(in: window.contentView) else {
      throw Failure(message: "NativeFrameDeckView was torn down when web frame became active")
    }
    try require(ObjectIdentifier(mountedAfterWeb) == mountedNativeViewID,
      "NativeFrameDeckView was recreated instead of staying mounted when web frame became active")

    // Explicitly toggling off hides the native terminal while keeping the exact same view mounted.
    NotificationCenter.default.post(name: .commandDeckToggleTerminal, object: window)
    try await waitFor { nativeVisibilityHistory.last == false }
    guard let mountedWhileHidden = findMountedNativeDeckView(in: window.contentView) else {
      throw Failure(message: "NativeFrameDeckView was unmounted when toggled hidden under active web frame")
    }
    try require(ObjectIdentifier(mountedWhileHidden) == mountedNativeViewID,
      "NativeFrameDeckView identity changed when hidden under active web frame")

    // Initial focus syncs dock to Alpha (ch4).
    try await waitFor { dock.activeAgent?.channel == 4 }

    // One selection of 6 · Beta synchronizes BOTH vc-frame callback AND x9bus dock!
    roster.selectAgent(channel: 6)
    try await waitFor { dock.activeAgent?.channel == 6 }
    try require(focusedFrameSessions.last == "vibecrafted",
      "Selecting 6 · Beta did not synchronize vc-frame session focus: \(focusedFrameSessions)")
    try await waitFor { dock.messages.contains { $0.senderName == "Beta" } }

    // Selecting a raw vc-frame session clears selectedAgent and syncs dock to nil.
    roster.selectFrameSession("vc-host")
    try require(roster.selectedAgent == nil, "Selecting raw session must clear selectedAgent")
    try require(roster.selectedFrameSessionName == "vc-host", "Selecting raw session must record selectedFrameSessionName")
    try require(focusedFrameSessions.last == "vc-host", "Selecting raw session must focus vc-frame session")
    try await waitFor { dock.activeAgent == nil }

    // Re-focusing an already-active vc-frame session still bumps focusRequestCount so
    // CommandDeckShell exits Dashboard back to Frame even when activeSessionName is unchanged.
    let bootstrapper = FrameWebAuthBootstrapper(
      websiteDataStore: .nonPersistent(),
      expectedVersion: { "4.7.0+test" },
      mintToken: { FrameWebMintedToken(name: "test", secret: "test") },
      versionProbeAttempts: 1,
      versionProbeDelay: .milliseconds(10)
    )
    let surface = FrameWebSurfaceController(websiteDataStore: .nonPersistent(), bootstrapper: bootstrapper)
    surface.connect(origin: URL(string: "http://127.0.0.1:1/")!, sessionName: "x9bus")
    let countBefore = surface.focusRequestCount
    surface.focusSession("x9bus")
    surface.focusSession("x9bus")
    try require(surface.activeSessionName == "x9bus", "Expected activeSessionName to remain x9bus")
    try require(surface.focusRequestCount == countBefore + 2,
      "Re-focusing same session must bump focusRequestCount every time, got \(surface.focusRequestCount)")
    _ = receivedShortcuts

    // Liquid Glass + capture-safe flags remain intact in unified cockpit mode.
    try require(
      window.styleMask.contains(.fullSizeContentView)
        && window.titlebarAppearsTransparent
        && window.isOpaque
        && window.sharingType == .readOnly,
      "Unified cockpit window lost Liquid Glass or capture-safe flags"
    )
    // Settings callback still reaches ⌘,.
    controller.openSettingsWindow()
    try require(settingsOpened == 1, "Settings trigger broken in unified cockpit mode")
  }

  static func realRosterStoreUpdateRuntimeContract(bridgeHome: URL) async throws {
    let store = CockpitRosterStore(bridgeRoot: bridgeHome, x9busExecutable: nil, frameExecutable: nil)
    store.refresh()
    try await waitFor { store.rooms.contains { $0.slug == "local" } }
    store.updateRuntime(frameExecutable: nil, environment: [:])
    try await waitFor { store.rooms.contains { $0.slug == "local" } }
  }

  static func main() async {
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    guard CommandLine.arguments.count >= 6 else {
      fputs("Usage: cockpit-pr3-contract <bridge_home> <ch4_bus> <ch6_bus> <mock_x9bus> <log>\n", stderr)
      exit(2)
    }
    let bridgeHome = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    let ch4Bus = URL(fileURLWithPath: CommandLine.arguments[2])
    let ch6Bus = URL(fileURLWithPath: CommandLine.arguments[3])
    let mockX9Bus = URL(fileURLWithPath: CommandLine.arguments[4])

    do {
      try commandBuilderAndValidationContract(ch6Bus: ch6Bus, bridgeHome: bridgeHome)
      try await dockReadAndSendContract(
        bridgeHome: bridgeHome, ch4Bus: ch4Bus, ch6Bus: ch6Bus, mockX9Bus: mockX9Bus
      )
      try await unifiedCockpitLayoutAndSyncContract(
        bridgeHome: bridgeHome, ch4Bus: ch4Bus, ch6Bus: ch6Bus, mockX9Bus: mockX9Bus
      )
      try await realRosterStoreUpdateRuntimeContract(bridgeHome: bridgeHome)
      print("CockpitLayoutAndX9BusDockTests passed")
      exit(0)
    } catch let failure as Failure {
      fputs("FAIL: \(failure.message)\n", stderr)
      exit(1)
    } catch {
      fputs("ERROR: \(error)\n", stderr)
      exit(1)
    }
  }
}
