// Vibecrafted — x9bus transcript and publishing
// Created by Vetcoders

import Darwin
import Foundation
import Observation
import os

struct X9BusDockMessage: Identifiable, Equatable, Sendable {
  enum Role: String, Equatable, Sendable { case user, agent, peer, system }

  let id: String
  let role: Role
  let senderName: String
  let text: String
  let timestamp: String
  let isRemote: Bool
}

enum X9BusDockSendState: Equatable, Sendable {
  case idle, sending, failed(String)
}

enum X9BusCommandBuilder {
  static func makeMessageID() -> String {
    var generator = SystemRandomNumberGenerator()
    return (0..<12).map { _ in
      String(format: "%02x", UInt8.random(in: .min ... .max, using: &generator))
    }.joined()
  }

  static func isValidMessageID(_ value: String) -> Bool {
    value.count == 24 && value.allSatisfy { "0123456789abcdef".contains($0) }
  }

  static func sendTextArguments(
    for agent: CockpitRosterAgent, messageID: String, bridgeHome: URL? = nil, holdSeconds: UInt32 = 0
  ) -> [String]? {
    guard isValidMessageID(messageID), agent.isActive, (1...9).contains(agent.channel),
      !agent.provider.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
      !agent.providerSessionID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
      let lease = agent.leaseID, lease.count == 32,
      lease.allSatisfy({ "0123456789abcdef".contains($0) }),
      let busPath = agent.busPath, busPath.isFileURL, busPath.path.hasPrefix("/")
    else { return nil }

    var arguments = [
      "--send-text", "--channel", String(agent.channel),
      "--provider", agent.provider, "--session", agent.providerSessionID,
      "--lease", lease, "--bus", busPath.path, "--message-id", messageID,
    ]
    if agent.roomSlug != "local",
      !agent.roomSlug.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
      arguments += ["--room", agent.roomSlug]
    } else if let bridgeHome {
      arguments += ["--bridge-home", bridgeHome.path]
    }
    return arguments + ["--hold-seconds", String(holdSeconds)]
  }

  static func parsePublishedReceipt(_ stdout: Data, expectedMessageID: String? = nil) -> String? {
    let lines: [Data] = stdout.split(separator: 10)
    guard let line = lines.last(where: {
      !$0.allSatisfy { $0 == 32 || $0 == 9 || $0 == 13 }
    }), let json = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
      json["kind"] as? String == "message_published"
    else { return nil }
    let messageID = json["message_id"] as? String
    if let expectedMessageID {
      return messageID == expectedMessageID ? expectedMessageID : nil
    }
    return messageID.flatMap { $0.isEmpty ? nil : $0 } ?? "published"
  }
}

enum X9BusJSONLReader {
  static func readTail(
    from url: URL, maxBytes: Int = 262_144, limit: Int = 80
  ) -> [X9BusDockMessage] {
    guard url.isFileURL, maxBytes > 0, limit > 0 else { return [] }
    do {
      let values = try url.resourceValues(forKeys: [.isSymbolicLinkKey, .isRegularFileKey])
      guard values.isSymbolicLink == false, values.isRegularFile == true else { return [] }
      let file = try FileHandle(forReadingFrom: url)
      defer { try? file.close() }
      let size = try file.seekToEnd()
      let count = min(size, UInt64(maxBytes))
      guard count > 0 else { return [] }
      let offset = size - count
      try file.seek(toOffset: offset)
      // Bound the read to the snapshot even if a writer appends during the seek.
      guard let data = try file.read(upToCount: Int(count)) else { return [] }
      let lines: [Data] = data.split(separator: 10, omittingEmptySubsequences: false)
      var messages: [X9BusDockMessage] = []
      var seen = Set<String>()
      for line in lines.dropFirst(offset > 0 ? 1 : 0).reversed() where !line.isEmpty {
        guard let json = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
          let message = message(from: json, offset: offset + UInt64(line.startIndex), seen: &seen)
        else { continue }
        messages.append(message)
        if messages.count == limit { break }
      }
      return messages.reversed()
    } catch {
      return []
    }
  }

  private static func message(
    from json: [String: Any], offset: UInt64, seen: inout Set<String>
  ) -> X9BusDockMessage? {
    func nonempty(_ value: Any?) -> String? {
      guard let string = value as? String,
        !string.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
      return string
    }

    guard let text = nonempty(json["text"]) else { return nil }
    let schema = json["schema"] as? String
    let kind = json["kind"] as? String
    guard schema != "codescribe.light-plus-tick.v1",
      schema != "codescribe.transcript-evidence.v1" else { return nil }
    let sender = json["sender"] as? [String: Any]
    let role: X9BusDockMessage.Role
    let name: String
    switch kind {
    case "agent_ack", "agent_reply_playback", "remote_outbound_receipt", "channel_session",
      "focus_agent_panel", "agent_panel_focus_result":
      return nil
    case "agent_user_message":
      role = .user
      name = nonempty(json["name"]) ?? nonempty(sender?["name"]) ?? "You"
    case "agent_reply":
      if nonempty(json["peer_to"]) != nil, let peer = nonempty(sender?["name"]) {
        role = .peer
        name = peer
      } else {
        role = .agent
        name = nonempty(json["name"]) ?? "Agent"
      }
    case "remote_outbound":
      let author = json["author"] as? [String: Any]
      role = .peer
      name = nonempty(author?["name"]) ?? nonempty(author?["handle"]) ?? "Remote"
    default:
      guard schema == "codescribe.transcript.v1" else { return nil }
      role = .user
      name = "You"
    }

    let base = nonempty(json["message_id"]) ?? nonempty(json["delivery_id"])
      ?? nonempty(json["reply_id"]) ?? "offset:\(offset)"
    var id = base
    while !seen.insert(id).inserted { id += ":\(offset)" }
    return X9BusDockMessage(
      id: id, role: role, senderName: name, text: text,
      timestamp: nonempty(json["emitted_at"]) ?? nonempty(json["timestamp"]) ?? "",
      isRemote: kind == "remote_outbound")
  }
}

/// The source owns its descriptor until cancellation finishes, including on model teardown.
private final class BusFileWatch {
  private let source: DispatchSourceFileSystemObject

  init?(url: URL, changed: @escaping @MainActor @Sendable (Bool) -> Void) {
    guard url.isFileURL else { return nil }
    let descriptor = open(url.path, O_EVTONLY | O_NOFOLLOW | O_CLOEXEC)
    guard descriptor >= 0 else { return nil }
    source = DispatchSource.makeFileSystemObjectSource(
      fileDescriptor: descriptor, eventMask: [.write, .extend, .rename, .delete], queue: .main)
    source.setCancelHandler { close(descriptor) }
    source.setEventHandler { [weak self] in
      guard let events = self?.source.data else { return }
      let replaced = events.contains(.rename) || events.contains(.delete)
      MainActor.assumeIsolated { changed(replaced) }
    }
    source.resume()
  }

  deinit { source.cancel() }
}

@MainActor
@Observable
final class X9BusDockModel {
  private(set) var activeAgent: CockpitRosterAgent?
  private(set) var messages: [X9BusDockMessage] = []
  var draftText: String = ""
  private(set) var sendState: X9BusDockSendState = .idle
  private(set) var x9busExecutable: URL?
  let bridgeHome: URL?
  var isAvailable: Bool { x9busExecutable != nil }

  private struct Recipient: Hashable {
    let id: String
    let provider: String
    let session: String

    init(_ agent: CockpitRosterAgent) {
      id = agent.id
      provider = agent.provider
      session = agent.providerSessionID
    }
  }

  private struct DraftRecord {
    let text: String
    var messageID: String?
    var messageText: String?
  }

  @ObservationIgnored private var environment: [String: String]
  @ObservationIgnored private var drafts: [Recipient: DraftRecord] = [:]
  @ObservationIgnored private var activeDraftMessageID: String?
  @ObservationIgnored private var activeDraftMessageText: String?
  @ObservationIgnored private var pending = Set<Recipient>()
  @ObservationIgnored private var watcher: BusFileWatch?
  @ObservationIgnored private var generation: UInt64 = 0

  init(
    x9busExecutable: URL? = X9BusDockModel.resolveDefaultExecutable(), bridgeHome: URL? = nil,
    environment: [String: String] = ProcessInfo.processInfo.environment
  ) {
    self.x9busExecutable = x9busExecutable
    self.bridgeHome = bridgeHome
    self.environment = environment
  }

  func updateRuntime(environment: [String: String]) {
    self.environment = environment
    if x9busExecutable == nil {
      x9busExecutable = Self.resolveDefaultExecutable(environment: environment)
    }
  }

  nonisolated static func resolveDefaultExecutable(
    environment: [String: String] = ProcessInfo.processInfo.environment
  ) -> URL? {
    let manager = FileManager.default
    let home = environment["HOME"] ?? manager.homeDirectoryForCurrentUser.path
    var paths = [
      environment["X9BUS_BIN"], "\(home)/.local/bin/x9bus",
      "/opt/homebrew/bin/x9bus", "/usr/local/bin/x9bus",
    ].compactMap { $0 }
    for directory in (environment["PATH"] ?? "").split(separator: ":") {
      paths.append("\(directory)/x9bus")
    }
    guard let path = paths.first(where: {
      !$0.isEmpty && manager.isExecutableFile(atPath: $0)
    }) else { return nil }
    return URL(fileURLWithPath: path)
  }

  func focus(agent: CockpitRosterAgent?) {
    let previous = activeAgent.map(Recipient.init)
    let next = agent.map(Recipient.init)
    let sameRecipient = previous == next
    let sameBusPath = activeAgent?.busPath == agent?.busPath
    if !sameRecipient {
      if let previous {
        drafts[previous] = draftText.isEmpty ? nil : DraftRecord(
          text: draftText, messageID: activeDraftMessageID, messageText: activeDraftMessageText)
      }
      let restored = next.flatMap { drafts.removeValue(forKey: $0) }
      draftText = restored?.text ?? ""
      activeDraftMessageID = restored?.messageID
      activeDraftMessageText = restored?.messageText
    }
    if !sameRecipient || !sameBusPath { messages = [] }
    activeAgent = agent
    if !sameRecipient {
      sendState = next.map { pending.contains($0) } == true ? .sending : .idle
    } else if let next, pending.contains(next) {
      sendState = .sending
    }
    if !sameBusPath { watcher = nil }
    reloadMessages()
  }

  func reloadMessages() {
    generation &+= 1
    let request = generation
    guard let url = activeAgent?.busPath else {
      messages = []
      return
    }
    if watcher == nil {
      watcher = BusFileWatch(url: url) { [weak self] replaced in
        guard let self, self.activeAgent?.busPath == url else { return }
        if replaced { self.watcher = nil }
        self.reloadMessages()
      }
    }
    Task { [weak self] in
      let tail = await Task.detached(priority: .userInitiated) {
        X9BusJSONLReader.readTail(from: url)
      }.value
      guard let self, self.generation == request else { return }
      self.messages = tail
    }
  }

  func dismissError() {
    if case .failed = sendState { sendState = .idle }
  }

  func sendDraft() async {
    let original = draftText
    let text = original.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !text.isEmpty, sendState != .sending else { return }
    guard let agent = activeAgent else {
      sendState = .failed("Select an agent before sending.")
      return
    }
    guard let executable = x9busExecutable else {
      sendState = .failed("x9bus executable not found.")
      return
    }
    let messageID: String
    if activeDraftMessageText == text, let existing = activeDraftMessageID,
      X9BusCommandBuilder.isValidMessageID(existing) {
      messageID = existing
    } else {
      messageID = X9BusCommandBuilder.makeMessageID()
      activeDraftMessageID = messageID
      activeDraftMessageText = text
    }
    guard let arguments = X9BusCommandBuilder.sendTextArguments(
      for: agent, messageID: messageID, bridgeHome: bridgeHome)
    else {
      sendState = .failed("Invalid channel, session, lease or bus path. Refresh the roster.")
      return
    }

    let recipient = Recipient(agent)
    pending.insert(recipient)
    sendState = .sending
    let environment = self.environment
    let failure = await Task.detached(priority: .userInitiated) {
      await Self.publish(
        text, executable: executable, arguments: arguments, environment: environment,
        expectedMessageID: messageID)
    }.value
    pending.remove(recipient)
    guard activeAgent.map(Recipient.init) == recipient else {
      if failure == nil {
        if drafts[recipient]?.text == original {
          drafts[recipient] = nil
        } else if drafts[recipient]?.messageID == messageID {
          drafts[recipient]?.messageID = nil
          drafts[recipient]?.messageText = nil
        }
      }
      return
    }
    if let failure {
      sendState = .failed(failure)
    } else {
      activeDraftMessageID = nil
      activeDraftMessageText = nil
      if draftText == original { draftText = "" }
      sendState = .idle
      reloadMessages()
    }
  }

  private nonisolated static func publish(
    _ text: String, executable: URL, arguments: [String], environment: [String: String],
    expectedMessageID: String
  ) async -> String? {
    let process = Process()
    process.executableURL = executable
    process.arguments = arguments
    process.environment = environment
    let input = Pipe()
    process.standardInput = input
    let writer = input.fileHandleForWriting
    let inputDelivered = OSAllocatedUnfairLock(initialState: false)
    defer { withExtendedLifetime(process) {} }

    do {
      let result: BoundedProcessResult = try await withCheckedThrowingContinuation { continuation in
        do {
          try NativeInstallerProcess.run(
            process, timeout: 10, label: "x9bus --send-text",
            stdoutLimit: 65_536, stderrLimit: 4096,
            onTimeout: { _ in },
            completion: { result in continuation.resume(returning: result) })
        } catch {
          writer.closeFile()
          continuation.resume(throwing: error)
          return
        }
        // Launch before feeding the pipe so a large draft cannot block process startup.
        DispatchQueue.global(qos: .userInitiated).async {
          defer { writer.closeFile() }
          _ = fcntl(writer.fileDescriptor, F_SETNOSIGPIPE, 1)
          do {
            try writer.write(contentsOf: Data(text.utf8))
            // A valid publisher reads through EOF, so this always precedes its receipt.
            inputDelivered.withLock { $0 = true }
          } catch {
            // Leave delivery unconfirmed and collect the process diagnostic below.
          }
        }
      }
      let reason: String
      if result.timedOut {
        reason = "x9bus timed out."
      } else if !result.clean || result.terminationStatus != 0 {
        reason = "x9bus exited with status \(result.terminationStatus)."
      } else if !inputDelivered.withLock({ $0 }) {
        reason = "Could not deliver the full draft to x9bus."
      } else if result.pipeDrainTimedOut
        || X9BusCommandBuilder.parsePublishedReceipt(result.stdout, expectedMessageID: expectedMessageID) == nil {
        reason = "x9bus did not confirm publication."
      } else {
        return nil
      }
      let detail = String(decoding: result.stderr, as: UTF8.self)
        .trimmingCharacters(in: .whitespacesAndNewlines).prefix(240)
      return detail.isEmpty ? reason : "\(reason) \(detail)"
    } catch {
      return "Could not launch x9bus. \(error.localizedDescription)"
    }
  }
}
