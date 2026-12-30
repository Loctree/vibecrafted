import Foundation

/// Executable PR 3 contract harness for `CockpitRosterStore` (reading real
/// `x9bus` rooms, `vc.agent-audience-binding.v1.json`, `leases/*.json`, and
/// `vc-frame list-sessions --no-formatting` off-MainActor).
@main
@MainActor
struct CockpitRosterStoreTests {
  struct Failure: Error { let message: String }

  static func require(_ value: Bool, _ message: String, line: UInt = #line) throws {
    if !value { throw Failure(message: "Line \(line): \(message)") }
  }

  static func waitFor(timeout: TimeInterval = 8, line: UInt = #line, _ condition: () -> Bool) async throws {
    let deadline = Date().addingTimeInterval(timeout)
    while !condition() {
      if Date() > deadline {
        throw Failure(message: "Timed out waiting for roster condition at line \(line)")
      }
      try await Task.sleep(for: .milliseconds(25))
    }
  }

  static func fixtureContract(bridgeRoot: URL, mockFrameBinary: URL, mockX9BusBinary: URL) async throws {
    var focusedSessions: [String] = []
    let store = CockpitRosterStore(
      bridgeRoot: bridgeRoot,
      x9busExecutable: mockX9BusBinary,
      frameExecutable: mockFrameBinary,
      environment: ProcessInfo.processInfo.environment
    )
    store.onFocusFrameSession = { focusedSessions.append($0) }

    // 1. Async off-MainActor refresh discovers Local + non-archived project rooms (max 5 total),
    //    ignoring archived rooms, and discovers vc-frame sessions cleanly.
    store.refresh()
    try await waitFor {
      !store.rooms.isEmpty && !store.agents.isEmpty && !store.frameSessions.isEmpty
    }

    try require(store.selectedRoomSlug == "local", "Default room must be 'local', got \(store.selectedRoomSlug)")
    try require(store.rooms.count == 5, "Rooms must cap at 5 (local + 4 non-archived), got \(store.rooms.count): \(store.rooms.map(\.slug))")
    try require(store.rooms.first?.slug == "local", "First room must be 'local'")
    try require(!store.rooms.contains { $0.slug == "archived-room" }, "Archived rooms must be excluded")
    try require(
      store.rooms.map(\.slug) == ["local", "others", "alpha", "beta", "gamma"],
      "Unexpected room ordering/cap: \(store.rooms.map(\.slug))"
    )
    try require(
      store.frameSessions == ["x9bus", "others", "vc-host"],
      "Unexpected frameSessions (exited sessions must be excluded or sorted properly): \(store.frameSessions)"
    )

    // 2. Local agents parsed from vc.agent-audience-binding.v1.json + active leases/*.json
    //    sorted by channel (1...9), carrying frame.session, leaseID, busPath, isActive, hasUnread!
    try require(store.agents.map(\.channel) == [2, 4, 6], "Expected sorted channels [2, 4, 6], got \(store.agents.map(\.channel))")
    let stas = try requireNotNil(store.agents.first { $0.channel == 6 }, "Missing channel 6 agent")
    try require(stas.displayName == "Staś", "Expected displayName Staś, got \(stas.displayName)")
    try require(stas.audience == "staś", "Expected audience staś")
    try require(stas.provider == "agy", "Expected provider agy")
    try require(stas.leaseID == "lease-stas-active", "Expected active lease ID, got \(String(describing: stas.leaseID))")
    try require(stas.isActive == true, "Staś has active lease -> isActive must be true")
    try require(stas.hasUnread == true, "Staś has non-empty pending array -> hasUnread must be true")
    try require(stas.frameSessionName == "x9bus", "Expected frameSessionName 'x9bus', got \(String(describing: stas.frameSessionName))")
    try require(stas.busPath?.lastPathComponent == "channel-6.jsonl", "Unexpected busPath: \(String(describing: stas.busPath))")

    let patryk = try requireNotNil(store.agents.first { $0.channel == 4 }, "Missing channel 4 agent")
    try require(patryk.isActive == true && patryk.hasUnread == false, "Patryk should be active with 0 unread")

    let lena = try requireNotNil(store.agents.first { $0.channel == 2 }, "Missing channel 2 agent")
    try require(lena.isActive == false, "Lena only has an inactive lease -> isActive must be false")
    try require(lena.leaseID == nil, "Inactive lease must not expose a sendable leaseID, got \(String(describing: lena.leaseID))")

    // 3. Selecting an agent by channel (⌘1–9) and by ID updates selectedAgent and triggers onFocusFrameSession!
    store.selectAgent(channel: 6)
    try require(store.selectedAgent?.id == "local:6", "selectAgent(channel: 6) did not select Staś")
    try require(focusedSessions == ["x9bus"], "selectAgent(channel: 6) must focus 'x9bus', got \(focusedSessions)")

    // Selecting an unknown channel is a safe no-op.
    store.selectAgent(channel: 9)
    try require(store.selectedAgent?.id == "local:6", "Unknown channel must keep current selection")
    try require(focusedSessions == ["x9bus"], "Unknown channel must not emit focus")

    // 4. Switching rooms reloads agents for that room (rooms/others/) and focuses its frame session.
    store.selectRoom("others")
    try require(store.selectedRoomSlug == "others", "selectedRoomSlug must update to 'others'")
    try require(store.agents.count == 1 && store.agents[0].channel == 4, "Expected 1 agent (ch4 Claude) in room 'others', got \(store.agents)")
    try require(store.agents[0].roomSlug == "others", "Agent roomSlug must be 'others'")
    try require(store.agents[0].displayName == "Claude", "Expected Claude in 'others'")
    try require(store.agents[0].isActive == true, "Claude lease in 'others' is active")
    store.selectAgent(id: "others:4")
    try require(store.selectedAgent?.id == "others:4", "selectAgent(id:) failed")
    try require(focusedSessions.last == "others", "Expected room 'others' agent to focus 'others', got \(focusedSessions)")

    // 5. Direct selectFrameSession(_:) clears selectedAgent, persists selectedFrameSessionName,
    //    survives background refresh, and clears again when an agent is selected.
    store.selectFrameSession("vc-host")
    try require(focusedSessions.last == "vc-host", "selectFrameSession('vc-host') must focus 'vc-host', got \(focusedSessions)")
    try require(store.selectedAgent == nil, "selectFrameSession must clear selectedAgent so dock stays in sync")
    try require(store.selectedFrameSessionName == "vc-host", "selectFrameSession must record selectedFrameSessionName")
    store.selectFrameSession("../evil")
    try require(focusedSessions.last == "vc-host", "Unsafe session name must be ignored by selectFrameSession")
    try require(store.selectedFrameSessionName == "vc-host", "Unsafe session name must not alter selectedFrameSessionName")
    store.refresh()
    try await Task.sleep(for: .milliseconds(200))
    try require(store.selectedFrameSessionName == "vc-host", "Background refresh must preserve valid selectedFrameSessionName")
    store.selectAgent(id: "others:4")
    try require(store.selectedAgent?.id == "others:4", "Re-selecting agent after raw session failed")
    try require(store.selectedFrameSessionName == nil, "Selecting an agent must clear selectedFrameSessionName")

    // 6. Missing/corrupt bridge directory degrades cleanly to empty local room without crashing.
    let missingRoot = bridgeRoot.deletingLastPathComponent().appendingPathComponent("does-not-exist", isDirectory: true)
    let emptyStore = CockpitRosterStore(
      bridgeRoot: missingRoot,
      x9busExecutable: nil,
      frameExecutable: nil,
      environment: [:]
    )
    emptyStore.refresh()
    try await waitFor { !emptyStore.rooms.isEmpty }
    try require(emptyStore.rooms.count == 1 && emptyStore.rooms[0].slug == "local", "Missing bridge must still expose empty local room")
    try require(emptyStore.agents.isEmpty && emptyStore.frameSessions.isEmpty, "Missing bridge must have empty agents and frameSessions")
  }

  static func requireNotNil<T>(_ value: T?, _ message: String, line: UInt = #line) throws -> T {
    guard let value else { throw Failure(message: "Line \(line): \(message)") }
    return value
  }

  static func main() async throws {
    let bridgeRoot = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    let mockFrame = URL(fileURLWithPath: CommandLine.arguments[2])
    let mockX9Bus = URL(fileURLWithPath: CommandLine.arguments[3])
    try await fixtureContract(
      bridgeRoot: bridgeRoot,
      mockFrameBinary: mockFrame,
      mockX9BusBinary: mockX9Bus
    )
    print("CockpitRosterStoreTests passed")
  }
}
