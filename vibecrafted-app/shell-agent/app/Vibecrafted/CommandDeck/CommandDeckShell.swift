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
  var frameWebController: (() -> FrameWebSurfaceController?)? = nil
  var frameDefaultSession: (() -> String)? = nil
  var nativeFrameSpec: (() -> NativeFrameLaunchSpec?)?
  var presentFrame: (() -> Bool)?
  var restoreFrame: (() -> Void)?
  @ViewBuilder var workspace: () -> Workspace

  @State private var projectingFrame = false
  @State private var shellRequest = 0
  @State private var requestedSession: String?
  @State private var mountedWebController: FrameWebSurfaceController?
  @State private var mountedNativeFrameSpec: NativeFrameLaunchSpec?
  @Environment(\.commandDeckTheme) private var theme

  var body: some View {
    // Keep the native surface mounted across dashboard route and visibility changes.
    ZStack {
      VStack(spacing: 0) {
        if projectingFrame && mountedNativeFrameSpec == nil && mountedWebController == nil {
          FrameProjectionBar(onBack: restoreDashboardFromFrame)
        }
        workspace()
          .safeAreaInset(edge: .bottom, alignment: .trailing, spacing: 0) {
            if !projectingFrame {
              FrameProjectionMarkButton(available: frameAvailable, present: { activateFrame() })
                .padding(.trailing, 16)
                .padding(.bottom, 12)
                .padding(.top, 4)
            }
          }
      }
      .opacity(showingOverlay ? 0 : 1)
      .allowsHitTesting(!showingOverlay)
      .accessibilityHidden(showingOverlay)
      if let controller = mountedWebController {
        VStack(spacing: 0) {
          FrameProjectionBar(onBack: restoreDashboardFromFrame)
          FrameWebDeckView(controller: controller, onShellShortcut: handleShellShortcut)
        }
      }
      if let spec = mountedNativeFrameSpec {
        NativeFrameDeckView(spec: spec, visible: showingNativeFrame,
          shellRequest: shellRequest, requestedSession: $requestedSession, onBack: restoreDashboardFromFrame)
          .opacity(showingNativeFrame ? 1 : 0)
          .allowsHitTesting(showingNativeFrame)
          .accessibilityHidden(!showingNativeFrame)
          .disabled(!showingNativeFrame)
      }
    }
    .onReceive(NotificationCenter.default.publisher(for: .commandDeckToggleTerminal)) { _ in
      guard nativeFrameSpec != nil || frameWebController != nil else { return }
      if projectingFrame { restoreDashboardFromFrame() } else { activateFrame() }
    }
    .onReceive(NotificationCenter.default.publisher(for: .commandDeckOpenTerminal)) { note in
      guard nativeFrameSpec != nil || frameWebController != nil else { return }
      let session = note.object as? String
      if !projectingFrame || session != nil { activateFrame(session: session) }
    }
    .background(BrowserToolbarStripper())
    .background(theme.palette.surface, ignoresSafeAreaEdges: .top)
    .navigationTitle("Vibecrafted")
    .toolbarRole(.editor)
    .toolbar {
      if NativeFrameRuntimeCapability.hasGhosttyKit && nativeFrameSpec != nil {
        ToolbarItem(placement: .primaryAction) {
          Button(projectingFrame ? "Dashboard" : "Terminal",
            systemImage: projectingFrame ? "rectangle.grid.2x2" : "terminal") {
            if projectingFrame { restoreDashboardFromFrame() } else { activateFrame() }
          }
          .disabled(!projectingFrame && !frameAvailable)
          .help("Toggle Dashboard and Terminal (⌃⌘J)")
        }
        if !projectingFrame {
          ToolbarItem(placement: .primaryAction) {
            Button("New Shell", systemImage: "plus.rectangle") {
              shellRequest += 1
              activateFrame()
            }
            .disabled(nativeFrameSpec?() == nil)
            .help("Open a login shell directly, without starting vc-frame")
          }
        }
      }
      if openSettings != nil {
        ToolbarItem(placement: .primaryAction) {
          Button("Settings", systemImage: "gearshape") { openSettings?() }
            .help("Settings & Admin (⌘,)")
            .accessibilityIdentifier("command-deck-settings-button")
        }
      }
    }
  }

  private var frameAvailable: Bool {
    if NativeFrameRuntimeCapability.hasGhosttyKit { return nativeFrameSpec?() != nil }
    return frameOrigin?() != nil
  }

  private var showingNativeFrame: Bool {
    projectingFrame && mountedNativeFrameSpec != nil
  }

  private var showingOverlay: Bool {
    showingNativeFrame || mountedWebController != nil
  }

  private func handleShellShortcut(_ shortcut: AppShellShortcut) {
    switch shortcut {
    case .openSettings: openSettings?()
    case .closeWindow: NSApp.keyWindow?.performClose(nil)
    case .nextTab: NSApp.keyWindow?.selectNextTab(nil)
    case .previousTab: NSApp.keyWindow?.selectPreviousTab(nil)
    case .toggleSidebar:
      NotificationCenter.default.post(name: .commandDeckToggleSidebar, object: nil)
    case .newTab, .switchAgent, .toggleCodeDiff:
      if let event = NSApp.currentEvent { _ = NSApp.mainMenu?.performKeyEquivalent(with: event) }
    }
  }

  private func activateFrame(session: String? = nil) {
    let target = session.flatMap(NativeFrameLaunchSpec.sanitizeSessionName)
    guard session == nil || target != nil else { return }
    if NativeFrameRuntimeCapability.hasGhosttyKit {
      guard let spec = nativeFrameSpec?() else { return }
      requestedSession = target
      if mountedNativeFrameSpec != spec {
        mountedNativeFrameSpec = spec
      }
      projectingFrame = true
      return
    }

    guard let origin = frameOrigin?() else { return }
    if let controller = frameWebController?() {
      let targetSession = target ?? frameDefaultSession?() ?? "vibecrafted"
      mountedWebController = controller
      if controller.currentOrigin == origin, case .ready = controller.phase {
        if controller.activeSessionName != targetSession { controller.focusSession(targetSession) }
      } else {
        controller.connect(origin: origin, sessionName: targetSession)
      }
    } else {
      guard presentFrame?() == true else { return }
    }
    projectingFrame = true
  }

  private func restoreDashboardFromFrame() {
    if mountedNativeFrameSpec == nil && mountedWebController == nil { restoreFrame?() }
    mountedWebController?.cancelPendingAuthentication()
    mountedWebController = nil
    projectingFrame = false
  }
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
  func makeNSView(context: Context) -> NSView {
    let view = NSView(frame: .zero)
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
