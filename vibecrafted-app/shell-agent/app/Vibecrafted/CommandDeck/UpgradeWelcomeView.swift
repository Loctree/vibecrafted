// Vibecrafted — runtime upgrade welcome
// Created by Vetcoders

import SwiftUI

/// An installed runtime that is only older than this App.
struct CommandDeckUpgrade: Equatable, Sendable {
  /// The installed generation, build stamp included.
  var installed: String
  /// The release this App carries, as a person reads it.
  var target: String

  /// Nightly can refuse an older runtime but carries no installer to offer.
  static func offer(installed: String, carrier: String) -> Self? {
    guard nightlyRuntimeFloor(carrier) == nil else { return nil }
    return Self(installed: installed, target: runtimeGenerationVersion(carrier))
  }
}

/// What a person sees when a newer App opens over an older runtime. An update
/// is a normal event: this names both versions, says what is kept, and offers
/// the one verb that moves forward. While the installer runs, the same card
/// reports progress instead of offering an action that has already been taken.
struct UpgradeWelcomeView: View {
  let upgrade: CommandDeckUpgrade
  let isInstalling: Bool
  let availableActions: Set<CommandDeckChromeAction>
  var actions: (any CommandDeckActionHandling)?

  @Environment(\.commandDeckTheme) private var theme
  @FocusState private var upgradeFocused: Bool

  var body: some View {
    // The card is an overlay, so its wrapped copy can never size the window.
    Color.clear
      .overlay { card }
      .background(theme.palette.surface, ignoresSafeAreaEdges: .top)
      .accessibilityElement(children: .contain)
      .accessibilityLabel("Runtime upgrade")
  }

  private var card: some View {
    VStack(alignment: .leading, spacing: 20) {
      header
      copy
      versions
      if !isInstalling { actionRow }
    }
    .padding(CommandDeckMetrics.overlayPadding)
    .frame(maxWidth: CommandDeckMetrics.upgradeMaxWidth, alignment: .leading)
    .background(theme.palette.surfaceRaised, in: RoundedRectangle(cornerRadius: CommandDeckMetrics.cornerRadius))
    .overlay {
      RoundedRectangle(cornerRadius: CommandDeckMetrics.cornerRadius)
        .strokeBorder(theme.palette.stroke, lineWidth: theme.strokeWidth)
    }
    .padding(CommandDeckMetrics.overlayPadding)
    .focusSection()
    .defaultFocus($upgradeFocused, true)
  }

  private var header: some View {
    HStack(spacing: CommandDeckMetrics.chromeSpacing) {
      if isInstalling {
        ProgressView()
          .controlSize(.small)
          .tint(theme.palette.amber)
          .accessibilityLabel("Upgrade in progress")
      } else {
        Image(systemName: "arrow.down.circle.fill")
          .foregroundStyle(theme.palette.amber)
          .accessibilityHidden(true)
      }
      Text(isInstalling ? "Upgrading to Vibecrafted \(upgrade.target)…" : "Update Available")
        .foregroundStyle(theme.palette.ink)
        .accessibilityAddTraits(.isHeader)
    }
    .font(.title2)
  }

  private var copy: some View {
    Text(isInstalling
      ? "Installing the bundled runtime pack. Your settings and sessions are preserved."
      : "This app comes with a newer runtime than the one installed on this Mac. Your settings, workspaces and running agents are kept.")
      .font(.body)
      .foregroundStyle(theme.palette.muted)
      .fixedSize(horizontal: false, vertical: true)
  }

  private var versions: some View {
    HStack(spacing: 16) {
      version("Installed", upgrade.installed)
      Image(systemName: "arrow.right")
        .foregroundStyle(theme.palette.muted)
        .accessibilityHidden(true)
      version("This app", upgrade.target)
    }
    .accessibilityElement(children: .combine)
  }

  private func version(_ title: LocalizedStringResource, _ value: String) -> some View {
    VStack(alignment: .leading, spacing: 2) {
      Text(title)
        .font(.caption)
        .foregroundStyle(theme.palette.muted)
      Text(value)
        .font(.body.monospaced())
        .foregroundStyle(theme.palette.ink)
        .lineLimit(1)
        .truncationMode(.middle)
    }
  }

  /// The upgrade verb is always drawn. While the App is still checking the
  /// installation it is disabled rather than removed.
  private var actionRow: some View {
    HStack(spacing: CommandDeckMetrics.chromeSpacing) {
      Button("Upgrade Runtime to \(upgrade.target)", systemImage: "arrow.down.circle") {
        actions?.handle(.repairRuntime)
      }
      .buttonStyle(.commandDeckAccent)
      .keyboardShortcut("r", modifiers: [.command, .shift])
      .disabled(actions == nil || !availableActions.contains(.repairRuntime))
      .focused($upgradeFocused)
      .help("Upgrade Runtime (⇧⌘R). Installs the runtime that comes with this app.")
      .accessibilityHint("Installs the runtime that comes with this app.")
      .accessibilityInputLabels(["Upgrade Runtime", "Upgrade"])
      .accessibilityIdentifier("command-deck-upgrade")
      if actions != nil, availableActions.contains(.showDiagnostics) {
        Button("Diagnostics", systemImage: "info.circle") { actions?.handle(.showDiagnostics) }
          .buttonStyle(.commandDeckQuiet)
      }
    }
  }
}
