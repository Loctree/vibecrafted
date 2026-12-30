import Foundation
import Observation

@MainActor
@Observable
final class CockpitRosterStore: CockpitRosterProviding {
  private(set) var rooms: [CockpitRoom] = []
  private(set) var selectedRoomSlug: String = "local"
  private(set) var agents: [CockpitRosterAgent] = []
  private(set) var selectedAgent: CockpitRosterAgent?
  private(set) var selectedFrameSessionName: String?
  private(set) var frameSessions: [String] = []
  var onFocusFrameSession: (@MainActor (String) -> Void)?

  private var discovery: RosterDiscovery
  @ObservationIgnored private var agentsByRoom: [String: [CockpitRosterAgent]] = [:]
  @ObservationIgnored private var refreshGeneration: UInt64 = 0
  @ObservationIgnored private var refreshTask: Task<Void, Never>?

  init(
    bridgeRoot: URL = FileManager.default.homeDirectoryForCurrentUser
      .appendingPathComponent(".x9bus/agent-bridge", isDirectory: true),
    x9busExecutable: URL? = nil,
    frameExecutable: URL? = nil,
    environment: [String: String] = ProcessInfo.processInfo.environment
  ) {
    discovery = RosterDiscovery(
      bridgeRoot: bridgeRoot, x9busExecutable: x9busExecutable,
      frameExecutable: frameExecutable, environment: environment)
  }

  deinit { refreshTask?.cancel() }

  func updateRuntime(frameExecutable: URL?, environment: [String: String]) {
    discovery = RosterDiscovery(
      bridgeRoot: discovery.bridgeRoot,
      x9busExecutable: discovery.x9busExecutable,
      frameExecutable: frameExecutable,
      environment: environment)
    refresh()
  }

  func refresh() {
    refreshTask?.cancel()
    refreshGeneration &+= 1
    let generation = refreshGeneration
    refreshTask = Task.detached(priority: .utility) { [weak self, discovery] in
      guard !Task.isCancelled, let snapshot = await discovery.load() else { return }
      await self?.apply(snapshot, generation: generation)
    }
  }

  private func apply(_ snapshot: RosterDiscovery.Snapshot, generation: UInt64) {
    guard generation == refreshGeneration, !Task.isCancelled else { return }
    refreshTask = nil
    agentsByRoom = snapshot.agentsByRoom
    rooms = snapshot.rooms
    frameSessions = snapshot.frameSessions
    // Keep selections made while discovery was in flight, without emitting a focus event.
    let nextRoomSlug = agentsByRoom[selectedRoomSlug] == nil ? "local" : selectedRoomSlug
    selectedRoomSlug = nextRoomSlug
    agents = agentsByRoom[nextRoomSlug] ?? []
    if let id = selectedAgent?.id {
      selectedAgent = agents.first { $0.id == id }
    }
    if let name = selectedFrameSessionName, !frameSessions.contains(name) {
      selectedFrameSessionName = nil
    }
  }

  func selectRoom(_ slug: String) {
    guard rooms.contains(where: { $0.slug == slug }) else { return }
    selectedRoomSlug = slug
    selectedFrameSessionName = nil
    agents = agentsByRoom[slug] ?? []
    if selectedAgent?.roomSlug != slug { selectedAgent = nil }
  }

  func selectAgent(channel: Int) {
    guard let agent = agents.first(where: { $0.channel == channel }) else { return }
    select(agent)
  }

  func selectAgent(id: String) {
    if let agent = agents.first(where: { $0.id == id }) {
      select(agent)
      return
    }
    for (slug, roster) in agentsByRoom where slug != selectedRoomSlug {
      if let agent = roster.first(where: { $0.id == id }) {
        selectRoom(slug)
        select(agent)
        return
      }
    }
  }

  private func select(_ agent: CockpitRosterAgent) {
    selectedAgent = agent
    selectedFrameSessionName = nil
    if let name = agent.frameSessionName, let sanitized = Self.validFrameSessionName(name) {
      onFocusFrameSession?(sanitized)
    }
  }

  func selectFrameSession(_ name: String) {
    guard let sanitized = Self.validFrameSessionName(name) else { return }
    selectedAgent = nil
    selectedFrameSessionName = sanitized
    onFocusFrameSession?(sanitized)
  }

  fileprivate nonisolated static func validFrameSessionName(_ name: String) -> String? {
    guard let sanitized = NativeFrameLaunchSpec.sanitizeSessionName(name),
      FrameWebLaunch.sessionURL(origin: URL(string: "http://127.0.0.1:1/")!, sessionName: sanitized) != nil
    else { return nil }
    return sanitized
  }
}

/// All filesystem and process work stays in the refresh task. Only the completed
/// value crosses back to the main actor, including rosters for inactive rooms.
private struct RosterDiscovery: Sendable {
  let bridgeRoot: URL
  let x9busExecutable: URL?
  let frameExecutable: URL?
  let environment: [String: String]

  struct Snapshot: Sendable {
    let rooms: [CockpitRoom]
    let agentsByRoom: [String: [CockpitRosterAgent]]
    let frameSessions: [String]
  }

  func load() async -> Snapshot? {
    async let frameOutput = run(frameExecutable, arguments: ["list-sessions", "--no-formatting"])
    async let roomOutput = run(x9busExecutable, arguments: ["--rooms"])
    let (frameData, roomData) = await (frameOutput, roomOutput)
    guard !Task.isCancelled else { return nil }

    let stdout = frameData.flatMap { String(data: $0, encoding: .utf8) } ?? ""
    let sessions = NativeFrameSessionSummary.parseListSessionsOutput(stdout)
      .filter { !$0.isExited }
      .compactMap { CockpitRosterStore.validFrameSessionName($0.name) }
    var rooms: [CockpitRoom] = []
    var agentsByRoom: [String: [CockpitRosterAgent]] = [:]
    for room in roomSources(roomData) {
      guard !Task.isCancelled else { return nil }
      let channels = boundChannels(in: room.directory)
      let leases = channels.compactMap(\.lease)
      let fallback = leases.filter(\.active).compactMap(\.session).first
        ?? leases.compactMap(\.session).first
        ?? (room.slug != "local" && sessions.contains(room.slug) ? room.slug : nil)
      let agents = channels.map { $0.agent(roomSlug: room.slug, fallback: fallback) }
      agentsByRoom[room.slug] = agents
      rooms.append(CockpitRoom(
        slug: room.slug, title: room.title, frameSessionName: fallback, agentCount: agents.count))
    }
    return Snapshot(rooms: rooms, agentsByRoom: agentsByRoom, frameSessions: sessions)
  }

  private func run(_ executable: URL?, arguments: [String]) async -> Data? {
    guard !Task.isCancelled, let executable, NativeFrameLaunchSpec.isValidLocalFileURL(executable)
    else { return nil }
    return await withCheckedContinuation { continuation in
      DispatchQueue.global(qos: .utility).async {
        let process = Process()
        process.executableURL = executable
        process.arguments = arguments
        process.environment = environment
        process.standardInput = FileHandle.nullDevice
        do {
          try NativeInstallerProcess.run(process, timeout: 5, label: executable.lastPathComponent,
            onTimeout: { _ in }) { [process] result in
              defer { withExtendedLifetime(process) {} }
              guard result.clean, result.terminationStatus == 0, !result.timedOut,
                !result.outputTruncated, !result.pipeDrainTimedOut
              else {
                continuation.resume(returning: nil)
                return
              }
              continuation.resume(returning: result.stdout)
            }
        } catch {
          continuation.resume(returning: nil)
        }
      }
    }
  }

  private typealias Object = [String: Any]

  private static func object(_ data: Data?) -> Object? {
    guard let data else { return nil }
    return (try? JSONSerialization.jsonObject(with: data)) as? Object
  }

  private static func text(_ value: Any?) -> String? {
    guard let string = value as? String else { return nil }
    let trimmed = string.trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty || trimmed.utf8.contains(0) ? nil : trimmed
  }

  private static func descendant(_ url: URL, of parent: URL) -> URL? {
    let resolved = url.resolvingSymlinksInPath().standardizedFileURL
    let components = resolved.pathComponents
    let base = parent.pathComponents
    guard components.count > base.count, components.starts(with: base) else { return nil }
    return resolved
  }

  private static func read(_ url: URL, inside directory: URL) -> Object? {
    guard let file = descendant(url, of: directory),
      (try? file.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true
    else { return nil }
    return object(try? Data(contentsOf: file))
  }

  private struct RoomSource {
    let slug: String
    let title: String
    let directory: URL
  }

  private func roomSources(_ output: Data?) -> [RoomSource] {
    let root = bridgeRoot.resolvingSymlinksInPath().standardizedFileURL
    var rooms = [RoomSource(slug: "local", title: "Local", directory: root)]
    let entries = Self.object(output)?["rooms"] as? [Any]
      ?? Self.read(root.appendingPathComponent("rooms.json"), inside: root)?["rooms"] as? [Any]
      ?? []
    let slugCharacters = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_."))
    for case let entry as Object in entries {
      if rooms.count == 5 { break }
      if let archived = entry["archived_at"], !(archived is NSNull), archived as? String != "" { continue }
      guard let slug = entry["slug"] as? String, !slug.isEmpty, slug != ".", !slug.contains(".."),
        slug.unicodeScalars.allSatisfy({ slugCharacters.contains($0) }),
        !rooms.contains(where: { $0.slug == slug })
      else { continue }

      let supplied = Self.text(entry["root"]).flatMap { path -> URL? in
        guard path.hasPrefix("/") else { return nil }
        return Self.descendant(URL(fileURLWithPath: path, isDirectory: true), of: root)
      }
      let standard = root.appendingPathComponent("rooms/\(slug)", isDirectory: true)
      guard let directory = supplied ?? Self.descendant(standard, of: root) else { continue }
      rooms.append(RoomSource(slug: slug, title: Self.text(entry["title"]) ?? slug, directory: directory))
    }
    return rooms
  }

  private struct Identity {
    let bus: URL?
    let provider: String?
    let sessionID: String?
    let displayName: String?

    init(_ object: Object) {
      bus = RosterDiscovery.text(object["bus"]).map { URL(fileURLWithPath: $0).standardizedFileURL }
      provider = RosterDiscovery.text(object["provider"])
      sessionID = RosterDiscovery.text(object["provider_session_id"])
      displayName = RosterDiscovery.text(object["display_name"])
    }
  }

  private struct Lease {
    let identity: Identity
    let leaseID: String?
    let active: Bool
    let name: String?
    let session: String?
    let pendingCount: Int
    let heartbeat: Double

    init(_ object: Object) {
      identity = Identity(object)
      leaseID = RosterDiscovery.text(object["lease_id"])
      active = object["active"] as? Bool == true
      name = RosterDiscovery.text(object["name"])?.lowercased()
      let frame = object["frame"] as? Object
      session = (frame?["session"] as? String).flatMap(CockpitRosterStore.validFrameSessionName)
      pendingCount = (object["pending"] as? [Any])?.count ?? 0
      heartbeat = object["heartbeat_unix"] as? Double ?? 0
    }
  }

  private struct BoundChannel {
    let channel: Int
    let audience: String
    let binding: Identity
    let lease: Lease?

    func agent(roomSlug: String, fallback: String?) -> CockpitRosterAgent {
      let active = lease?.active == true
      return CockpitRosterAgent(
        roomSlug: roomSlug, channel: channel,
        displayName: binding.displayName ?? lease?.identity.displayName ?? audience,
        audience: audience, provider: binding.provider ?? lease?.identity.provider ?? "",
        providerSessionID: binding.sessionID ?? lease?.identity.sessionID ?? "",
        leaseID: active ? lease?.leaseID : nil, busPath: binding.bus ?? lease?.identity.bus,
        frameSessionName: lease?.session ?? fallback,
        isActive: active, hasUnread: active && (lease?.pendingCount ?? 0) > 0)
    }
  }

  private func boundChannels(in directory: URL) -> [BoundChannel] {
    let file = directory.appendingPathComponent("vc.agent-audience-binding.v1.json")
    guard let bindings = Self.read(file, inside: directory)?["bindings"] as? Object else { return [] }
    let leases = readLeases(in: directory)
    return (1...9).compactMap { channel in
      guard let entry = bindings[String(channel)] as? Object,
        let audience = Self.text(entry["audience"])
      else { return nil }
      let binding = Identity(entry)
      let lease = leases.first { candidate in
        guard let bus = binding.bus, let other = candidate.identity.bus else { return false }
        return bus.path == other.path || bus.lastPathComponent == other.lastPathComponent
      } ?? leases.first { candidate in
        guard let provider = binding.provider, let id = binding.sessionID else { return false }
        return candidate.identity.provider == provider && candidate.identity.sessionID == id
      } ?? leases.first { $0.name == audience.lowercased() }
      return BoundChannel(channel: channel, audience: audience, binding: binding, lease: lease)
    }
  }

  private func readLeases(in directory: URL) -> [Lease] {
    guard let leases = Self.descendant(directory.appendingPathComponent("leases", isDirectory: true), of: directory),
      let files = try? FileManager.default.contentsOfDirectory(at: leases, includingPropertiesForKeys: nil)
    else { return [] }
    var result: [Lease] = []
    for file in files where file.pathExtension == "json" {
      guard !Task.isCancelled else { return [] }
      if let object = Self.read(file, inside: leases) { result.append(Lease(object)) }
    }
    // Match by bus first, then provider session, then audience. Within each
    // tier, a live lease wins even if a retired lease has a later heartbeat.
    return result.sorted { lhs, rhs in
      if lhs.active != rhs.active { return lhs.active }
      if lhs.heartbeat != rhs.heartbeat { return lhs.heartbeat > rhs.heartbeat }
      return (lhs.leaseID ?? "") < (rhs.leaseID ?? "")
    }
  }
}
