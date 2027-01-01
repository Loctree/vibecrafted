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
/// - Center stage: Metal `NativeFrameGhosttyRepresentable` attached directly
///   to durable out-of-process `vc-frame` sessions (survives `⌘Q` and updates).
/// - Bottom drawer (optional): native macOS UTF-8 Composer for multi-line prompts.
struct NativeFrameDeckView: View {
  let spec: NativeFrameLaunchSpec
  let visible: Bool
  let shellRequest: Int
  let sessionRequest: NativeFrameSessionRequest?
  let onBack: () -> Void

  @Environment(\.commandDeckTheme) private var theme

  private struct ShellTab: Identifiable {
    let id = UUID()
    let launch = NativeTerminalLaunch.loginShell()
    let handle = NativeFrameSurfaceHandle()
    var name: String
    var exited = false
  }

  @State private var shells: [ShellTab] = []
  @State private var selectedShell: UUID?
  @State private var shellNumber = 0
  @State private var lastShellRequest = 0
  @State private var lastSessionRequestToken: UInt64
  @State private var frameMounted: Bool
  @State private var closingShell: UUID?
  @State private var renamingShell: UUID?
  @State private var proposedName = ""
  @FocusState private var composerFocused: Bool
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
  @State private var tabFailure: String?

  init(
    spec: NativeFrameLaunchSpec, visible: Bool, shellRequest: Int,
    sessionRequest: NativeFrameSessionRequest? = nil, onBack: @escaping () -> Void
  ) {
    self.spec = spec
    self.visible = visible
    self.shellRequest = shellRequest
    self.sessionRequest = sessionRequest
    self.onBack = onBack
    _lastSessionRequestToken = State(initialValue: sessionRequest?.token ?? 0)
    if let requested = sessionRequest.flatMap({ NativeFrameLaunchSpec.sanitizeSessionName($0.name) }) {
      _activeSession = State(initialValue: requested)
      _frameMounted = State(initialValue: true)
      _lastShellRequest = State(initialValue: shellRequest)
    } else {
      _activeSession = State(initialValue: spec.defaultSessionName)
      _frameMounted = State(initialValue: shellRequest == 0)
    }
  }

  var body: some View {
    VStack(spacing: 0) {
      topChromeBar
      if !shells.isEmpty { shellStrip }
      if selectedShell == nil && frameMounted {
        tabStripBar
      }
      terminalStage
      if composerVisible {
        composerBar
      }
    }
    .frame(maxWidth: .infinity, maxHeight: .infinity)
    .background(theme.palette.surface)
    .onChange(of: shellRequest, initial: true) { _, value in
      guard value != lastShellRequest else { return }
      lastShellRequest = value
      if value > 0 { addShell() }
    }
    .onChange(of: sessionRequest) { _, request in
      guard let request, request.token != lastSessionRequestToken else { return }
      lastSessionRequestToken = request.token
      switchSession(to: request.name)
    }
    .onChange(of: visible) { _, shown in
      if shown && shells.isEmpty && shellRequest == lastShellRequest { frameMounted = true }
      if shown && composerVisible { composerFocused = true }
      if !shown { composerFocused = false }
    }
    .task(id: "\(visible && selectedShell == nil && frameMounted)#\(activeSession)#\(surfaceGeneration)") {
      guard visible, selectedShell == nil, frameMounted else { return }
      while !Task.isCancelled {
        await refreshSessionsAndTabs()
        do { try await Task.sleep(for: .seconds(5)) } catch { return }
      }
    }
    .alert("Close this local shell?", isPresented: isPresenting($closingShell)) {
      Button("Cancel", role: .cancel) {}
      Button("Close Shell", role: .destructive) {
        if let closingShell { closeShell(closingShell) }
      }
    } message: { Text("Closing the tab ends its local processes.") }
    .alert("Rename Shell", isPresented: isPresenting($renamingShell)) {
      TextField("Tab name", text: $proposedName)
      Button("Cancel", role: .cancel) {}
      Button("Rename") {
        let name = proposedName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !name.isEmpty, let index = shells.firstIndex(where: { $0.id == renamingShell }) {
          shells[index].name = String(name.prefix(48))
        }
      }
    }
  }

  private func isPresenting(_ id: Binding<UUID?>) -> Binding<Bool> {
    Binding(get: { id.wrappedValue != nil }, set: { if !$0 { id.wrappedValue = nil } })
  }

  private var shellStrip: some View {
    ScrollView(.horizontal, showsIndicators: false) {
      HStack(spacing: 6) {
        Button("Frame · \(activeSession)") {
          frameMounted = true
          selectShell(nil)
        }
        .buttonStyle(.bordered)
        .tint(selectedShell == nil ? theme.palette.amber : theme.palette.muted)
        ForEach(shells) { tab in
          HStack(spacing: 6) {
            Button(tab.name + (tab.exited ? " · exited" : "")) { selectShell(tab.id) }
              .contextMenu {
                Button("Rename…") {
                  proposedName = tab.name
                  renamingShell = tab.id
                }
              }
            Button {
              if tab.exited { closeShell(tab.id) } else { closingShell = tab.id }
            } label: { Image(systemName: "xmark") }
              .accessibilityLabel("Close \(tab.name)")
          }
          .buttonStyle(.plain)
          .padding(.horizontal, 8)
          .padding(.vertical, 4)
          .background(selectedShell == tab.id ? theme.palette.amber.opacity(0.25) : theme.palette.surface,
            in: RoundedRectangle(cornerRadius: 4))
        }
      }
      .font(.caption.monospaced())
      .padding(.horizontal, 10)
      .padding(.vertical, 4)
    }
    .background(theme.palette.surfaceRaised)
  }

  private func addShell() {
    shellNumber += 1
    let tab = ShellTab(name: "Shell \(shellNumber)")
    shells.append(tab)
    selectShell(tab.id)
  }

  private func selectShell(_ id: UUID?) {
    composerVisible = false
    selectedShell = id
    if let id { shells.first(where: { $0.id == id })?.handle.focus() }
    else { surfaceHandle.focus() }
  }

  private func closeShell(_ id: UUID) {
    shells.removeAll { $0.id == id }
    if selectedShell == id {
      selectShell(shells.last?.id)
      if shells.isEmpty && !frameMounted { onBack() }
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

      Button("Shell", systemImage: "plus", action: addShell)
        .buttonStyle(.borderless)
        .keyboardShortcut("t", modifiers: .command)
        .help("New local login shell (⌘T)")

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
            .lineLimit(1)
            .truncationMode(.middle)
            .frame(maxWidth: 180)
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

      if selectedShell == nil && !surfaceTitle.isEmpty {
        Text(surfaceTitle)
          .font(.caption)
          .foregroundStyle(theme.palette.muted)
          .lineLimit(1)
          .truncationMode(.middle)
      }

      Spacer(minLength: 0)

      if selectedShell == nil {
        Button {
          composerVisible.toggle()
          if !composerVisible { surfaceHandle.focus() }
        } label: {
          Label("Composer", systemImage: composerVisible ? "text.bubble.fill" : "text.bubble")
            .font(.caption)
        }
        .buttonStyle(.borderless)
        .keyboardShortcut("e", modifiers: .command)
        .disabled(surfaceDetached)
        .help("Toggle native UTF-8 Composer (⌘E)")

        Button(action: reattachCurrentSession) {
          Image(systemName: "arrow.triangle.2.circlepath")
        }
        .buttonStyle(.borderless)
        .help("Reattach to \(activeSession)")
      }

      Text(selectedShell == nil ? "Metal · vc-frame" : "Metal · Shell")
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
              let session = activeSession
              let selected = await NativeFrameSessionCLI.selectTab(index: tab.id, session: session, using: spec)
              guard session == activeSession else { return }
              tabFailure = selected ? nil : "Could not select tab \(tab.id)"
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
            let session = activeSession
            let created = await NativeFrameSessionCLI.createTab(session: session, using: spec)
            guard session == activeSession else { return }
            tabFailure = created ? nil : "Could not create tab"
            if created { await refreshTabsOnly() }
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
        if let tabFailure { Text(tabFailure).font(.caption).foregroundStyle(theme.palette.destructive) }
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
      if frameMounted, let launch = try? NativeTerminalLaunch.frame(spec, session: activeSession) {
        let generation = surfaceGeneration
        NativeFrameGhosttyRepresentable(
          launch: launch, handle: surfaceHandle, active: visible && selectedShell == nil,
          wantsFocus: !composerVisible && !showingNewSessionPopover,
          onTitleChange: { if generation == surfaceGeneration { surfaceTitle = $0 } },
          onProcessExited: { code in
            guard generation == surfaceGeneration else { return }
            detachedExitCode = code
            surfaceDetached = true
          })
          .id(generation)
          .opacity(selectedShell == nil ? 1 : 0)
          .allowsHitTesting(selectedShell == nil)
      }
      ForEach(shells) { tab in
        NativeFrameGhosttyRepresentable(
          launch: tab.launch, handle: tab.handle, active: visible && selectedShell == tab.id,
          wantsFocus: true, onTitleChange: { _ in },
          onProcessExited: { _ in
            if let index = shells.firstIndex(where: { $0.id == tab.id }) {
              shells[index].exited = true
            }
          })
          .opacity(selectedShell == tab.id ? 1 : 0)
          .allowsHitTesting(selectedShell == tab.id)
      }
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

      if surfaceDetached && selectedShell == nil {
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
          .focused($composerFocused)
          .onAppear { composerFocused = true }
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
    if selectedShell == nil && frameMounted && !surfaceDetached && activeSession == sanitized {
      surfaceHandle.focus()
      return
    }
    frameMounted = true
    selectShell(nil)
    tabs = []
    tabFailure = nil
    activeSession = sanitized
    surfaceTitle = ""
    surfaceDetached = false
    detachedExitCode = nil
    surfaceGeneration += 1
  }

  private func reattachCurrentSession() {
    tabFailure = nil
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
    guard !payload.isEmpty, !surfaceDetached else { return }
    guard surfaceHandle.sendText(payload, pressEnter: pressEnter) else { return }
    composerDraft = ""
    surfaceHandle.focus()
  }

  private func refreshSessionsAndTabs() async {
    let discovered = await NativeFrameSessionCLI.listSessions(using: spec)
    guard !Task.isCancelled else { return }
    sessions = discovered
    // If default session isn't running yet and live sessions exist (first attach),
    // keep the user's explicit selection intact; only refresh tabs for activeSession.
    await refreshTabsOnly()
  }

  private func refreshTabsOnly() async {
    let session = activeSession
    let queried = await NativeFrameSessionCLI.queryTabs(session: session, using: spec)
    guard !Task.isCancelled, session == activeSession else { return }
    tabs = queried
  }
}
