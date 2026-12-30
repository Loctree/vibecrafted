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

  static let defaultTokenName = "vibecrafted-app"

  static func makeUniqueTokenName(prefix: String = defaultTokenName) -> String {
    let suffix = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased().prefix(12)
    return "\(prefix)-\(suffix)"
  }

  static func isManagedTokenName(_ name: String, prefix: String = defaultTokenName) -> Bool {
    name == prefix || name.hasPrefix("\(prefix)-")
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
