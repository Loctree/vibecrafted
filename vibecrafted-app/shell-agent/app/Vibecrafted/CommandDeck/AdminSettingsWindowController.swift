// Vibecrafted — Settings & Admin
// Created by Vetcoders

import AppKit
import Observation
import SwiftUI
import WebKit

@MainActor
@Observable
final class AdminSettingsModel: CommandDeckActionHandling {
  var selectedDestination: CommandDeckDestination = .settings
  private(set) var webState: WebConsoleLoadState = .idle
  private var hasLoadedOnce = false
  var unavailableReason: String?
  @ObservationIgnored var retry: @MainActor () -> Void = {}

  func receiveWebState(_ value: WebConsoleLoadState) {
    webState = value
    switch value {
    case .loaded(let url):
      hasLoadedOnce = true
      if let destination = CommandDeckDestination.allCases.first(where: { $0.path == url.path }) {
        selectedDestination = destination
      }
    case .loading: break
    // Endpoint loss sends idle. Keep the previous document covered until reconnect finishes.
    case .idle, .failed, .interrupted: hasLoadedOnce = false
    }
  }

  var presentation: CommandDeckPresentation {
    let title = selectedDestination.title
    let phase: CommandDeckPhase
    var problem: CommandDeckProblem?
    if let unavailableReason {
      phase = .recovering
      problem = CommandDeckProblem(title: "\(title) is unavailable", summary: "\(unavailableReason)")
    } else {
      switch webState {
      case .idle: phase = .connecting
      case .loading: phase = hasLoadedOnce ? .online : .connecting
      case .loaded: phase = .online
      case .failed(_, let reason), .interrupted(let reason):
        phase = .recovering
        problem = CommandDeckProblem(title: "\(title) cannot load", summary: "\(reason)")
      }
    }
    return CommandDeckPresentation(
      phase: phase, problem: problem, endpointCaption: title,
      availableActions: unavailableReason == nil ? [.retryConnection] : [])
  }

  func handle(_ action: CommandDeckChromeAction) {
    if action == .retryConnection { retry() }
  }
}

@MainActor
final class AdminSettingsWindowController: NSWindowController, NSWindowDelegate, CommandDeckNavigationHandling {
  let session: WebConsoleSession
  let model = AdminSettingsModel()
  private let openExternally: @MainActor (URL) -> Void
  private var hasAppliedEndpoint = false

  init(
    frameAutosaveName: String? = "VibecraftedAdminSettings",
    websiteDataStore: WKWebsiteDataStore = .default(),
    openExternally: @escaping @MainActor (URL) -> Void = { NSWorkspace.shared.open($0) },
    openInTab: @escaping @MainActor (URL, WebTabRole) -> Void = { _, _ in },
    navigationBlocked: @escaping @MainActor (URL?, String) -> Void = { _, _ in },
    downloadFinished: @escaping @MainActor (URL) -> Void = { NSWorkspace.shared.activateFileViewerSelecting([$0]) },
    downloadFailed: @escaping @MainActor (String) -> Void = { _ in }
  ) {
    session = WebConsoleSession(role: .console, websiteDataStore: websiteDataStore)
    self.openExternally = openExternally
    let window = CommandDeckWindowFactory.makeWindow(
      title: "Settings & Admin", frameAutosaveName: frameAutosaveName, tabbingMode: .disallowed)
    super.init(window: window)
    window.delegate = self
    model.retry = { [weak session] in session?.retry() }
    session.events.stateDidChange = { [weak model] state in model?.receiveWebState(state) }
    session.events.openExternally = openExternally
    session.events.openInTab = openInTab
    session.events.navigationBlocked = navigationBlocked
    session.events.downloadFinished = downloadFinished
    session.events.downloadFailed = downloadFailed
    CommandDeckWindowFactory.mount(
      AdminSettingsView(
        model: model, session: session, navigationHandler: self,
        openPath: { [weak self] path in self?.openAdminPath(path) }),
      in: window)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use the App-owned settings initializer") }

  func apply(endpoint: URL?) {
    guard let endpoint else {
      session.apply(endpoint: nil)
      model.unavailableReason = hasAppliedEndpoint ? "The runtime endpoint is no longer available." : nil
      return
    }
    model.unavailableReason = nil
    if !hasAppliedEndpoint {
      hasAppliedEndpoint = true
      session.apply(endpoint: endpoint, route: model.selectedDestination.path,
        home: .route(CommandDeckDestination.settings.path))
    } else {
      session.apply(endpoint: endpoint)
    }
  }

  func present(destination: CommandDeckDestination? = nil) {
    if let destination {
      model.selectedDestination = destination
      session.navigate(path: destination.path)
    }
    showWindow(nil)
    window?.makeKeyAndOrderFront(nil)
  }

  func openAdminPath(_ path: String) {
    if let destination = CommandDeckDestination.allCases.first(where: { $0.path == path }) {
      model.selectedDestination = destination
    }
    session.navigate(path: path)
  }

  func navigate(_ action: CommandDeckNavigationAction) {
    switch action {
    case .home: present(destination: .settings)
    case .back: session.goBack()
    case .forward: session.goForward()
    case .openInBrowser:
      guard let url = session.navigation.currentURL, url.scheme == "http" || url.scheme == "https" else { return }
      openExternally(url)
    }
  }

  func windowWillClose(_ notification: Notification) {
    lifecycleLog("window.hide owner=admin-settings reason=close session=retained")
  }
}

@MainActor
private struct AdminSettingsView: View {
  let model: AdminSettingsModel
  let session: WebConsoleSession
  weak var navigationHandler: (any CommandDeckNavigationHandling)?
  let openPath: (String) -> Void
  @State private var columnVisibility = NavigationSplitViewVisibility.all

  private var selectionBinding: Binding<CommandDeckDestination?> {
    Binding(
      get: { model.selectedDestination },
      set: { destination in
        guard let destination, destination != model.selectedDestination else { return }
        openPath(destination.path)
      })
  }

  var body: some View {
    let presentation = model.presentation
    NavigationSplitView(columnVisibility: $columnVisibility) {
      CommandDeckSidebar(selection: selectionBinding, phase: presentation.phase)
        .navigationSplitViewColumnWidth(min: 180, ideal: 220, max: 280)
    } detail: {
      CommandDeckCanvasStage(
        phase: presentation.phase, problem: presentation.problem,
        availableActions: presentation.recoveryCardActions, runtimeWork: presentation.runtimeWork,
        actions: model, canvas: WebConsoleHost(session: session))
        .navigationTitle(model.selectedDestination.title)
        .toolbarRole(.editor)
        .toolbar {
          CommandDeckToolbar(
            presentation: presentation, actions: model,
            navigation: session.navigation, navigationHandler: navigationHandler)
        }
    }
    .onChange(of: session.navigation.currentURL?.path) { _, path in
      guard !session.navigation.isLoading, path == session.navigation.currentURL?.path else { return }
      // History and web links update the highlight without starting another load.
      if let destination = CommandDeckDestination.allCases.first(where: { $0.path == path }) {
        model.selectedDestination = destination
      }
    }
    .onReceive(NotificationCenter.default.publisher(for: .commandDeckToggleSidebar)) { _ in
      guard session.webView.window?.isKeyWindow == true else { return }
      columnVisibility = columnVisibility == .detailOnly ? .all : .detailOnly
    }
    .background(BrowserToolbarStripper())
    .commandDeckThemed()
  }
}
