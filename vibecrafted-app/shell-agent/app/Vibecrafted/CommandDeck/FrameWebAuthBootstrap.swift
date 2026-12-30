import Foundation
import WebKit

enum FrameWebCookieParser {
  static func extractSessionCookie(headers: [String: String], for origin: URL) -> HTTPCookie? {
    guard let expected = WebRuntimeOrigin(url: origin) else { return nil }
    for (field, value) in headers where field.lowercased() == "set-cookie" {
      // A joined header starts a new cookie only before a token and "=".
      // In particular, keep the comma in an Expires date.
      let entries = value.replacingOccurrences(
        of: #",(?=[ \t]*[!#$%&'*+.^_`|~0-9A-Za-z-]+=)"#, with: "\n", options: .regularExpression)
      for entry in entries.split(whereSeparator: \.isNewline) {
        let fields = entry.split(separator: ";", omittingEmptySubsequences: false)
        guard let first = fields.first, let equals = first.firstIndex(of: "="),
          first[..<equals].trimmingCharacters(in: .whitespaces) == "session_token"
        else { continue }

        // Foundation can normalize or discard a Domain attribute during parsing.
        for attribute in fields.dropFirst() {
          let pair = attribute.split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false)
          guard pair[0].trimmingCharacters(in: .whitespaces).lowercased() == "domain" else { continue }
          guard pair.count == 2, matches(pair[1].trimmingCharacters(in: .whitespaces), host: expected.host)
          else { return nil }
        }
        let sessionEntry = entry.trimmingCharacters(in: .whitespaces)
        return HTTPCookie.cookies(withResponseHeaderFields: ["Set-Cookie": sessionEntry], for: origin)
          .first { isSessionCookie($0, for: expected) }
      }
    }
    return nil
  }

  static func isSessionCookie(_ cookie: HTTPCookie, for origin: WebRuntimeOrigin) -> Bool {
    cookie.name == "session_token" && !cookie.value.isEmpty
      && matches(cookie.domain, host: origin.host)
      && (!cookie.isSecure || origin.scheme == "https")
      && (cookie.expiresDate.map { $0 > Date() } ?? true)
  }

  private static func matches(_ domain: String, host: String) -> Bool {
    normalizeHost(domain) == normalizeHost(host)
  }

  private static func normalizeHost(_ raw: String) -> String {
    var value = raw.lowercased()
    if value.hasPrefix(".") { value.removeFirst() }
    if value.hasPrefix("["), value.hasSuffix("]"), value.count >= 2 {
      value = String(value.dropFirst().dropLast())
    }
    return value
  }
}

struct FrameWebLoginRequest: Encodable, Sendable {
  let auth_token: String
  let remember_me: Bool
}

struct FrameWebMintedToken: Equatable, Sendable {
  let name: String
  let secret: String
}

struct FrameWebTokenLifecycle: Sendable {
  let expectedVersion: @MainActor () async -> String?
  let mintToken: @MainActor () async throws -> FrameWebMintedToken
  let cleanupPriorTokens: @MainActor (String) async -> Void
  let revokeToken: @MainActor (String) async -> Void
}

enum FrameWebAuthBootstrapResult: Equatable, Sendable {
  case alreadyAuthenticated
  case authenticated(cookieName: String)
  case serviceUnreachable(reason: String)
  case tokenMintFailed(reason: String)
  case loginRejected(statusCode: Int, message: String)
}

/// Never replay the login body or a manually supplied cookie at a redirect target.
private final class FrameWebDirectRequest: NSObject, URLSessionTaskDelegate {
  func urlSession(
    _ session: URLSession, task: URLSessionTask,
    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest
  ) async -> URLRequest? { nil }
}

@MainActor
final class FrameWebAuthBootstrapper {
  private let websiteDataStore: WKWebsiteDataStore
  private let urlSession: URLSession
  private let expectedVersion: @MainActor () async -> String?
  private let mintToken: @MainActor () async throws -> FrameWebMintedToken
  private let cleanupPriorTokens: (@MainActor (String) async -> Void)?
  private let revokeToken: (@MainActor (String) async -> Void)?
  private let versionProbeAttempts: Int
  private let versionProbeDelay: Duration
  private let directRequest = FrameWebDirectRequest()

  static func persistentWebsiteDataStore(
    identifier: UUID = FrameWebLaunch.frameWebsiteDataStoreIdentifier
  ) -> WKWebsiteDataStore {
    WKWebsiteDataStore(forIdentifier: identifier)
  }

  init(
    websiteDataStore: WKWebsiteDataStore = FrameWebAuthBootstrapper.persistentWebsiteDataStore(),
    urlSession: URLSession = {
      let config = URLSessionConfiguration.ephemeral
      config.httpCookieAcceptPolicy = .never
      config.httpShouldSetCookies = false
      config.timeoutIntervalForRequest = 5
      return URLSession(configuration: config)
    }(),
    expectedVersion: @MainActor @escaping () async -> String?,
    mintToken: @MainActor @escaping () async throws -> FrameWebMintedToken,
    cleanupPriorTokens: (@MainActor (String) async -> Void)? = nil,
    revokeToken: (@MainActor (String) async -> Void)? = nil,
    versionProbeAttempts: Int = 20,
    versionProbeDelay: Duration = .milliseconds(150)
  ) {
    self.websiteDataStore = websiteDataStore
    self.urlSession = urlSession
    self.expectedVersion = expectedVersion
    self.mintToken = mintToken
    self.cleanupPriorTokens = cleanupPriorTokens
    self.revokeToken = revokeToken
    self.versionProbeAttempts = versionProbeAttempts
    self.versionProbeDelay = versionProbeDelay
  }

  /// The caller supplies the configured service origin trusted for this minter.
  func bootstrap(origin: URL) async -> FrameWebAuthBootstrapResult {
    guard let expected = WebRuntimeOrigin(url: origin),
      let version = FrameWebLaunch.versionProbeURL(origin: origin),
      let status = FrameWebLaunch.authProbeURL(origin: origin),
      let login = FrameWebLaunch.loginURL(origin: origin)
    else { return .serviceUnreachable(reason: "Invalid vc-frame web origin.") }
    guard FrameWebLaunch.isLoopback(expected.host) else {
      return .serviceUnreachable(reason: "Local vc-frame web authentication is restricted to loopback origins.")
    }

    guard let binaryVersion = await expectedVersion(),
      FrameWebLaunch.matchesVersionResponse(binaryVersion, expectedBinaryVersion: binaryVersion)
    else { return .serviceUnreachable(reason: "Could not verify installed vc-frame version.") }

    let unreachable = FrameWebAuthBootstrapResult.serviceUnreachable(
      reason: "vc-frame web is not reachable at \(expected.scheme)://\(expected.host):\(expected.port).")
    switch await waitForService(version, expectedBinaryVersion: binaryVersion) {
    case .matched: break
    case .mismatched:
      return .serviceUnreachable(reason: "vc-frame web version does not match installed vc-frame.")
    case .unreachable: return unreachable
    }
    guard !Task.isCancelled else { return unreachable }

    // GET /api/fleet/status proves that a stored cookie survived the service restart.
    let store = websiteDataStore.httpCookieStore
    let cookies = await store.allCookies()
    if let cookie = cookies.first(where: { FrameWebCookieParser.isSessionCookie($0, for: expected) }) {
      var probe = URLRequest(url: status)
      probe.setValue("session_token=\(cookie.value)", forHTTPHeaderField: "Cookie")
      if let (_, response) = await send(probe), response.statusCode == 200 { return .alreadyAuthenticated }
    }

    guard !Task.isCancelled else { return unreachable }
    guard let minted = try? await mintToken(),
      !minted.name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    else {
      return .tokenMintFailed(reason: "Could not create a vc-frame web token.")
    }

    let result = await logIn(secret: minted.secret, at: login, origin: origin)
    if case .authenticated = result {
      if !Task.isCancelled {
        await cleanupPriorTokens?(minted.name)
      }
    } else {
      await revokeToken?(minted.name)
    }
    return result
  }

  private func logIn(secret: String, at login: URL, origin: URL) async -> FrameWebAuthBootstrapResult {
    let token = secret.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !token.isEmpty else {
      return .tokenMintFailed(reason: "Could not create a vc-frame web token.")
    }
    // POST /command/login. Only the status and Set-Cookie header are relevant.
    var request = URLRequest(url: login)
    request.httpMethod = "POST"
    request.setValue("application/json", forHTTPHeaderField: "Content-Type")
    request.httpBody = try? JSONEncoder().encode(FrameWebLoginRequest(auth_token: token, remember_me: true))
    guard request.httpBody != nil, let (_, response) = await send(request), !Task.isCancelled else {
      return .serviceUnreachable(reason: "Could not reach vc-frame web during login.")
    }
    let code = response.statusCode
    guard code == 200 else {
      return .loginRejected(statusCode: code, message: "vc-frame web rejected authentication (HTTP \(code)).")
    }
    var headers: [String: String] = [:]
    for (key, value) in response.allHeaderFields {
      if let field = key as? String, let text = value as? String { headers[field] = text }
    }
    guard let cookie = FrameWebCookieParser.extractSessionCookie(headers: headers, for: origin) else {
      return .loginRejected(statusCode: code, message: "vc-frame web login did not return a valid session cookie.")
    }
    guard !Task.isCancelled else { return .serviceUnreachable(reason: "vc-frame web login cancelled.") }
    await websiteDataStore.httpCookieStore.setCookie(cookie)
    return .authenticated(cookieName: cookie.name)
  }

  private enum ServiceProbe { case matched, mismatched, unreachable }

  /// GET /info/version may race the service launch owned by AppDelegate.
  private func waitForService(_ url: URL, expectedBinaryVersion: String) async -> ServiceProbe {
    for attempt in 0..<max(0, versionProbeAttempts) {
      if attempt > 0 {
        do { try await Task.sleep(for: versionProbeDelay) } catch { return .unreachable }
      }
      guard !Task.isCancelled else { return .unreachable }
      guard let (data, response) = await send(URLRequest(url: url)), response.statusCode == 200
      else { continue }
      guard data.count <= 256, let body = String(data: data, encoding: .utf8),
        FrameWebLaunch.matchesVersionResponse(body, expectedBinaryVersion: expectedBinaryVersion)
      else { return .mismatched }
      return .matched
    }
    return .unreachable
  }

  private func send(_ request: URLRequest) async -> (Data, HTTPURLResponse)? {
    guard !Task.isCancelled else { return nil }
    var direct = request
    direct.cachePolicy = .reloadIgnoringLocalCacheData
    direct.httpShouldHandleCookies = false
    guard let (data, response) = try? await urlSession.data(for: direct, delegate: directRequest),
      let http = response as? HTTPURLResponse
    else { return nil }
    return (data, http)
  }

  private enum MintError: Error { case unavailable }

  static func defaultExpectedVersion(
    frameBinary: URL, environment: [String: String]
  ) -> @MainActor () async -> String? {
    {
      guard !Task.isCancelled, let stdout = try? await runTokenCommand(
        frameBinary, environment: environment, arguments: FrameWebLaunch.versionArguments())
      else { return nil }
      return FrameWebLaunch.parseBinaryVersion(stdout)
    }
  }

  static func defaultTokenMinter(
    frameBinary: URL, environment: [String: String],
    tokenPrefix: String = FrameWebLaunch.managedTokenPrefix()
  ) -> @MainActor () async throws -> FrameWebMintedToken {
    {
      try Task.checkCancellation()
      let name = FrameWebLaunch.makeUniqueTokenName(prefix: tokenPrefix)
      let stdout = try await runTokenCommand(
        frameBinary, environment: environment, arguments: FrameWebLaunch.createTokenArguments(tokenName: name))
      guard let secret = FrameWebLaunch.parseCreatedTokenOutput(stdout) else {
        // The command succeeded, but no usable secret reached the caller.
        _ = try? await runTokenCommand(
          frameBinary, environment: environment, arguments: FrameWebLaunch.revokeTokenArguments(tokenName: name))
        throw MintError.unavailable
      }
      return FrameWebMintedToken(name: name, secret: secret)
    }
  }

  static func defaultTokenLifecycle(
    frameBinary: URL, environment: [String: String],
    tokenPrefix: String = FrameWebLaunch.managedTokenPrefix()
  ) -> FrameWebTokenLifecycle {
    let revoke: @MainActor (String) async -> Void = { name in
      guard FrameWebLaunch.isManagedTokenName(name, prefix: tokenPrefix) else { return }
      _ = try? await runTokenCommand(
        frameBinary, environment: environment, arguments: FrameWebLaunch.revokeTokenArguments(tokenName: name))
    }
    return FrameWebTokenLifecycle(
      expectedVersion: defaultExpectedVersion(frameBinary: frameBinary, environment: environment),
      mintToken: defaultTokenMinter(frameBinary: frameBinary, environment: environment, tokenPrefix: tokenPrefix),
      cleanupPriorTokens: { keeping in
        guard let stdout = try? await runTokenCommand(
          frameBinary, environment: environment, arguments: FrameWebLaunch.listTokensArguments())
        else { return }
        for name in FrameWebLaunch.parseListedTokenNames(stdout) where name != keeping {
          guard !Task.isCancelled else { return }
          await revoke(name)
        }
      },
      revokeToken: revoke
    )
  }

  // Revocation must still run when cancellation interrupted a login.
  private static func runTokenCommand(
    _ frameBinary: URL, environment: [String: String], arguments: [String]
  ) async throws -> String {
    try await withCheckedThrowingContinuation { continuation in
      DispatchQueue.global(qos: .utility).async {
        let process = Process()
        process.executableURL = frameBinary
        process.arguments = arguments
        process.environment = environment
        process.standardInput = FileHandle.nullDevice
        do {
          try NativeInstallerProcess.run(process, timeout: 5, label: "vc-frame web", onTimeout: { _ in }) {
            [process] result in
            defer { withExtendedLifetime(process) {} }
            guard result.clean, result.terminationStatus == 0, !result.timedOut,
              !result.outputTruncated, !result.pipeDrainTimedOut,
              let stdout = String(data: result.stdout, encoding: .utf8)
            else {
              continuation.resume(throwing: MintError.unavailable)
              return
            }
            continuation.resume(returning: stdout)
          }
        } catch {
          continuation.resume(throwing: MintError.unavailable)
        }
      }
    }
  }
}
