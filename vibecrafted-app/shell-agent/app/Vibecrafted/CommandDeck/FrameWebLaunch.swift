import Foundation

/// How the App starts the product multiplexer web client (`vc-frame web`).
///
/// Tabs never spawn this service. AppDelegate may, and only when the operator
/// has named a loopback `http` origin in `[tools.vc-frame]`. The bind host and
/// port come from that URL — no default port is invented.
enum FrameWebLaunch {
  struct Bind: Equatable, Sendable {
    var host: String
    var port: Int

    /// Native `vc-frame` argv. Product entry passthroughs the `web` subcommand.
    var startArguments: [String] {
      ["web", "--ip", host, "--port", String(port)]
    }
  }

  /// `nil` unless `url` is loopback HTTP with a host. HTTPS and remote hosts
  /// stay openable as a tab; the App never binds a listener for them.
  static func bind(url: URL) -> Bind? {
    guard let origin = WebRuntimeOrigin(url: url) else { return nil }
    guard origin.scheme == "http" else { return nil }
    guard isLoopback(origin.host) else { return nil }
    guard (1...65535).contains(origin.port) else { return nil }
    let bindHost = origin.host == "[::1]" ? "::1" : origin.host
    return Bind(host: bindHost, port: origin.port)
  }

  static func isLoopback(_ host: String) -> Bool {
    host == "127.0.0.1" || host == "localhost" || host == "::1" || host == "[::1]"
  }

  static let frameWebsiteDataStoreIdentifier = UUID(uuidString: "7F4E9A2C-5B1D-4D3E-8A6F-9C2E1B4D7A31")!
  static let defaultTokenName = "vibecrafted-app"

  static func managedTokenPrefix(
    forBundleIdentifier bundleIdentifier: String? = Bundle.main.bundleIdentifier
  ) -> String {
    let base = "io.vetcoders.vibecrafted."
    guard let identifier = bundleIdentifier?.lowercased(), identifier.hasPrefix(base) else {
      return defaultTokenName
    }
    let suffix = identifier.dropFirst(base.count)
      .replacingOccurrences(of: ".", with: "-")
      .replacingOccurrences(of: "_", with: "-")
      .filter { $0.isASCII && ($0.isLowercase || $0.isNumber || $0 == "-") }
      .trimmingCharacters(in: CharacterSet(charactersIn: "-"))
    return suffix.isEmpty ? defaultTokenName : "\(defaultTokenName)-\(suffix)"
  }

  static func makeUniqueTokenName(prefix: String = defaultTokenName) -> String {
    let suffix = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased().prefix(12)
    return "\(prefix)-\(suffix)"
  }

  static func isManagedTokenName(_ name: String, prefix: String = defaultTokenName) -> Bool {
    if name == prefix { return true }
    guard name.hasPrefix("\(prefix)-") else { return false }
    // A longer app-copy prefix can start with this prefix too.
    let suffix = name.dropFirst(prefix.count + 1)
    return suffix.utf8.count == 12 && suffix.allSatisfy { $0.isHexDigit && !$0.isUppercase && $0.isASCII }
  }

  static func createTokenArguments(tokenName: String = defaultTokenName) -> [String] {
    ["web", "--create-token", "--token-name", tokenName]
  }

  static func revokeTokenArguments(tokenName: String) -> [String] {
    ["web", "--revoke-token", tokenName]
  }

  static func listTokensArguments() -> [String] {
    ["web", "--list-tokens"]
  }

  static func parseListedTokenNames(_ stdout: String) -> [String] {
    stdout.split(whereSeparator: \.isNewline).compactMap { line in
      guard let marker = line.range(of: ": created at ") else { return nil }
      let name = line[..<marker.lowerBound].trimmingCharacters(in: .whitespaces)
      return name.isEmpty ? nil : name
    }
  }

  static func parseCreatedTokenOutput(_ stdout: String) -> String? {
    let invalid = CharacterSet.whitespacesAndNewlines.union(.controlCharacters)
    for line in stdout.split(whereSeparator: \.isNewline).reversed() {
      guard let colon = line.firstIndex(of: ":") else { continue }
      let name = line[..<colon].trimmingCharacters(in: .whitespaces)
      let token = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
      guard !name.isEmpty, !token.isEmpty, token.rangeOfCharacter(from: invalid) == nil else { continue }
      return token
    }
    return nil
  }

  static func sessionURL(origin: URL, sessionName: String?) -> URL? {
    guard let name = sessionName else { return endpointURL(origin: origin, path: "/") }
    let forbidden = CharacterSet(charactersIn: "/\\?#%").union(.controlCharacters)
    guard !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
      name != ".", name != "..", name.rangeOfCharacter(from: forbidden) == nil,
      let segment = name.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed.subtracting(forbidden))
    else { return nil }
    return endpointURL(origin: origin, path: "/\(segment)")
  }

  static func versionArguments() -> [String] { ["--version"] }

  static func parseBinaryVersion(_ stdout: String) -> String? {
    for line in stdout.split(whereSeparator: \.isNewline) {
      let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
      guard !trimmed.isEmpty else { continue }
      let parts = trimmed.split { $0 == " " || $0 == "\t" }
      guard parts.count == 2, parts[0] == "vc-frame" else { return nil }
      let version = String(parts[1])
      return isSemanticVersion(version) ? version : nil
    }
    return nil
  }

  static func matchesVersionResponse(_ responseBody: String, expectedBinaryVersion: String) -> Bool {
    let body = responseBody.trimmingCharacters(in: .whitespacesAndNewlines)
    let expected = expectedBinaryVersion.trimmingCharacters(in: .whitespacesAndNewlines)
    guard isSemanticVersion(body), isSemanticVersion(expected) else { return false }
    let coreExpected = expected.prefix { $0 != "+" }
    return body == expected || body == coreExpected
  }

  private static func isSemanticVersion(_ version: String) -> Bool {
    guard version.utf8.count <= 128, version.utf8.allSatisfy({ $0 < 128 }) else { return false }
    // Numeric identifiers forbid leading zeroes except in build metadata.
    let number = #"(?:0|[1-9][0-9]*)"#
    let prerelease = #"(?:\#(number)|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"#
    let build = #"[0-9A-Za-z-]+"#
    let pattern = #"\A\#(number)\.\#(number)\.\#(number)"#
      + #"(?:-\#(prerelease)(?:\.\#(prerelease))*)?"#
      + #"(?:\+\#(build)(?:\.\#(build))*)?\z"#
    return version.range(of: pattern, options: .regularExpression) != nil
  }

  static func versionProbeURL(origin: URL) -> URL? {
    endpointURL(origin: origin, path: "/info/version")
  }

  static func loginURL(origin: URL) -> URL? {
    endpointURL(origin: origin, path: "/command/login")
  }

  static func authProbeURL(origin: URL) -> URL? {
    endpointURL(origin: origin, path: "/api/fleet/status")
  }

  static func fleetURL(origin: URL) -> URL? {
    endpointURL(origin: origin, path: "/fleet")
  }

  private static func endpointURL(origin: URL, path: String) -> URL? {
    guard let expected = WebRuntimeOrigin(url: origin) else { return nil }
    var components = URLComponents()
    components.scheme = expected.scheme
    components.host = expected.host
    components.port = origin.port
    components.percentEncodedPath = path
    guard let url = components.url, expected.covers(url) else { return nil }
    return url
  }
}
