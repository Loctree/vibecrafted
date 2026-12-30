import Foundation
import WebKit

enum FrameWebCookieParser {
  static func extractSessionCookie(headers: [String: String], for origin: URL) -> HTTPCookie? {
    guard let expected = WebRuntimeOrigin(url: origin) else { return nil }
    // Foundation can normalize or discard a Domain attribute during parsing.
    for (field, value) in headers where field.lowercased() == "set-cookie" {
      for attribute in value.split(separator: ";").dropFirst() {
        let pair = attribute.split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false)
        guard pair[0].trimmingCharacters(in: .whitespaces).lowercased() == "domain" else { continue }
        guard pair.count == 2, matches(pair[1].trimmingCharacters(in: .whitespaces), host: expected.host)
        else { return nil }
      }
    }
    return HTTPCookie.cookies(withResponseHeaderFields: headers, for: origin).first {
      isSessionCookie($0, for: expected)
    }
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
  private let mintToken: @MainActor () async throws -> String
  private let versionProbeAttempts: Int
  private let versionProbeDelay: Duration
  private let directRequest = FrameWebDirectRequest()

  init(
    websiteDataStore: WKWebsiteDataStore = .default(),
    urlSession: URLSession = {
      let config = URLSessionConfiguration.ephemeral
      config.httpCookieAcceptPolicy = .never
      config.httpShouldSetCookies = false
      config.timeoutIntervalForRequest = 5
      return URLSession(configuration: config)
    }(),
    mintToken: @MainActor @escaping () async throws -> String,
    versionProbeAttempts: Int = 20,
    versionProbeDelay: Duration = .milliseconds(150)
  ) {
    self.websiteDataStore = websiteDataStore
    self.urlSession = urlSession
    self.mintToken = mintToken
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

    let unreachable = FrameWebAuthBootstrapResult.serviceUnreachable(
      reason: "vc-frame web is not reachable at \(expected.scheme)://\(expected.host):\(expected.port).")
    guard await waitForService(version), !Task.isCancelled else { return unreachable }

    // GET /api/fleet/status proves that a stored cookie survived the service restart.
    let store = websiteDataStore.httpCookieStore
    let cookies = await store.allCookies()
    if let cookie = cookies.first(where: { FrameWebCookieParser.isSessionCookie($0, for: expected) }) {
      var probe = URLRequest(url: status)
      probe.setValue("session_token=\(cookie.value)", forHTTPHeaderField: "Cookie")
      if await send(probe)?.statusCode == 200 { return .alreadyAuthenticated }
    }

    guard !Task.isCancelled else { return unreachable }
    guard let token = try? await mintToken().trimmingCharacters(in: .whitespacesAndNewlines),
      !token.isEmpty else {
      return .tokenMintFailed(reason: "Could not create a vc-frame web token.")
    }

    // POST /command/login. Only the status and Set-Cookie header are relevant.
    var request = URLRequest(url: login)
    request.httpMethod = "POST"
    request.setValue("application/json", forHTTPHeaderField: "Content-Type")
    request.httpBody = try? JSONEncoder().encode(FrameWebLoginRequest(auth_token: token, remember_me: true))
    guard request.httpBody != nil, let response = await send(request), !Task.isCancelled else {
      return unreachable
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
    await store.setCookie(cookie)
    return .authenticated(cookieName: cookie.name)
  }

  /// GET /info/version may race the service launch owned by AppDelegate.
  private func waitForService(_ url: URL) async -> Bool {
    for attempt in 0..<max(0, versionProbeAttempts) {
      if attempt > 0 {
        do { try await Task.sleep(for: versionProbeDelay) } catch { return false }
      }
      guard !Task.isCancelled else { return false }
      if let response = await send(URLRequest(url: url)) {
        return response.statusCode == 200
      }
    }
    return false
  }

  private func send(_ request: URLRequest) async -> HTTPURLResponse? {
    guard !Task.isCancelled else { return nil }
    var direct = request
    direct.cachePolicy = .reloadIgnoringLocalCacheData
    direct.httpShouldHandleCookies = false
    guard let (_, response) = try? await urlSession.data(for: direct, delegate: directRequest)
    else { return nil }
    return response as? HTTPURLResponse
  }

  private enum MintError: Error { case unavailable }

  static func defaultTokenMinter(
    frameBinary: URL, environment: [String: String]
  ) -> @MainActor () async throws -> String {
    {
      try Task.checkCancellation()
      return try await withCheckedThrowingContinuation { continuation in
        DispatchQueue.global(qos: .utility).async {
          let process = Process()
          process.executableURL = frameBinary
          process.arguments = FrameWebLaunch.createTokenArguments()
          process.environment = environment
          process.standardInput = FileHandle.nullDevice
          do {
            // Reuse the native pipe drains, termination handler and timeout.
            try NativeInstallerProcess.run(process, timeout: 5, label: "vc-frame web", onTimeout: { _ in }) {
              [process] result in
              defer { withExtendedLifetime(process) {} }
              guard result.clean, result.terminationStatus == 0, !result.timedOut,
                !result.outputTruncated, !result.pipeDrainTimedOut,
                let stdout = String(data: result.stdout, encoding: .utf8),
                let token = FrameWebLaunch.parseCreatedTokenOutput(stdout)
              else {
                continuation.resume(throwing: MintError.unavailable)
                return
              }
              continuation.resume(returning: token)
            }
          } catch {
            continuation.resume(throwing: MintError.unavailable)
          }
        }
      }
    }
  }
}
