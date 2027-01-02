// Vibecrafted — Native Frame launch contract and vc-frame session discovery
// Created by Vetcoders

import Foundation

/// Pure launch specification for embedding a native GPU terminal surface
/// attached to the generation-owned `vc-frame` session server.
///
/// Consumes only already-adopted runtime values supplied by `AppDelegate`;
/// never resolves an active pointer, guesses paths, or invents binaries.
struct NativeFrameLaunchSpec: Equatable, Sendable {
  let frameExecutable: URL
  let workingDirectory: URL
  let environment: [String: String]
  let defaultSessionName: String
  let chromeless: Bool

  enum ValidationError: Error, Equatable {
    case invalidPath
    case invalidEnvironment
    case invalidSessionName
  }

  init(
    frameExecutable: URL,
    workingDirectory: URL,
    environment: [String: String],
    defaultSessionName: String = "vibecrafted",
    chromeless: Bool = true
  ) throws {
    guard Self.isValidLocalFileURL(frameExecutable),
      Self.isValidLocalFileURL(workingDirectory)
    else { throw ValidationError.invalidPath }

    guard environment.allSatisfy({ key, value in
      !key.isEmpty && !key.contains("=") && !key.utf8.contains(0) && !value.utf8.contains(0)
    }) else { throw ValidationError.invalidEnvironment }

    guard let sanitized = Self.sanitizeSessionName(defaultSessionName) else {
      throw ValidationError.invalidSessionName
    }

    self.frameExecutable = frameExecutable
    self.workingDirectory = workingDirectory
    self.environment = environment
    self.defaultSessionName = sanitized
    self.chromeless = chromeless
  }

  /// Preserve runtime paths and UTF-8 defaults without inheriting pane identity.
  func resolvedEnvironment() -> [String: String] {
    var merged = environment
    for key in [
      "VC_FRAME", "VC_FRAME_SESSION_NAME", "VC_FRAME_PANE_ID",
      "ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID",
    ] {
      merged.removeValue(forKey: key)
    }
    if merged["LANG"]?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true {
      merged["LANG"] = "en_US.UTF-8"
    }
    if merged["LC_CTYPE"]?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true {
      merged["LC_CTYPE"] = "UTF-8"
    }
    if merged["COLORTERM"]?.isEmpty ?? true {
      merged["COLORTERM"] = "truecolor"
    }
    merged["VC_FRAME_EMBEDDED_NATIVE"] = "1"
    return merged
  }

  /// GhosttyKit prefixes its shell command with exec. Supply only POSIX-quoted
  /// arguments or its launcher attempts to run a second "exec" executable.
  ///
  /// When creating a new session in chromeless mode, `vc-frame` uses its
  /// built-in `no-plugins` layout and disables ASCII pane frames so macOS
  /// chrome stays the single UI layer while PTYs remain durable across App quit.
  func attachShellCommand(session rawSession: String) throws -> String {
    guard let session = Self.sanitizeSessionName(rawSession) else {
      throw ValidationError.invalidSessionName
    }
    var argv: [String] = [
      frameExecutable.path,
      "attach",
      "--create",
      session,
      "options",
      "--support-kitty-keyboard-protocol",
      "true",
    ]
    if chromeless {
      argv.append(contentsOf: [
        "--default-layout",
        "no-plugins",
        "--pane-frames",
        "false",
      ])
    }
    return argv.map(Self.posixSingleQuote).joined(separator: " ")
  }

  static func isValidLocalFileURL(_ url: URL) -> Bool {
    url.isFileURL
      && url.baseURL == nil
      && url.path.hasPrefix("/")
      && !url.path.utf8.contains(0)
      && (url.host == nil || url.host == "" || url.host == "localhost")
      && url.query == nil
      && url.fragment == nil
  }

  /// Session names must be safe CLI positional arguments (no leading `-`,
  /// no whitespace, no path separators, no control characters).
  static func sanitizeSessionName(_ raw: String) -> String? {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty, trimmed.count <= 64, !trimmed.hasPrefix("-") else {
      return nil
    }
    let allowed = trimmed.unicodeScalars.allSatisfy { scalar in
      (scalar.value >= 0x30 && scalar.value <= 0x39)       // 0-9
        || (scalar.value >= 0x41 && scalar.value <= 0x5A)  // A-Z
        || (scalar.value >= 0x61 && scalar.value <= 0x7A)  // a-z
        || scalar == "-" || scalar == "_" || scalar == "."
    }
    return allowed ? trimmed : nil
  }

  static func posixSingleQuote(_ value: String) -> String {
    "'" + value.replacingOccurrences(of: "'", with: "'\\''") + "'"
  }
}

/// One live or exited session reported by `vc-frame list-sessions --no-formatting`.
struct NativeFrameSessionSummary: Identifiable, Equatable, Sendable {
  var id: String { name }
  let name: String
  let metadata: String
  let isCurrent: Bool
  let isExited: Bool

  static func parseListSessionsOutput(_ output: String) -> [NativeFrameSessionSummary] {
    var seen = Set<String>()
    var results: [NativeFrameSessionSummary] = []

    for rawLine in output.split(whereSeparator: \.isNewline) {
      let cleaned = stripANSI(String(rawLine)).trimmingCharacters(in: .whitespacesAndNewlines)
      guard !cleaned.isEmpty else { continue }
      guard !cleaned.lowercased().hasPrefix("no active ") else { continue }

      let parts = cleaned.split(maxSplits: 1, whereSeparator: { $0 == " " || $0 == "\t" })
      guard let firstToken = parts.first else { continue }
      let rawName = String(firstToken)
      guard let name = NativeFrameLaunchSpec.sanitizeSessionName(rawName),
        seen.insert(name).inserted
      else { continue }

      let rest = parts.count > 1 ? String(parts[1]).trimmingCharacters(in: .whitespaces) : ""
      let isCurrent = rest.contains("(current)")
      let isExited = rest.contains("EXITED")
      results.append(
        NativeFrameSessionSummary(
          name: name,
          metadata: rest,
          isCurrent: isCurrent,
          isExited: isExited
        )
      )
    }

    return results
  }

  static func stripANSI(_ text: String) -> String {
    guard text.contains("\u{001B}") else { return text }
    var out = ""
    out.reserveCapacity(text.count)
    var index = text.startIndex
    while index < text.endIndex {
      if text[index] == "\u{001B}" {
        let next = text.index(after: index)
        if next < text.endIndex, text[next] == "[" {
          var cursor = text.index(after: next)
          while cursor < text.endIndex {
            let scalar = text[cursor].unicodeScalars.first?.value ?? 0
            cursor = text.index(after: cursor)
            if scalar >= 0x40 && scalar <= 0x7E { break }
          }
          index = cursor
          continue
        }
      }
      out.append(text[index])
      index = text.index(after: index)
    }
    return out
  }
}

/// Tab descriptor parsed from `vc-frame --session <S> action query-tab-names`.
struct NativeFrameTabSummary: Identifiable, Equatable, Sendable {
  let id: Int  // 1-based tab index matching `action go-to-tab <index>`
  let name: String

  static func parseTabNamesOutput(_ output: String) -> [NativeFrameTabSummary] {
    output
      .split(whereSeparator: \.isNewline)
      .enumerated()
      .compactMap { offset, rawLine in
        let title = NativeFrameSessionSummary.stripANSI(String(rawLine))
          .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !title.isEmpty else { return nil }
        return NativeFrameTabSummary(id: offset + 1, name: title)
      }
  }
}

/// Bounded, off-main-thread CLI bridge to the already-adopted `vc-frame` binary
/// for listing sessions/tabs and switching tabs natively from macOS chrome.
enum NativeFrameSessionCLI {
  static func listSessions(using spec: NativeFrameLaunchSpec) async -> [NativeFrameSessionSummary] {
    guard let output = await runBounded(
      executable: spec.frameExecutable,
      arguments: ["list-sessions", "--no-formatting"],
      environment: spec.resolvedEnvironment(),
      timeoutSeconds: 3.0
    ) else { return [] }
    return NativeFrameSessionSummary.parseListSessionsOutput(output)
  }

  static func queryTabs(session: String, using spec: NativeFrameLaunchSpec) async -> [NativeFrameTabSummary] {
    guard let safeSession = NativeFrameLaunchSpec.sanitizeSessionName(session),
      let output = await runBounded(
        executable: spec.frameExecutable,
        arguments: ["--session", safeSession, "action", "query-tab-names"],
        environment: spec.resolvedEnvironment(),
        timeoutSeconds: 2.5
      )
    else { return [] }
    return NativeFrameTabSummary.parseTabNamesOutput(output)
  }

  static func selectTab(index: Int, session: String, using spec: NativeFrameLaunchSpec) async -> Bool {
    guard index > 0, let safeSession = NativeFrameLaunchSpec.sanitizeSessionName(session) else {
      return false
    }
    let output = await runBounded(
      executable: spec.frameExecutable,
      arguments: ["--session", safeSession, "action", "go-to-tab", String(index)],
      environment: spec.resolvedEnvironment(),
      timeoutSeconds: 2.5
    )
    return output != nil
  }

  static func createTab(session: String, using spec: NativeFrameLaunchSpec) async -> Bool {
    guard let safeSession = NativeFrameLaunchSpec.sanitizeSessionName(session) else {
      return false
    }
    var args = ["--session", safeSession, "action", "new-tab"]
    if spec.chromeless {
      // new-tab resolves --layout as a file, unlike attach's built-in layout.
      args.append(contentsOf: ["--layout-string", "layout { pane; }"])
    }
    let output = await runBounded(
      executable: spec.frameExecutable,
      arguments: args,
      environment: spec.resolvedEnvironment(),
      timeoutSeconds: 2.5
    )
    return output != nil
  }

  private static func runBounded(
    executable: URL,
    arguments: [String],
    environment: [String: String],
    timeoutSeconds: TimeInterval
  ) async -> String? {
    guard !Task.isCancelled else { return nil }
    return await withCheckedContinuation { continuation in
      let process = Process()
      process.executableURL = executable
      process.arguments = arguments
      process.environment = environment
      process.standardInput = FileHandle.nullDevice
      do {
        try NativeInstallerProcess.run(process, timeout: timeoutSeconds, label: "vc-frame",
          onTimeout: { _ in }) { [process] result in
            defer { withExtendedLifetime(process) {} }
            guard result.clean, result.terminationStatus == 0, !result.timedOut,
              !result.outputTruncated, !result.pipeDrainTimedOut else {
              continuation.resume(returning: nil)
              return
            }
            continuation.resume(returning: String(data: result.stdout, encoding: .utf8))
          }
      } catch {
        continuation.resume(returning: nil)
      }
    }
  }
}

/// One immutable PTY launch. A local login shell inherits the host environment
/// from Ghostty, never the active generation's Python, PATH or frame overrides.
struct NativeTerminalLaunch: Equatable, Sendable {
  let command: String
  let workingDirectory: URL
  let environment: [String: String]

  static func frame(_ spec: NativeFrameLaunchSpec, session: String) throws -> Self {
    Self(command: try spec.attachShellCommand(session: session),
      workingDirectory: spec.workingDirectory, environment: spec.resolvedEnvironment())
  }

  static func loginShell(
    host: [String: String] = ProcessInfo.processInfo.environment,
    home: URL = FileManager.default.homeDirectoryForCurrentUser
  ) -> Self {
    let candidate = host["SHELL"] ?? ""
    let shell = candidate.hasPrefix("/") && !candidate.utf8.contains(0)
      && FileManager.default.isExecutableFile(atPath: candidate)
      && (try? URL(fileURLWithPath: candidate).resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true
      ? candidate : "/bin/zsh"
    return Self(command: NativeFrameLaunchSpec.posixSingleQuote(shell) + " -il",
      workingDirectory: home, environment: ["SHELL": shell, "LC_CTYPE": "UTF-8", "COLORTERM": "truecolor"])
  }
}

/// Compile-time capability marker: `true` when `GhosttyKit.xcframework` from
/// `vc_` was linked into this build; `false` when building without it.
enum NativeFrameRuntimeCapability {
  #if canImport(GhosttyKit)
  static let hasGhosttyKit = true
  #else
  static let hasGhosttyKit = false
  #endif
}

struct NativeFrameSessionRequest: Equatable, Sendable {
  let token: UInt64
  let name: String
}

enum NativeFrameProjectOpen {
  static let preparedSchema = "vibecrafted.start-prepared.v1"

  private struct PreparedSession: Decodable {
    let schema: String
    let session: String
  }

  static func arguments(repoPath: String, embeddedNative: Bool) -> [String] {
    embeddedNative
      ? ["start", "resume", "--no-terminal", "--repo", repoPath]
      : ["start", "resume", "--repo", repoPath]
  }

  static func parsePreparedSession(from stdout: Data) -> String? {
    guard let output = String(data: stdout, encoding: .utf8) else { return nil }
    let decoder = JSONDecoder()
    for line in output.split(whereSeparator: \.isNewline).reversed() {
      guard let payload = try? decoder.decode(PreparedSession.self, from: Data(line.utf8)),
        payload.schema == preparedSchema else { continue }
      return NativeFrameLaunchSpec.sanitizeSessionName(payload.session)
    }
    return nil
  }
}
