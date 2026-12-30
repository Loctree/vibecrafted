import Foundation

enum TerminalSurfaceBackendKind: String, Equatable, Sendable {
  case frameWeb, ghosttyMetal
}

enum TerminalSurfacePhase: Equatable, Sendable {
  case idle
  case startingService
  case authenticating
  case loading(URL)
  case ready(URL)
  case failed(reason: String)
}

@MainActor
protocol TerminalSurface: AnyObject {
  var backendKind: TerminalSurfaceBackendKind { get }
  var phase: TerminalSurfacePhase { get }
  var activeSessionName: String? { get }
  func connect(origin: URL, sessionName: String?)
  func focusSession(_ sessionName: String)
  func reconnect()
}

enum AppShellShortcut: Equatable, Hashable, Sendable {
  case switchAgent(Int)
  case toggleCodeDiff
  case openSettings
  case closeWindow
  case newTab
  case nextTab
  case previousTab
  case toggleSidebar
}

enum TerminalSurfaceShortcutTarget: Equatable, Sendable {
  case appShell(AppShellShortcut)
  case terminal
}

struct TerminalKeyModifiers: OptionSet, Equatable, Sendable {
  let rawValue: UInt
  static let command = Self(rawValue: 1 << 0)
  static let shift = Self(rawValue: 1 << 1)
  static let control = Self(rawValue: 1 << 2)
  static let option = Self(rawValue: 1 << 3)
}

/// Only exact shell chords take priority over the terminal's Key Contract v3.
enum TerminalKeyboardFocusPolicy {
  static func route(
    charactersIgnoringModifiers: String, modifiers: TerminalKeyModifiers
  ) -> TerminalSurfaceShortcutTarget {
    let key = charactersIgnoringModifiers.lowercased()
    let flags = modifiers.intersection([.command, .shift, .control, .option])
    if flags == [.command] {
      if key.utf8.count == 1, let digit = Int(key), (1...9).contains(digit) {
        return .appShell(.switchAgent(digit))
      }
      switch key {
      case "e": return .appShell(.toggleCodeDiff)
      case ",": return .appShell(.openSettings)
      case "w": return .appShell(.closeWindow)
      case "t": return .appShell(.newTab)
      case "\\": return .appShell(.toggleSidebar)
      default: return .terminal
      }
    }
    if flags == [.command, .shift] {
      switch key {
      case "]", "}": return .appShell(.nextTab)
      case "[", "{": return .appShell(.previousTab)
      default: return .terminal
      }
    }
    if flags == [.command, .control], key == "s" { return .appShell(.toggleSidebar) }
    return .terminal
  }
}
