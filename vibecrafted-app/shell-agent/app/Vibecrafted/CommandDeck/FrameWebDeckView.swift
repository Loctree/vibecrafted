import AppKit
import Observation
import SwiftUI
import WebKit

@MainActor
@Observable
final class FrameWebSurfaceController: TerminalSurface {
  let backendKind: TerminalSurfaceBackendKind = .frameWeb
  let session: WebConsoleSession
  private(set) var phase: TerminalSurfacePhase = .idle
  private(set) var activeSessionName: String?
  private(set) var currentOrigin: URL?
  private(set) var focusRequestCount: UInt64 = 0

  @ObservationIgnored private let bootstrapper: FrameWebAuthBootstrapper
  @ObservationIgnored private var bootstrapTask: Task<Void, Never>?
  @ObservationIgnored private var generation: UInt64 = 0
  @ObservationIgnored private var navigationGeneration: UInt64?
  @ObservationIgnored private var pendingFocusReturn = false

  init(
    websiteDataStore: WKWebsiteDataStore = FrameWebAuthBootstrapper.persistentWebsiteDataStore(),
    bootstrapper: FrameWebAuthBootstrapper
  ) {
    self.bootstrapper = bootstrapper
    self.session = WebConsoleSession(role: .tool, websiteDataStore: websiteDataStore, drawsBackground: false)
    session.events.stateDidChange = { [weak self] state in
      // The previous document can finish while a new origin is authenticating.
      guard let self, self.navigationGeneration == self.generation else { return }
      switch state {
      case .idle: self.phase = .idle
      case .loading(let url): self.phase = .loading(url)
      case .loaded(let url):
        self.phase = .ready(url)
        if self.pendingFocusReturn {
          self.pendingFocusReturn = false
          self.session.webView.window?.makeFirstResponder(self.session.webView)
        }
      case .failed(_, let reason), .interrupted(let reason): self.phase = .failed(reason: reason)
      }
    }
  }

  deinit { bootstrapTask?.cancel() }

  func connect(origin: URL, sessionName: String?) {
    beginConnection(origin: origin, sessionName: sessionName, returnFocus: false)
  }

  private func beginConnection(origin: URL, sessionName: String?, returnFocus: Bool) {
    cancelBootstrap()
    pendingFocusReturn = returnFocus
    if WebRuntimeOrigin(url: origin) != nil { currentOrigin = origin }
    // The service root creates a new session. Wait for an explicit target.
    guard let sessionName else {
      activeSessionName = nil
      phase = .idle
      return
    }
    guard let target = FrameWebLaunch.sessionURL(origin: origin, sessionName: sessionName) else {
      activeSessionName = nil
      phase = .failed(reason: "Invalid vc-frame session target.")
      return
    }
    let gen = generation
    activeSessionName = sessionName
    phase = .authenticating
    bootstrapTask = Task { @MainActor [weak self, bootstrapper] in
      let outcome = await bootstrapper.bootstrap(origin: origin)
      guard let self, self.generation == gen, !Task.isCancelled else { return }
      self.bootstrapTask = nil
      switch outcome {
      case .alreadyAuthenticated, .authenticated:
        self.show(target)
      case .serviceUnreachable(let reason), .tokenMintFailed(let reason), .loginRejected(_, let reason):
        self.phase = .failed(reason: reason)
      }
    }
  }

  func focusSession(_ sessionName: String) {
    guard let origin = currentOrigin else { return }
    guard let target = FrameWebLaunch.sessionURL(origin: origin, sessionName: sessionName) else {
      cancelBootstrap()
      phase = .failed(reason: "Invalid vc-frame session name.")
      return
    }
    focusRequestCount &+= 1
    guard hasEndpoint(for: origin) else {
      connect(origin: origin, sessionName: sessionName)
      return
    }
    cancelBootstrap()
    activeSessionName = sessionName
    show(target)
  }

  func reconnect() {
    guard let origin = currentOrigin else { return }
    guard let activeSessionName else {
      cancelBootstrap()
      phase = .idle
      return
    }
    beginConnection(origin: origin, sessionName: activeSessionName, returnFocus: true)
  }

  private func cancelBootstrap() {
    pendingFocusReturn = false
    bootstrapTask?.cancel()
    bootstrapTask = nil
    generation &+= 1
  }

  private func hasEndpoint(for url: URL) -> Bool {
    session.appliedEndpoint != nil && session.runtimeOrigin == WebRuntimeOrigin(url: url)
  }

  private func show(_ target: URL) {
    navigationGeneration = generation
    phase = .loading(target)
    if hasEndpoint(for: target) {
      session.navigate(path: target.path)
    } else {
      session.present(service: target)
    }
  }
}

extension TerminalKeyModifiers {
  init(nsEventFlags flags: NSEvent.ModifierFlags) {
    self = []
    if flags.contains(.command) { insert(.command) }
    if flags.contains(.shift) { insert(.shift) }
    if flags.contains(.control) { insert(.control) }
    if flags.contains(.option) { insert(.option) }
  }
}

/// A background view tracks window attachment without reparenting the web view.
private struct TerminalShortcutHostView: NSViewRepresentable {
  let terminal: NSView
  let onShellShortcut: (AppShellShortcut) -> Void

  func makeNSView(context: Context) -> TerminalShortcutContainerView {
    let view = TerminalShortcutContainerView()
    updateNSView(view, context: context)
    return view
  }

  func updateNSView(_ view: TerminalShortcutContainerView, context: Context) {
    view.terminal = terminal
    view.onShellShortcut = onShellShortcut
  }

  static func dismantleNSView(_ view: TerminalShortcutContainerView, coordinator: ()) {
    view.removeMonitor()
  }
}

private final class TerminalShortcutContainerView: NSView {
  weak var terminal: NSView?
  var onShellShortcut: ((AppShellShortcut) -> Void)?
  private var monitor: Any?

  override func viewWillMove(toWindow newWindow: NSWindow?) {
    removeMonitor()
    super.viewWillMove(toWindow: newWindow)
  }

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    guard window != nil, monitor == nil else { return }
    monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
      guard let self else { return event }
      let number = event.windowNumber
      let key = event.charactersIgnoringModifiers ?? ""
      let flags = TerminalKeyModifiers(nsEventFlags: event.modifierFlags)
      // Local monitors run synchronously in AppKit's event dispatch. Keep
      // the event itself in this callback and return only a handling decision.
      let handled = MainActor.assumeIsolated {
        guard let window = self.window, window.windowNumber == number,
          let terminal = self.terminal, terminal.window === window,
          let responder = window.firstResponder as? NSView,
          responder === terminal || responder.isDescendant(of: terminal)
        else { return false }
        let target = TerminalKeyboardFocusPolicy.route(charactersIgnoringModifiers: key, modifiers: flags)
        guard case .appShell(let shortcut) = target, let onShellShortcut = self.onShellShortcut else { return false }
        onShellShortcut(shortcut)
        return true
      }
      return handled ? nil : event
    }
  }

  func removeMonitor() {
    guard let monitor else { return }
    NSEvent.removeMonitor(monitor)
    self.monitor = nil
  }
}

struct FrameWebDeckView: View {
  static let terminalCanvasBackground = Color(red: 0.11, green: 0.11, blue: 0.13)

  let controller: FrameWebSurfaceController
  let onShellShortcut: (AppShellShortcut) -> Void

  var body: some View {
    ZStack {
      Self.terminalCanvasBackground.ignoresSafeArea()
      WebConsoleHost(session: controller.session)
        .background {
          TerminalShortcutHostView(terminal: controller.session.webView, onShellShortcut: onShellShortcut)
            .allowsHitTesting(false)
        }
      switch controller.phase {
      case .startingService, .authenticating:
        ProgressView(controller.phase == .startingService ? "Starting Frame…" : "Signing in to Frame…")
          .padding()
          .background(.regularMaterial)
      case .failed(let reason):
        VStack(spacing: 12) {
          Text(reason).multilineTextAlignment(.center)
          Button("Retry") { controller.reconnect() }
        }
        .padding()
        .background(.regularMaterial)
      case .idle, .loading, .ready:
        EmptyView()
      }
    }
  }
}
