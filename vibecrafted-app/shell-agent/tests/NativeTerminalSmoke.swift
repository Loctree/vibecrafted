import AppKit
import SwiftUI

/// Run with make nightly-smoke. Real Metal, PTYs and SwiftUI, no live
/// dashboard or frame server. Only the frame executable is a recording fixture.
@main
@MainActor
struct NativeTerminalSmoke {
  struct Failure: Error { let message: String }

  static func main() {
    _ = NSApplication.shared
    Task {
      do {
        try await exercise()
        print("PASS Metal login shells, UTF-8, focus, dashboard return, resize, frame attach and teardown")
        exit(0)
      } catch {
        print("FAIL \(error)")
        exit(1)
      }
    }
    NSApp.run()
  }

  static func waitFor(_ message: String, _ condition: () -> Bool) async throws {
    for _ in 0..<100 {
      if condition() { return }
      try await Task.sleep(for: .milliseconds(50))
    }
    throw Failure(message: message)
  }

  static func exercise() async throws {
    let home = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
    let fixture = home.appendingPathComponent("frame owner's executable")
    try """
    #!/bin/sh
    case "$1" in
      attach) echo "$@" > frame-args; exec /bin/cat ;;
      list-sessions) echo 'fixture [Created 1s ago]' ;;
      --session) echo 'Tab 1' ;;
    esac
    """.write(to: fixture, atomically: true, encoding: .utf8)
    try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: fixture.path)
    let spec = try NativeFrameLaunchSpec(frameExecutable: fixture, workingDirectory: home,
      environment: ["PATH": "/usr/bin:/bin"], defaultSessionName: "fixture")
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 940, height: 600),
      styleMask: [.titled], backing: .buffered, defer: false)
    func deck(_ visible: Bool, _ request: Int) -> NativeFrameDeckView {
      NativeFrameDeckView(spec: spec, visible: visible, shellRequest: request, onBack: {})
    }
    let host = NSHostingView(rootView: deck(true, 1))
    window.contentView = host
    defer { NativeFrameGhosttyRuntime.shared.shutdown() }
    func focused() -> NativeFrameGhosttyView? { window.firstResponder as? NativeFrameGhosttyView }
    func read(_ file: String) -> String? {
      try? String(contentsOf: home.appendingPathComponent(file), encoding: .utf8)
    }
    try await waitFor("first shell did not take focus") { focused() != nil }
    guard let first = focused(), first.layer != nil,
      first.sendText("export LOCAL_PROBE=one; echo ready > first", pressEnter: true)
    else { throw Failure(message: "no first surface") }
    try await waitFor("first login shell did not run") { read("first") == "ready\n" }
    host.rootView = deck(false, 1)
    try await waitFor("hidden shell retained focus") { focused() == nil }
    host.rootView = deck(true, 1)
    try await waitFor("dashboard switch replaced the PTY") { focused() === first }
    window.setContentSize(NSSize(width: 825, height: 540))
    let shortcut = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command,
      timestamp: 0, windowNumber: window.windowNumber, context: nil,
      characters: "t", charactersIgnoringModifiers: "t", isARepeat: false, keyCode: 17)!
    guard window.performKeyEquivalent(with: shortcut) else {
      throw Failure(message: "Command-T shortcut was not handled")
    }
    try await waitFor("new shell did not take focus") { focused() != nil && focused() !== first }
    guard let second = focused(), second.sendText("echo \"${LOCAL_PROBE-empty}:żółć\" > second", pressEnter: true)
    else { throw Failure(message: "no second surface") }
    try await waitFor("second shell shared state or lost UTF-8") { read("second") == "empty:żółć\n" }
    guard read("frame-args") == nil else { throw Failure(message: "shell started frame") }

    // The same C launch boundary must preserve the frame executable's quoting.
    let frame = NativeFrameGhosttyView(launch: try .frame(spec, session: spec.defaultSessionName))
    defer { frame.teardown() }
    try await waitFor("frame command did not reach fixture") {
      read("frame-args") == "attach --create fixture options --support-kitty-keyboard-protocol true --default-layout no-plugins --pane-frames false\n"
    }
  }
}
