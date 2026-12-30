// Vibecrafted — Command Deck shell
// Created by Vetcoders

import SwiftUI

/// Presentation projection of the session. AppModel projects combined connection truth here.
/// This type does not own endpoint resolution, WebKit, or process lifetime.
enum CommandDeckPhase: String, Equatable, Sendable {
  case bootstrapping
  case connecting
  case online
  case recovering
  case blocked

  var exposesCanvas: Bool { self == .online }

  var statusTitle: LocalizedStringResource {
    switch self {
    case .bootstrapping: "Preparing"
    case .connecting: "Connecting"
    case .online: "Connected"
    case .recovering: "Starting…"
    case .blocked: "Blocked"
    }
  }

  var statusSymbol: String {
    switch self {
    case .bootstrapping: "hourglass"
    case .connecting: "antenna.radiowaves.left.and.right"
    case .online: "link"
    case .recovering: "arrow.triangle.2.circlepath"
    case .blocked: "exclamationmark.octagon.fill"
    }
  }
}

/// Runtime verbs. Owned by the App (console) or the tool tab model; the
/// toolbar and the recovery card only emit them.
enum CommandDeckChromeAction: String, Hashable, Sendable {
  case retryConnection
  case repairRuntime
  case openTerminal
  case openProject
  case requestStopRuntime
  case showDiagnostics
}

/// Runtime maintenance the App is running. `inspecting` is read-only;
/// `installing` means the bundled installer has actually been started.
enum CommandDeckRuntimeWork: Equatable, Sendable {
  case inspecting
  case installing
}

@MainActor
protocol CommandDeckActionHandling: AnyObject {
  func handle(_ action: CommandDeckChromeAction)
}

/// History verbs. Always owned by the window that shows the tab, so a command
/// can only ever move the selected tab and never a sibling.
enum CommandDeckNavigationAction: String, Hashable, Sendable {
  case home
  case back
  case forward
  case openInBrowser
}

@MainActor
protocol CommandDeckNavigationHandling: AnyObject {
  func navigate(_ action: CommandDeckNavigationAction)
}

/// Corner token for the frame projection. Not a sidebar row and not a route.
enum FrameProjectionMark {
  static let label = "vc_"

  static func isSidebarDestination(
    _ destinations: [CommandDeckDestination] = CommandDeckDestination.allCases
  ) -> Bool {
    destinations.contains { destination in
      destination.rawValue == label || destination.title == label || destination.path == label
    }
  }
}

struct CommandDeckPresentation: Equatable, Sendable {
  var phase: CommandDeckPhase
  var problem: CommandDeckProblem?
  var endpointCaption: String?
  var availableActions: Set<CommandDeckChromeAction>
  var runtimeWork: CommandDeckRuntimeWork?

  var exposesCanvas: Bool { phase.exposesCanvas }

  init(
    phase: CommandDeckPhase,
    problem: CommandDeckProblem? = nil,
    endpointCaption: String? = nil,
    availableActions: Set<CommandDeckChromeAction> = [],
    runtimeWork: CommandDeckRuntimeWork? = nil
  ) {
    self.phase = phase
    self.problem = problem
    self.endpointCaption = endpointCaption
    self.availableActions = availableActions
    self.runtimeWork = runtimeWork
  }

  /// The runtime this window needs does not exist yet. No route, document or
  /// frame can answer, so the upgrade owns the whole window.
  var pendingUpgrade: CommandDeckUpgrade? { phase == .blocked ? problem?.upgrade : nil }

  /// The recovery card carries one primary verb for its phase plus the
  /// destructive stop, which the toolbar never shows. Everything else lives
  /// in the toolbar only, so there is exactly one action set per window.
  var recoveryCardActions: Set<CommandDeckChromeAction> {
    let primary: CommandDeckChromeAction = phase == .blocked ? .repairRuntime : .retryConnection
    return availableActions.intersection([primary, .requestStopRuntime])
  }
}

/// Native chrome around an injected product canvas: the window toolbar holds
/// navigation and runtime actions; the content area holds only the
/// canvas and its phase overlay. The App supplies the persistent canvas and
/// the native action handlers.
struct CommandDeckView<Canvas: View>: View {
  let presentation: CommandDeckPresentation
  let canvas: Canvas
  var actions: (any CommandDeckActionHandling)?
  var navigation: WebTabNavigation?
  var navigationHandler: (any CommandDeckNavigationHandling)?
  var openSettings: (() -> Void)? = nil
  var frameOrigin: (() -> URL?)?
  var nativeFrameSpec: (() -> NativeFrameLaunchSpec?)?
  var presentFrame: (() -> Bool)?
  var restoreFrame: (() -> Void)?

  var roster: (any CockpitRosterProviding)? = nil
  var frameSurface: FrameWebSurfaceController? = nil
  var x9busDock: X9BusDockModel? = nil
  var onShellShortcut: ((AppShellShortcut) -> Void)? = nil
  var nativeFrameSupported: Bool = NativeFrameRuntimeCapability.hasGhosttyKit
  var onNativeFrameVisibilityChange: ((Bool) -> Void)? = nil

  @Environment(\.accessibilityReduceMotion) private var reduceMotion

  init(
    presentation: CommandDeckPresentation,
    actions: (any CommandDeckActionHandling)? = nil,
    navigation: WebTabNavigation? = nil,
    navigationHandler: (any CommandDeckNavigationHandling)? = nil,
    // Existing tool tabs still pass this label. Only Settings owns sidebar navigation.
    openPath _: ((String) -> Void)? = nil,
    openSettings: (() -> Void)? = nil,
    frameOrigin: (() -> URL?)? = nil,
    nativeFrameSpec: (() -> NativeFrameLaunchSpec?)? = nil,
    presentFrame: (() -> Bool)? = nil,
    restoreFrame: (() -> Void)? = nil,
    roster: (any CockpitRosterProviding)? = nil,
    frameSurface: FrameWebSurfaceController? = nil,
    x9busDock: X9BusDockModel? = nil,
    onShellShortcut: ((AppShellShortcut) -> Void)? = nil,
    nativeFrameSupported: Bool = NativeFrameRuntimeCapability.hasGhosttyKit,
    onNativeFrameVisibilityChange: ((Bool) -> Void)? = nil,
    @ViewBuilder canvas: () -> Canvas
  ) {
    self.presentation = presentation
    self.actions = actions
    self.navigation = navigation
    self.navigationHandler = navigationHandler
    self.openSettings = openSettings
    self.frameOrigin = frameOrigin
    self.nativeFrameSpec = nativeFrameSpec
    self.presentFrame = presentFrame
    self.restoreFrame = restoreFrame
    self.roster = roster
    self.frameSurface = frameSurface
    self.x9busDock = x9busDock
    self.onShellShortcut = onShellShortcut
    self.nativeFrameSupported = nativeFrameSupported
    self.onNativeFrameVisibilityChange = onNativeFrameVisibilityChange
    self.canvas = canvas()
  }

  var body: some View {
    stage.commandDeckThemed()
  }

  @ViewBuilder
  private var stage: some View {
    if let upgrade = presentation.pendingUpgrade {
      UpgradeWelcomeView(
        upgrade: upgrade,
        isInstalling: presentation.runtimeWork == .installing,
        availableActions: presentation.availableActions,
        actions: actions
      )
    } else {
      shell
    }
  }

  private var shell: some View {
    CommandDeckShell(
      openSettings: openSettings, frameOrigin: frameOrigin,
      nativeFrameSpec: nativeFrameSpec,
      presentFrame: presentFrame, restoreFrame: restoreFrame,
      roster: roster, frameSurface: frameSurface, x9busDock: x9busDock,
      onShellShortcut: onShellShortcut,
      nativeFrameSupported: nativeFrameSupported,
      onNativeFrameVisibilityChange: onNativeFrameVisibilityChange
    ) {
      CommandDeckCanvasStage(
        phase: presentation.phase,
        problem: presentation.problem,
        availableActions: presentation.recoveryCardActions,
        runtimeWork: presentation.runtimeWork,
        actions: actions,
        canvas: canvas
      )
      .animation(
        reduceMotion ? nil : .easeInOut(duration: CommandDeckMetrics.motionDuration),
        value: presentation.phase
      )
      .toolbar {
        CommandDeckToolbar(
          presentation: presentation,
          actions: actions,
          navigation: navigation,
          navigationHandler: navigationHandler
        )
      }
      .accessibilityElement(children: .contain)
      .accessibilityLabel("Command Deck")
    }
  }
}

struct CommandDeckCanvasStage<Canvas: View>: View {
  let phase: CommandDeckPhase
  let problem: CommandDeckProblem?
  let availableActions: Set<CommandDeckChromeAction>
  var runtimeWork: CommandDeckRuntimeWork?
  var actions: (any CommandDeckActionHandling)?
  let canvas: Canvas

  @Environment(\.commandDeckTheme) private var theme

  var body: some View {
    canvas
      .frame(maxWidth: .infinity, maxHeight: .infinity)
      .opacity(phase.exposesCanvas ? 1 : 0)
      .allowsHitTesting(phase.exposesCanvas)
      .accessibilityHidden(!phase.exposesCanvas)
      // Wrapped recovery copy must never increase the document's minimum size.
      .overlay {
        if !phase.exposesCanvas {
          overlay
            .transition(.opacity)
        }
      }
      .background(theme.palette.surface, ignoresSafeAreaEdges: .top)
  }

  @ViewBuilder
  private var overlay: some View {
    switch phase {
    case .bootstrapping, .connecting:
      CommandDeckProgressCover(phase: phase)
    case .recovering, .blocked:
      RecoveryView(
        phase: phase,
        problem: problem,
        availableActions: availableActions,
        runtimeWork: runtimeWork,
        actions: actions
      )
    case .online:
      EmptyView()
    }
  }
}

/// The one chrome. Bridged into the window's unified toolbar, so the selected
/// tab shows one action set at every width. AppKit
/// moves items that do not fit into the toolbar's overflow menu.
struct CommandDeckToolbar: ToolbarContent {
  let presentation: CommandDeckPresentation
  var actions: (any CommandDeckActionHandling)?
  var navigation: WebTabNavigation?
  var navigationHandler: (any CommandDeckNavigationHandling)?

  var body: some ToolbarContent {
    ToolbarItemGroup(placement: .primaryAction) {
      if shows(.openProject), navigation?.currentURL?.path == "/" {
        Button("Open project", systemImage: "folder") { actions?.handle(.openProject) }
          .labelStyle(.titleAndIcon)
          .help("Choose a project folder and open or rejoin its workspace.")
      }
      if shows(.retryConnection), presentation.phase != .online {
        Button("Try Again", systemImage: "arrow.clockwise") { actions?.handle(.retryConnection) }
          .keyboardShortcut("r", modifiers: .command)
          .help("Try Again (⌘R). Connects to the server again.")
      }
      if shows(.repairRuntime), presentation.phase != .online {
        Button("Reinitialize", systemImage: "wrench.and.screwdriver") { actions?.handle(.repairRuntime) }
          .keyboardShortcut("r", modifiers: [.command, .shift])
          .help("Reinitialize (⇧⌘R). Sets the server up again from the installed copy.")
      }
      if shows(.openTerminal) && !NativeFrameRuntimeCapability.hasGhosttyKit {
        Button("Open Terminal", systemImage: "terminal") { actions?.handle(.openTerminal) }
          .keyboardShortcut("t", modifiers: [.command, .option])
          .help("Open Terminal (⌥⌘T). Opens the generation-owned terminal; closing it does not stop the runtime.")
      }
      if let navigationHandler, navigation?.currentURL.map({ $0.scheme == "http" || $0.scheme == "https" }) == true {
        Button("Open in Browser", systemImage: "safari") { navigationHandler.navigate(.openInBrowser) }
          .help("Open in Browser. Opens this tab's current page in the system browser.")
      }
    }
  }

  private func shows(_ action: CommandDeckChromeAction) -> Bool {
    actions != nil && presentation.availableActions.contains(action)
  }
}

private struct CommandDeckProgressCover: View {
  let phase: CommandDeckPhase

  @Environment(\.commandDeckTheme) private var theme

  var body: some View {
    VStack(spacing: 12) {
      ProgressView()
        .controlSize(.regular)
        .tint(theme.palette.amber)
        .accessibilityLabel(phase == .bootstrapping ? "Preparing the command deck" : "Connecting to the runtime")
      Text(phase.statusTitle)
        .font(.headline)
        .foregroundStyle(theme.palette.ink)
      Text(phase == .bootstrapping
        ? "Resolving the installed runtime. Closing this window does not stop it."
        : "Waiting for the product canvas. Workspaces open here once connected.")
        .font(.body)
        .foregroundStyle(theme.palette.muted)
        .multilineTextAlignment(.center)
        .fixedSize(horizontal: false, vertical: true)
    }
    .padding(CommandDeckMetrics.overlayPadding)
    .frame(maxWidth: CommandDeckMetrics.overlayMaxWidth)
    .frame(maxWidth: .infinity, maxHeight: .infinity)
    .background(theme.palette.surface, ignoresSafeAreaEdges: .top)
    .accessibilityElement(children: .combine)
  }
}

#Preview("Connecting") {
  CommandDeckView(
    presentation: CommandDeckPresentation(phase: .connecting)
  ) {
    Color.clear
  }
  .frame(width: 760, height: 480)
}

#Preview("Recovering") {
  CommandDeckView(
    presentation: CommandDeckPresentation(
      phase: .recovering,
      problem: CommandDeckProblem(
        title: "Server unavailable",
        summary: "The caretaker did not expose a reachable endpoint.",
        receipt: "generation unknown"
      ),
      availableActions: [.retryConnection, .repairRuntime, .openTerminal]
    )
  ) {
    Color.clear
  }
  .frame(width: 760, height: 480)
}

#Preview("Update available") {
  CommandDeckView(
    presentation: CommandDeckPresentation(
      phase: .blocked,
      problem: CommandDeckProblem(
        title: "Update Available", summary: "",
        upgrade: CommandDeckUpgrade(installed: "4.7.0+gf5da867e", target: "4.7.1")),
      availableActions: [.repairRuntime, .showDiagnostics]
    )
  ) {
    Color.clear
  }
  .frame(width: 760, height: 480)
}

#Preview("Online") {
  CommandDeckView(
    presentation: CommandDeckPresentation(
      phase: .online,
      endpointCaption: "runtime endpoint",
      availableActions: [.openTerminal]
    )
  ) {
    Rectangle().fill(.secondary.opacity(0.12))
  }
  .frame(width: 760, height: 480)
}
