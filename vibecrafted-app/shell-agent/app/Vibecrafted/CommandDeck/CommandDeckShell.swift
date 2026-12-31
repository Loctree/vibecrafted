// Vibecrafted — cockpit workspace
// Created by Vetcoders

import AppKit
import SwiftUI

extension Notification.Name {
  static let commandDeckToggleTerminal = Notification.Name("io.vetcoders.vibecrafted.toggle-terminal")
  static let commandDeckOpenTerminal = Notification.Name("io.vetcoders.vibecrafted.open-terminal")
  static let commandDeckToggleSidebar = Notification.Name("io.vetcoders.vibecrafted.toggle-sidebar")
}

struct CommandDeckShell<Workspace: View>: View {
  var openSettings: (() -> Void)?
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
  @ViewBuilder var workspace: () -> Workspace

  @State private var rosterVisibility: NavigationSplitViewVisibility = .all
  @State private var x9busDockVisible = true
  @State private var showingWebConsole = false
  @State private var windowAnchor = NSView(frame: .zero)
  @State private var projectingFrame = false
  @State private var shellRequest = 0
  @State private var mountedNativeFrameSpec: NativeFrameLaunchSpec?
  @Environment(\.commandDeckTheme) private var theme

  var body: some View {
    if roster == nil && x9busDock == nil && frameSurface == nil {
      fullWidthShell
    } else {
      cockpit
    }
  }

  private var frameSurfaceActive: Bool {
    guard let frameSurface else { return false }
    return frameSurface.currentOrigin != nil || frameSurface.phase != .idle
  }

  private var cockpit: some View {
    cockpitObserved
      .onReceive(NotificationCenter.default.publisher(for: .commandDeckToggleTerminal)) { note in
        handleToggleTerminal(note)
      }
      .onReceive(NotificationCenter.default.publisher(for: .commandDeckOpenTerminal)) { note in
        handleOpenTerminal(note)
      }
      .onReceive(NotificationCenter.default.publisher(for: .commandDeckToggleSidebar)) { note in
        guard targetsThisWindow(note) else { return }
        handleShortcut(.toggleSidebar)
      }
  }

  private var cockpitContent: some View {
    Group {
      if let roster {
        NavigationSplitView(columnVisibility: $rosterVisibility) {
          SingleFocusRosterRail(roster: roster, onRevealFrame: {
            if frameSurfaceActive && showingWebConsole { showingWebConsole = false }
          })
          .navigationSplitViewColumnWidth(min: 180, ideal: 210, max: 260)
        } detail: {
          cockpitDetail
        }
      } else {
        cockpitDetail
      }
    }
  }

  private var showNativeFrameToolbar: Bool {
    showingNativeFrame || (!frameSurfaceActive && nativeFrameSupported && nativeFrameSpec != nil)
  }

  @ToolbarContentBuilder
  private var cockpitToolbar: some ToolbarContent {
    cockpitFrameToolbar
    x9busToolbar
    settingsToolbar
  }

  @ToolbarContentBuilder
  private var cockpitFrameToolbar: some ToolbarContent {
    if showNativeFrameToolbar {
      nativeFrameToolbar
    } else if frameSurfaceActive {
      webConsoleToolbar
    }
  }

  @ToolbarContentBuilder
  private var webConsoleToolbar: some ToolbarContent {
    ToolbarItem(placement: .primaryAction) {
      webConsoleToggleButton
    }
  }

  @ToolbarContentBuilder
  private var x9busToolbar: some ToolbarContent {
    if x9busDock != nil {
      ToolbarItem(placement: .primaryAction) {
        x9busToggleButton
      }
    }
  }

  private var webConsoleToggleButton: some View {
    let title: LocalizedStringKey = showingWebConsole ? "Frame" : "Dashboard"
    let icon = showingWebConsole ? "terminal" : "rectangle.grid.2x2"
    return Button(title, systemImage: icon) {
      showingWebConsole.toggle()
    }
    .help("Toggle Dashboard and Terminal (⌃⌘J)")
  }

  private var x9busToggleButton: some View {
    let helpText: LocalizedStringKey = x9busDockVisible ? "Hide x9bus" : "Show x9bus"
    return Button("Toggle x9bus", systemImage: "bubble.left.and.bubble.right") {
      x9busDockVisible.toggle()
    }
    .labelStyle(.iconOnly)
    .help(helpText)
    .accessibilityIdentifier("cockpit-toggle-x9bus-button")
  }

  private var cockpitChrome: some View {
    cockpitContent
      .background(BrowserToolbarStripper(anchor: windowAnchor))
      .navigationTitle("Vibecrafted")
      .toolbarRole(.editor)
      .toolbar { cockpitToolbar }
  }

  private var cockpitObserved: some View {
    cockpitChrome
      .onChange(of: roster?.selectedAgent, initial: true) { _, agent in
        if roster != nil { x9busDock?.focus(agent: agent) }
      }
      .onChange(of: frameSurface?.activeSessionName) { _, newValue in
        if newValue != nil && showingWebConsole { showingWebConsole = false }
      }
      .onChange(of: frameSurface?.focusRequestCount) { _, _ in
        if showingWebConsole { showingWebConsole = false }
      }
      .onChange(of: showingNativeFrame, initial: true) { _, visible in
        onNativeFrameVisibilityChange?(visible)
      }
  }

  private func handleToggleTerminal(_ note: Notification) {
    guard targetsThisWindow(note) else { return }
    if showingNativeFrame {
      restoreDashboardFromFrame()
    } else if frameSurfaceActive {
      showingWebConsole.toggle()
    } else if nativeFrameSpec != nil {
      if projectingFrame { restoreDashboardFromFrame() } else { activateFrame() }
    }
  }

  private func handleOpenTerminal(_ note: Notification) {
    guard targetsThisWindow(note) else { return }
    if showingNativeFrame {
      return
    } else if frameSurfaceActive {
      showingWebConsole = false
    } else if !projectingFrame && nativeFrameSpec != nil {
      activateFrame()
    }
  }

  private func targetsThisWindow(_ notification: Notification) -> Bool {
    guard let window = windowAnchor.window else { return false }
    if let target = notification.object as? NSWindow { return target === window }
    return window.isKeyWindow
  }

  private var cockpitDetail: some View {
    HSplitView {
      nativeWorkspace()
        .frame(minWidth: 420, maxWidth: .infinity, maxHeight: .infinity)
        .layoutPriority(1)
      if let x9busDock, x9busDockVisible {
        X9BusDockView(model: x9busDock, onCollapse: { x9busDockVisible = false })
          .frame(minWidth: 260, idealWidth: 340, maxWidth: 480, maxHeight: .infinity)
      }
    }
  }

  private func nativeWorkspace(showUnavailableMark: Bool = false) -> some View {
    // Keep the native surface mounted across dashboard route and visibility changes.
    ZStack {
      Group {
        if frameSurfaceActive, let frameSurface, !showingWebConsole {
          FrameWebDeckView(controller: frameSurface, onShellShortcut: handleShortcut)
        } else {
          VStack(spacing: 0) {
            if !frameSurfaceActive && projectingFrame && mountedNativeFrameSpec == nil {
              FrameProjectionBar(onBack: restoreDashboardFromFrame)
            }
            workspace()
              .safeAreaInset(edge: .bottom, alignment: .trailing, spacing: 0) {
                if !frameSurfaceActive && !projectingFrame && (showUnavailableMark || frameAvailable) {
                  FrameProjectionMarkButton(available: frameAvailable, present: activateFrame)
                    .padding(.trailing, 16)
                    .padding(.bottom, 12)
                    .padding(.top, 4)
                }
              }
          }
        }
      }
      .opacity(showingNativeFrame ? 0 : 1)
      .allowsHitTesting(!showingNativeFrame)
      .accessibilityHidden(showingNativeFrame)
      if let spec = mountedNativeFrameSpec {
        NativeFrameDeckView(spec: spec, visible: showingNativeFrame,
          shellRequest: shellRequest, onBack: restoreDashboardFromFrame)
          .background(NativeFrameMountAnchor())
          .opacity(showingNativeFrame ? 1 : 0)
          .allowsHitTesting(showingNativeFrame)
          .accessibilityHidden(!showingNativeFrame)
          .disabled(!showingNativeFrame)
      }
    }
  }

  private func handleShortcut(_ shortcut: AppShellShortcut) {
    switch shortcut {
    case .switchAgent(let channel):
      roster?.selectAgent(channel: channel)
      if frameSurfaceActive && showingWebConsole { showingWebConsole = false }
    case .toggleSidebar:
      rosterVisibility = rosterVisibility == .detailOnly ? .all : .detailOnly
    case .openSettings:
      openSettings?()
    case .closeWindow:
      NSApp.keyWindow?.performClose(nil)
    case .toggleCodeDiff:
      onShellShortcut?(shortcut)
    case .newTab, .nextTab, .previousTab:
      if let onShellShortcut {
        onShellShortcut(shortcut)
      } else if shortcut == .newTab {
        NSApp.sendAction(#selector(NSResponder.newWindowForTab(_:)), to: nil, from: nil)
      } else if shortcut == .nextTab {
        NSApp.keyWindow?.selectNextTab(nil)
      } else {
        NSApp.keyWindow?.selectPreviousTab(nil)
      }
    }
  }

  private var fullWidthShell: some View {
    nativeWorkspace(showUnavailableMark: true)
      .onChange(of: showingNativeFrame, initial: true) { _, visible in
        onNativeFrameVisibilityChange?(visible)
      }
      .onReceive(NotificationCenter.default.publisher(for: .commandDeckToggleTerminal)) { _ in
        guard nativeFrameSpec != nil else { return }
        if projectingFrame { restoreDashboardFromFrame() } else { activateFrame() }
      }
      .onReceive(NotificationCenter.default.publisher(for: .commandDeckOpenTerminal)) { _ in
        if !projectingFrame && nativeFrameSpec != nil { activateFrame() }
      }
      .background(BrowserToolbarStripper())
      .background(theme.palette.surface, ignoresSafeAreaEdges: .top)
      .navigationTitle("Vibecrafted")
      .toolbarRole(.editor)
      .toolbar {
        if nativeFrameSupported && nativeFrameSpec != nil {
          nativeFrameToolbar
        }
        settingsToolbar
      }
  }

  @ToolbarContentBuilder
  private var nativeFrameToolbar: some ToolbarContent {
    ToolbarItem(placement: .primaryAction) {
      nativeFramePrimaryButton
    }
    if !projectingFrame {
      ToolbarItem(placement: .primaryAction) {
        nativeFrameNewShellButton
      }
    }
  }

  private var nativeFramePrimaryButton: some View {
    let title: LocalizedStringKey = projectingFrame ? "Dashboard" : "Terminal"
    let icon = projectingFrame ? "rectangle.grid.2x2" : "terminal"
    return Button(title, systemImage: icon) {
      if projectingFrame { restoreDashboardFromFrame() } else { activateFrame() }
    }
    .disabled(!projectingFrame && !frameAvailable)
    .help("Toggle Dashboard and Terminal (⌃⌘J)")
  }

  private var nativeFrameNewShellButton: some View {
    Button("New Shell", systemImage: "plus.rectangle") {
      shellRequest += 1
      activateFrame()
    }
    .disabled(nativeFrameSpec?() == nil)
    .help("Open a login shell directly, without starting vc-frame")
  }

  @ToolbarContentBuilder
  private var settingsToolbar: some ToolbarContent {
    if openSettings != nil {
      ToolbarItem(placement: .primaryAction) {
        settingsButton
      }
    }
  }

  private var settingsButton: some View {
    Button("Settings", systemImage: "gearshape") { openSettings?() }
      .help("Settings & Admin (⌘,)")
      .accessibilityIdentifier("command-deck-settings-button")
  }

  private var frameAvailable: Bool {
    if nativeFrameSupported { return nativeFrameSpec?() != nil }
    return frameOrigin?() != nil
  }

  private var showingNativeFrame: Bool {
    projectingFrame && mountedNativeFrameSpec != nil
  }

  private func activateFrame() {
    if nativeFrameSupported {
      guard let spec = nativeFrameSpec?() else { return }
      if mountedNativeFrameSpec != spec {
        mountedNativeFrameSpec = spec
      }
      projectingFrame = true
      return
    }

    guard frameOrigin?() != nil else { return }
    guard presentFrame?() == true else { return }
    projectingFrame = true
  }

  private func restoreDashboardFromFrame() {
    if mountedNativeFrameSpec == nil { restoreFrame?() }
    projectingFrame = false
  }
}

private struct NativeFrameMountAnchor: NSViewRepresentable {
  func makeNSView(context: Context) -> NSView {
    let view = NSView(frame: .zero)
    view.identifier = NSUserInterfaceItemIdentifier("vc.native-frame-deck")
    return view
  }

  func updateNSView(_ nsView: NSView, context: Context) {}
}

/// Thin bar above the projected web view. The way back stays in this window.
private struct FrameProjectionBar: View {
  let onBack: () -> Void

  @Environment(\.commandDeckTheme) private var theme

  var body: some View {
    HStack(spacing: 8) {
      Button("Back", systemImage: "chevron.backward", action: onBack)
        .buttonStyle(.borderless)
        .accessibilityLabel("Back to dashboard")
        .help("Back. Returns to the dashboard in this window.")
      Spacer(minLength: 0)
      Text("Frame")
        .font(.caption)
        .foregroundStyle(theme.palette.muted)
    }
    .padding(.horizontal, 10)
    .padding(.vertical, 4)
    .background(theme.palette.surfaceRaised)
    .overlay(alignment: .bottom) {
      Rectangle().fill(theme.palette.stroke).frame(height: theme.strokeWidth)
    }
  }
}

struct FrameProjectionMarkButton: View {
  let available: Bool
  let present: () -> Void

  @Environment(\.commandDeckTheme) private var theme

  var body: some View {
    Button(action: present) {
      Text(FrameProjectionMark.label)
        .font(.caption.monospaced().weight(.semibold))
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
    }
    .buttonStyle(.plain)
    .disabled(!available)
    .foregroundStyle(theme.palette.ink)
    .background(theme.palette.surfaceRaised, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
    .overlay {
      RoundedRectangle(cornerRadius: 6, style: .continuous)
        .strokeBorder(theme.palette.stroke, lineWidth: theme.strokeWidth)
    }
    .opacity(available ? 1 : 0.72)
    .help(available ? "Open the terminal in this window" : "Frame is not available.")
    .accessibilityLabel(FrameProjectionMark.label)
    .accessibilityValue(available ? "available" : "unavailable")
    .fixedSize()
  }
}

/// macOS puts Back / Forward / Reload into a window that hosts a web view.
/// Those are not this product's chrome. The sidebar toggle stays.
struct BrowserToolbarStripper: NSViewRepresentable {
  var anchor: NSView? = nil

  func makeNSView(context: Context) -> NSView {
    let view = anchor ?? NSView(frame: .zero)
    DispatchQueue.main.async { Self.strip(view.window) }
    return view
  }

  func updateNSView(_ nsView: NSView, context: Context) {
    DispatchQueue.main.async { Self.strip(nsView.window) }
  }

  private static func strip(_ window: NSWindow?) {
    guard let toolbar = window?.toolbar else { return }
    let banned = ["back", "forward", "reload"]
    let indexes = toolbar.items.indices.filter { index in
      let item = toolbar.items[index]
      let blob = (item.itemIdentifier.rawValue + " " + item.label + " " + item.paletteLabel).lowercased()
      if blob.contains("sidebar") { return false }
      return item.isNavigational || banned.contains { blob.contains($0) }
    }
    for index in indexes.reversed() {
      toolbar.removeItem(at: index)
    }
  }
}
