// Vibecrafted — Native Metal Frame Deck (GhosttyKit + chromeless vc-frame + Composer)
// Created by Vetcoders

import AppKit
import SwiftUI

/// Full-window native Frame Deck hosted inside `CommandDeckShell` when the user
/// activates the `vc_` corner mark on a GhosttyKit-enabled build.
///
/// - Top bar: Back to Dashboard, native Session Picker (`vc-frame list-sessions`),
///   native Tab Strip (`action query-tab-names` / `go-to-tab` / `new-tab`),
///   Composer toggle (`⌘E`), and Reattach control.
/// - Center stage: 120 Hz Metal `NativeFrameGhosttyRepresentable` attached directly
///   to durable out-of-process `vc-frame` sessions (survives `⌘Q` and updates).
/// - Bottom drawer (optional): native macOS UTF-8 Composer for multi-line prompts.
struct NativeFrameDeckView: View {
  let spec: NativeFrameLaunchSpec
  let onBack: () -> Void

  @Environment(\.commandDeckTheme) private var theme

  @State private var activeSession: String
  @State private var surfaceGeneration = 0
  @State private var sessions: [NativeFrameSessionSummary] = []
  @State private var tabs: [NativeFrameTabSummary] = []
  @State private var surfaceTitle = ""
  @State private var detachedExitCode: UInt32?
  @State private var surfaceDetached = false
  @State private var composerVisible = false
  @State private var composerDraft = ""
  @State private var showingNewSessionPopover = false
  @State private var newSessionName = ""
  @State private var surfaceHandle = NativeFrameSurfaceHandle()

  init(spec: NativeFrameLaunchSpec, onBack: @escaping () -> Void) {
    self.spec = spec
    self.onBack = onBack
    _activeSession = State(initialValue: spec.defaultSessionName)
  }

  var body: some View {
    VStack(spacing: 0) {
      topChromeBar
      if !tabs.isEmpty {
        tabStripBar
      }
      terminalStage
      if composerVisible {
        composerBar
      }
    }
    .frame(maxWidth: .infinity, maxHeight: .infinity)
    .background(theme.palette.surface)
    .task(id: "\(activeSession)#\(surfaceGeneration)") {
      await refreshSessionsAndTabs()
    }
  }

  // MARK: - Top Chrome Bar

  private var topChromeBar: some View {
    HStack(spacing: 10) {
      Button("Back", systemImage: "chevron.backward", action: onBack)
        .buttonStyle(.borderless)
        .accessibilityLabel("Back to dashboard")
        .help("Back. Returns to the dashboard in this window; your vc-frame session keeps running.")

      Divider().frame(height: 14)

      Menu {
        if !sessions.isEmpty {
          Section("Live vc-frame sessions") {
            ForEach(sessions) { session in
              Button {
                switchSession(to: session.name)
              } label: {
                if session.name == activeSession {
                  Label(session.name, systemImage: "checkmark")
                } else {
                  Text(session.isExited ? "\(session.name) (exited)" : session.name)
                }
              }
            }
          }
          Divider()
        }
        Button("New Session…", systemImage: "plus") {
          newSessionName = ""
          showingNewSessionPopover = true
        }
        Button("Refresh Sessions", systemImage: "arrow.clockwise") {
          Task { await refreshSessionsAndTabs() }
        }
      } label: {
        HStack(spacing: 5) {
          Image(systemName: "terminal")
            .font(.caption)
          Text(activeSession)
            .font(.caption.monospaced().weight(.semibold))
          Image(systemName: "chevron.up.chevron.down")
            .font(.caption2)
            .foregroundStyle(theme.palette.muted)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 3)
        .background(theme.palette.surface, in: RoundedRectangle(cornerRadius: 5, style: .continuous))
        .overlay {
          RoundedRectangle(cornerRadius: 5, style: .continuous)
            .strokeBorder(theme.palette.stroke, lineWidth: theme.strokeWidth)
        }
      }
      .menuStyle(.borderlessButton)
      .fixedSize()
      .popover(isPresented: $showingNewSessionPopover, arrowEdge: .bottom) {
        newSessionPopover
      }

      if !surfaceTitle.isEmpty {
        Text(surfaceTitle)
          .font(.caption)
          .foregroundStyle(theme.palette.muted)
          .lineLimit(1)
          .truncationMode(.middle)
      }

      Spacer(minLength: 0)

      Button {
        composerVisible.toggle()
        if !composerVisible {
          surfaceHandle.focus()
        }
      } label: {
        Label("Composer", systemImage: composerVisible ? "text.bubble.fill" : "text.bubble")
          .font(.caption)
      }
      .buttonStyle(.borderless)
      .keyboardShortcut("e", modifiers: .command)
      .help("Toggle native UTF-8 Composer (⌘E)")

      Button {
        reattachCurrentSession()
      } label: {
        Image(systemName: "arrow.triangle.2.circlepath")
          .font(.caption)
      }
      .buttonStyle(.borderless)
      .help("Reattach Metal surface to \(activeSession)")

      Text("Metal · vc-frame")
        .font(.caption2.monospaced())
        .foregroundStyle(theme.palette.muted)
        .padding(.horizontal, 6)
        .padding(.vertical, 2)
        .background(theme.palette.surface, in: Capsule())
    }
    .padding(.horizontal, 10)
    .padding(.vertical, 5)
    .background(theme.palette.surfaceRaised)
    .overlay(alignment: .bottom) {
      Rectangle().fill(theme.palette.stroke).frame(height: theme.strokeWidth)
    }
  }

  private var newSessionPopover: some View {
    VStack(alignment: .leading, spacing: 8) {
      Text("Create or attach vc-frame session")
        .font(.headline)
      TextField("session-name", text: $newSessionName)
        .textFieldStyle(.roundedBorder)
        .frame(width: 220)
        .onSubmit { commitNewSession() }
      HStack {
        Spacer()
        Button("Cancel") { showingNewSessionPopover = false }
        Button("Open") { commitNewSession() }
          .keyboardShortcut(.defaultAction)
          .disabled(NativeFrameLaunchSpec.sanitizeSessionName(newSessionName) == nil)
      }
    }
    .padding(12)
  }

  // MARK: - Native Tab Strip

  private var tabStripBar: some View {
    ScrollView(.horizontal, showsIndicators: false) {
      HStack(spacing: 4) {
        ForEach(tabs) { tab in
          Button {
            Task {
              _ = await NativeFrameSessionCLI.selectTab(
                index: tab.id,
                session: activeSession,
                using: spec
              )
              surfaceHandle.focus()
            }
          } label: {
            Text("\(tab.id) · \(tab.name)")
              .font(.caption2.monospaced())
              .lineLimit(1)
              .padding(.horizontal, 8)
              .padding(.vertical, 3)
              .background(theme.palette.surface, in: RoundedRectangle(cornerRadius: 4, style: .continuous))
              .overlay {
                RoundedRectangle(cornerRadius: 4, style: .continuous)
                  .strokeBorder(theme.palette.stroke, lineWidth: theme.strokeWidth)
              }
          }
          .buttonStyle(.plain)
        }

        Button {
          Task {
            if await NativeFrameSessionCLI.createTab(session: activeSession, using: spec) {
              await refreshTabsOnly()
            }
            surfaceHandle.focus()
          }
        } label: {
          Image(systemName: "plus")
            .font(.caption2.weight(.semibold))
            .padding(.horizontal, 6)
            .padding(.vertical, 3)
        }
        .buttonStyle(.borderless)
        .help("New chromeless tab in \(activeSession)")
      }
      .padding(.horizontal, 10)
      .padding(.vertical, 4)
    }
    .background(theme.palette.surfaceRaised.opacity(0.65))
    .overlay(alignment: .bottom) {
      Rectangle().fill(theme.palette.stroke).frame(height: theme.strokeWidth)
    }
  }

  // MARK: - Terminal Stage

  private var terminalStage: some View {
    ZStack(alignment: .bottom) {
      #if canImport(GhosttyKit)
      NativeFrameGhosttyRepresentable(
        spec: spec,
        sessionName: activeSession,
        handle: surfaceHandle,
        onTitleChange: { title in
          surfaceTitle = title
        },
        onProcessExited: { code in
          detachedExitCode = code
          surfaceDetached = true
        }
      )
      .id("\(activeSession)#\(surfaceGeneration)")
      .frame(maxWidth: .infinity, maxHeight: .infinity)
      #else
      VStack(spacing: 8) {
        Text("GhosttyKit Metal renderer is not linked in this build.")
          .font(.headline)
        Text("Build with vc_/macos/GhosttyKit.xcframework to enable the native GPU Frame surface.")
          .font(.callout)
          .foregroundStyle(theme.palette.muted)
      }
      .frame(maxWidth: .infinity, maxHeight: .infinity)
      #endif

      if surfaceDetached {
        HStack(spacing: 10) {
          Image(systemName: "bolt.slash")
          Text(
            detachedExitCode.map { "Session detached (exit \($0))." }
              ?? "Session detached."
          )
          .font(.callout)
          Button("Reattach") {
            reattachCurrentSession()
          }
          .buttonStyle(.borderedProminent)
          .controlSize(.small)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 8)
        .background(.regularMaterial, in: Capsule())
        .padding(.bottom, 16)
      }
    }
    .frame(maxWidth: .infinity, maxHeight: .infinity)
  }

  // MARK: - Native UTF-8 Composer Bar

  private var composerBar: some View {
    VStack(spacing: 6) {
      HStack(alignment: .bottom, spacing: 8) {
        TextEditor(text: $composerDraft)
          .font(.system(.body, design: .monospaced))
          .frame(minHeight: 48, maxHeight: 120)
          .scrollContentBackground(.hidden)
          .padding(6)
          .background(theme.palette.surface, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
          .overlay {
            RoundedRectangle(cornerRadius: 6, style: .continuous)
              .strokeBorder(theme.palette.stroke, lineWidth: theme.strokeWidth)
          }

        VStack(spacing: 6) {
          Button {
            sendComposer(pressEnter: true)
          } label: {
            Label("Send", systemImage: "paperplane.fill")
          }
          .buttonStyle(.borderedProminent)
          .controlSize(.small)
          .keyboardShortcut(.return, modifiers: .command)
          .disabled(composerDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
          .help("Send UTF-8 text to active pane + Enter (⌘↩)")

          Button("Paste Only") {
            sendComposer(pressEnter: false)
          }
          .buttonStyle(.bordered)
          .controlSize(.small)
          .disabled(composerDraft.isEmpty)
        }
      }
    }
    .padding(.horizontal, 10)
    .padding(.vertical, 8)
    .background(theme.palette.surfaceRaised)
    .overlay(alignment: .top) {
      Rectangle().fill(theme.palette.stroke).frame(height: theme.strokeWidth)
    }
  }

  // MARK: - Actions

  private func switchSession(to name: String) {
    guard let sanitized = NativeFrameLaunchSpec.sanitizeSessionName(name) else { return }
    activeSession = sanitized
    surfaceTitle = ""
    surfaceDetached = false
    detachedExitCode = nil
    surfaceGeneration += 1
  }

  private func reattachCurrentSession() {
    surfaceDetached = false
    detachedExitCode = nil
    surfaceGeneration += 1
  }

  private func commitNewSession() {
    guard let sanitized = NativeFrameLaunchSpec.sanitizeSessionName(newSessionName) else { return }
    showingNewSessionPopover = false
    switchSession(to: sanitized)
  }

  private func sendComposer(pressEnter: Bool) {
    let payload = composerDraft
    guard !payload.isEmpty else { return }
    surfaceHandle.sendText(payload, pressEnter: pressEnter)
    composerDraft = ""
    surfaceHandle.focus()
  }

  private func refreshSessionsAndTabs() async {
    let discovered = await NativeFrameSessionCLI.listSessions(using: spec)
    sessions = discovered
    // If default session isn't running yet and live sessions exist (first attach),
    // keep the user's explicit selection intact; only refresh tabs for activeSession.
    await refreshTabsOnly()
  }

  private func refreshTabsOnly() async {
    tabs = await NativeFrameSessionCLI.queryTabs(session: activeSession, using: spec)
  }
}
