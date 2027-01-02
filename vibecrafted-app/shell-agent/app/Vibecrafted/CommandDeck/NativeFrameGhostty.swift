// Vibecrafted — Native Metal terminal bridge backed by GhosttyKit (from vc_)
// Created by Vetcoders

import AppKit
import SwiftUI

/// Imperative handle exposed from the embedded terminal NSView back to SwiftUI
/// controls (Composer send, focus restoration, clipboard actions).
@MainActor
final class NativeFrameSurfaceHandle {
  #if canImport(GhosttyKit)
  fileprivate weak var view: NativeFrameGhosttyView?
  #endif

  func sendText(_ text: String, pressEnter: Bool = false) -> Bool {
    #if canImport(GhosttyKit)
    return view?.sendText(text, pressEnter: pressEnter) ?? false
    #else
    return false
    #endif
  }

  func focus() {
    #if canImport(GhosttyKit)
    view?.focusSurface()
    #endif
  }

  func adjustFontSize(delta: Int) {
    #if canImport(GhosttyKit)
    view?.adjustFontSize(delta: delta)
    #endif
  }
}

/// Resolves bundled Ghostty runtime resources (`ghostty/` and `terminfo/`)
/// inside `Contents/Resources` and exports them with `overwrite = 0` so
/// Finder/LaunchServices launches discover bundled assets while explicit user
/// or smoke-test overrides win.
enum NativeFrameBundledResources {
  static let entries: [(envKey: String, subdirectory: String)] = [
    ("GHOSTTY_RESOURCES_DIR", "ghostty"),
    ("TERMINFO", "terminfo"),
  ]

  static func directory(
    named subdirectory: String,
    in resourceURL: URL?,
    fileManager: FileManager = .default
  ) -> URL? {
    guard let resourceURL else { return nil }
    let candidate = resourceURL.appendingPathComponent(subdirectory, isDirectory: true)
    var isDirectory: ObjCBool = false
    guard fileManager.fileExists(atPath: candidate.path, isDirectory: &isDirectory),
      isDirectory.boolValue
    else { return nil }
    return candidate
  }

  static func resolveEnvironmentDefaults(
    resourceURL: URL? = Bundle.main.resourceURL,
    fileManager: FileManager = .default
  ) -> [(envKey: String, path: String)] {
    entries.compactMap { entry in
      guard let url = directory(
        named: entry.subdirectory,
        in: resourceURL,
        fileManager: fileManager
      ) else { return nil }
      return (entry.envKey, url.path)
    }
  }

  static func apply(
    resourceURL: URL? = Bundle.main.resourceURL,
    fileManager: FileManager = .default
  ) {
    for (envKey, path) in resolveEnvironmentDefaults(
      resourceURL: resourceURL,
      fileManager: fileManager
    ) {
      _ = path.withCString { cPath in
        setenv(envKey, cPath, 0)
      }
    }
  }
}

#if canImport(GhosttyKit)
import Carbon.HIToolbox
import GhosttyKit

// MARK: - Process-wide GhosttyKit Runtime (lazy, initialized on first vc_ open)

@MainActor
final class NativeFrameGhosttyRuntime {
  static let shared = NativeFrameGhosttyRuntime()

  private(set) var app: ghostty_app_t?
  private var config: ghostty_config_t?
  private var initialized = false
  private var observers: [NSObjectProtocol] = []
  private var appearanceObservation: NSKeyValueObservation?
  private var nextToken: UInt = 0
  private var activeViews: [UInt: WeakViewBox] = [:]

  private final class WeakViewBox {
    weak var view: NativeFrameGhosttyView?
    init(_ view: NativeFrameGhosttyView) { self.view = view }
  }

  private init() {}

  func registerView(_ view: NativeFrameGhosttyView) -> UInt {
    // A delayed callback from a closed surface must never hit a new tab
    // whose NSView happens to reuse the same allocation.
    nextToken += 1
    activeViews[nextToken] = WeakViewBox(view)
    return nextToken
  }

  func unregisterView(address: UInt) {
    activeViews.removeValue(forKey: address)
  }

  func view(forAddress address: UInt) -> NativeFrameGhosttyView? {
    activeViews[address]?.view
  }

  func shutdown() {
    appearanceObservation?.invalidate()
    appearanceObservation = nil
    for view in activeViews.values.compactMap(\.view) { view.teardown() }
    activeViews.removeAll()
    for observer in observers { NotificationCenter.default.removeObserver(observer) }
    observers.removeAll()
    let retiringApp = app
    app = nil
    if let retiringApp { ghostty_app_free(retiringApp) }
    if let config { ghostty_config_free(config) }
    config = nil
  }

  func ensureReady() -> ghostty_app_t? {
    if let app { return app }
    guard !initialized else { return nil }
    initialized = true

    // Export bundled Ghostty resources and terminfo before ghostty_init so
    // Finder/LaunchServices launches find them without overwriting user overrides.
    NativeFrameBundledResources.apply()

    // Pass argc=1 so Ghostty reads only argv[0] and never parses Vibecrafted.app flags.
    guard ghostty_init(1, CommandLine.unsafeArgv) == GHOSTTY_SUCCESS else {
      lifecycleLog("native-frame.ghostty_init failed")
      return nil
    }

    guard let cfg = ghostty_config_new() else {
      lifecycleLog("native-frame.ghostty_config_new failed")
      return nil
    }
    // Do not import an external Ghostty profile's command, key bindings
    // or Option-as-Alt settings into the embedded login shell.
    if let profile = Bundle.main.path(forResource: "NativeTerminal", ofType: "conf") {
      profile.withCString { ghostty_config_load_file(cfg, $0) }
    }
    ghostty_config_finalize(cfg)
    self.config = cfg

    var runtimeCfg = Self.callbacks()
    guard let createdApp = ghostty_app_new(&runtimeCfg, cfg) else {
      lifecycleLog("native-frame.ghostty_app_new failed")
      ghostty_config_free(cfg)
      self.config = nil
      return nil
    }

    self.app = createdApp
    ghostty_app_set_focus(createdApp, NSApp.isActive)
    updateAppColorScheme()
    installObservers()
    lifecycleLog("native-frame.ghostty_app ready")
    return createdApp
  }

  // Swift 6 inserts an executor check *before* a C closure's first line
  // when created on MainActor. Ghostty wakes us from the renderer thread.
  // Build every trampoline outside the actor and hop only for AppKit work.
  nonisolated private static func callbacks() -> ghostty_runtime_config_s {
    ghostty_runtime_config_s(
      userdata: nil,
      supports_selection_clipboard: false,
      wakeup_cb: { _ in
        DispatchQueue.main.async {
          MainActor.assumeIsolated {
            NativeFrameGhosttyRuntime.shared.tick()
          }
        }
      },
      // Borrowed pointers below are used synchronously on the checked main
      // thread only. No pointer crosses an asynchronous dispatch.
      action_cb: { app, target, action in
        guard Thread.isMainThread, let app else { return false }
        nonisolated(unsafe) let borrowedApp = app
        return MainActor.assumeIsolated {
          NativeFrameGhosttyRuntime.shared.handleAction(app: borrowedApp, target: target, action: action)
        }
      },
      read_clipboard_cb: { userdata, _, state in
        guard Thread.isMainThread, let userdata else { return false }
        let token = UInt(bitPattern: userdata)
        nonisolated(unsafe) let borrowedState = state
        return MainActor.assumeIsolated {
          let view = NativeFrameGhosttyRuntime.shared.view(forAddress: token)
          return view?.completeClipboardRead(state: borrowedState) ?? false
        }
      },
      confirm_read_clipboard_cb: { userdata, str, state, request in
        guard Thread.isMainThread, let userdata else { return }
        let token = UInt(bitPattern: userdata)
        let text = str.map { String(cString: $0) } ?? ""
        nonisolated(unsafe) let borrowedState = state
        MainActor.assumeIsolated {
          let view = NativeFrameGhosttyRuntime.shared.view(forAddress: token)
          view?.confirmClipboardRead(text: text, state: borrowedState, request: request)
        }
      },
      write_clipboard_cb: { _, _, content, len, confirm in
        guard Thread.isMainThread, !confirm, let content, len > 0 else { return }
        nonisolated(unsafe) let borrowedContent = content
        MainActor.assumeIsolated {
          NativeFrameGhosttyRuntime.writeClipboard(content: borrowedContent, count: len)
        }
      },
      close_surface_cb: { userdata, _ in
        guard let userdata else { return }
        let address = UInt(bitPattern: userdata)
        DispatchQueue.main.async {
          MainActor.assumeIsolated {
            NativeFrameGhosttyRuntime.shared.view(forAddress: address)?.handleSurfaceClosed()
          }
        }
      }
    )
  }

  func tick() {
    guard let app else { return }
    ghostty_app_tick(app)
  }

  private func installObservers() {
    appearanceObservation = NSApp.observe(\.effectiveAppearance, options: [.new]) { [weak self] _, _ in
      DispatchQueue.main.async { [weak self] in
        MainActor.assumeIsolated { self?.handleSystemAppearanceChanged() }
      }
    }
    let center = NotificationCenter.default
    observers.append(
      center.addObserver(
        forName: NSApplication.didBecomeActiveNotification,
        object: nil,
        queue: .main
      ) { [weak self] _ in
        MainActor.assumeIsolated {
          guard let app = self?.app else { return }
          ghostty_app_set_focus(app, true)
        }
      }
    )
    observers.append(
      center.addObserver(
        forName: NSApplication.didResignActiveNotification,
        object: nil,
        queue: .main
      ) { [weak self] _ in
        MainActor.assumeIsolated {
          guard let app = self?.app else { return }
          ghostty_app_set_focus(app, false)
        }
      }
    )
    observers.append(
      center.addObserver(
        forName: NSTextInputContext.keyboardSelectionDidChangeNotification,
        object: nil,
        queue: .main
      ) { [weak self] _ in
        MainActor.assumeIsolated {
          guard let app = self?.app else { return }
          ghostty_app_keyboard_changed(app)
        }
      }
    )
  }

  private func handleSystemAppearanceChanged() {
    updateAppColorScheme()
    for view in activeViews.values.compactMap(\.view) { view.syncAppearance() }
  }

  private func updateAppColorScheme() {
    guard let app else { return }
    let dark = NSApp.effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
    ghostty_app_set_color_scheme(app, dark ? GHOSTTY_COLOR_SCHEME_DARK : GHOSTTY_COLOR_SCHEME_LIGHT)
  }

  private func handleAction(
    app: ghostty_app_t,
    target: ghostty_target_s,
    action: ghostty_action_s
  ) -> Bool {
    let targetView: NativeFrameGhosttyView? = {
      guard target.tag == GHOSTTY_TARGET_SURFACE,
        let surface = target.target.surface,
        let userdata = ghostty_surface_userdata(surface)
      else { return nil }
      return NativeFrameGhosttyRuntime.shared.view(forAddress: UInt(bitPattern: userdata))
    }()

    switch action.tag {
    case GHOSTTY_ACTION_SET_TITLE:
      if let cTitle = action.action.set_title.title {
        let title = String(cString: cTitle)
        targetView?.handleTitleChange(title)
      }
      return true

    case GHOSTTY_ACTION_CELL_SIZE:
      let cell = action.action.cell_size
      targetView?.updateCellSize(CGSize(width: Double(cell.width), height: Double(cell.height)))
      return true

    case GHOSTTY_ACTION_MOUSE_SHAPE:
      targetView?.updateMouseCursor(action.action.mouse_shape)
      return true

    case GHOSTTY_ACTION_OPEN_URL:
      let openURL = action.action.open_url
      if let rawPtr = openURL.url, openURL.len > 0 {
        let data = Data(bytes: rawPtr, count: Int(openURL.len))
        if let urlString = String(data: data, encoding: .utf8),
          let url = URL(string: urlString),
          url.scheme == "http" || url.scheme == "https"
        {
          NSWorkspace.shared.open(url)
        }
      }
      return true

    case GHOSTTY_ACTION_SHOW_CHILD_EXITED:
      let exitCode = action.action.child_exited.exit_code
      targetView?.handleChildExited(exitCode: exitCode)
      return true

    case GHOSTTY_ACTION_RING_BELL:
      NSSound.beep()
      return true

    case GHOSTTY_ACTION_RELOAD_CONFIG:
      if let cfg = self.config {
        ghostty_app_update_config(app, cfg)
      }
      return true

    default:
      return false
    }
  }

  private static func writeClipboard(
    content: UnsafePointer<ghostty_clipboard_content_s>,
    count: Int
  ) {
    let buffer = UnsafeBufferPointer(start: content, count: count)
    var plainText: String?
    for item in buffer {
      guard let dataPtr = item.data else { continue }
      let mime = item.mime.map { String(cString: $0) } ?? "text/plain"
      if mime.hasPrefix("text/plain") {
        plainText = String(cString: dataPtr)
        break
      }
      if plainText == nil {
        plainText = String(cString: dataPtr)
      }
    }
    guard let plainText else { return }
    let pasteboard = NSPasteboard.general
    pasteboard.clearContents()
    pasteboard.setString(plainText, forType: .string)
  }
}

// MARK: - Embedded Metal NSView + NSTextInputClient (UTF-8 / IME / Polish diacritics)

@MainActor
final class NativeFrameGhosttyView: NSView, @preconcurrency NSTextInputClient {
  nonisolated(unsafe) private var surface: ghostty_surface_t?
  nonisolated(unsafe) private var registeredAddress: UInt?
  private var trackingArea: NSTrackingArea?
  nonisolated(unsafe) private var windowObservers: [NSObjectProtocol] = []
  private var markedTextStorage = NSMutableAttributedString()
  private var keyTextAccumulator: [String]?
  private var cellSize = CGSize(width: 9, height: 18)
  private var currentCursor: NSCursor = .iBeam
  private var surfaceClosed = false
  private var active = false
  private var wantsFocus = false
  private var lastPixelSize = CGSize.zero
  private var lastScale = CGSize.zero

  var onTitleChange: ((String) -> Void)?
  var onProcessExited: ((UInt32?) -> Void)?

  override var acceptsFirstResponder: Bool { active }
  override var isOpaque: Bool { true }

  init(launch: NativeTerminalLaunch) {
    // Non-zero initial frame so Metal creates valid initial drawable bounds.
    super.init(frame: NSRect(x: 0, y: 0, width: 960, height: 640))
    // IMPORTANT: Do NOT set `wantsLayer = true` before `ghostty_surface_new`.
    // Ghostty's Metal renderer installs its own IOSurfaceLayer as a layer-hosting
    // view by setting `view.layer` before `view.wantsLayer = true`.
    attachSurface(launch: launch)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) {
    fatalError("init(coder:) is not supported")
  }

  deinit {
    let remainingSurface = surface
    surface = nil
    let remainingAddress = registeredAddress
    registeredAddress = nil
    let remainingObservers = windowObservers
    windowObservers.removeAll()
    for observer in remainingObservers {
      NotificationCenter.default.removeObserver(observer)
    }
    if Thread.isMainThread {
      MainActor.assumeIsolated {
        if let remainingAddress {
          NativeFrameGhosttyRuntime.shared.unregisterView(address: remainingAddress)
        }
        guard NativeFrameGhosttyRuntime.shared.app != nil else { return }
        if let remainingSurface {
          ghostty_surface_free(remainingSurface)
        }
      }
    } else if remainingSurface != nil || remainingAddress != nil {
      let surfaceBits = remainingSurface.map { UInt(bitPattern: $0) }
      DispatchQueue.main.async {
        MainActor.assumeIsolated {
          if let remainingAddress {
            NativeFrameGhosttyRuntime.shared.unregisterView(address: remainingAddress)
          }
          // Shutdown may have freed the app while this cleanup was queued.
          guard NativeFrameGhosttyRuntime.shared.app != nil else { return }
          if let surfaceBits, let ptr = UnsafeMutableRawPointer(bitPattern: surfaceBits) {
            ghostty_surface_free(ptr)
          }
        }
      }
    }
  }

  func teardown() {
    active = false
    onTitleChange = nil
    onProcessExited = nil
    for observer in windowObservers {
      NotificationCenter.default.removeObserver(observer)
    }
    windowObservers.removeAll()
    if let trackingArea {
      removeTrackingArea(trackingArea)
      self.trackingArea = nil
    }
    if let address = registeredAddress {
      NativeFrameGhosttyRuntime.shared.unregisterView(address: address)
      registeredAddress = nil
    }
    if let surface {
      self.surface = nil
      ghostty_surface_free(surface)
    }
  }

  private func attachSurface(launch: NativeTerminalLaunch) {
    let runtime = NativeFrameGhosttyRuntime.shared
    guard let app = runtime.ensureReady() else { return }
    let envPairs = launch.environment.sorted { $0.key < $1.key }

    var cfg = ghostty_surface_config_new()
    cfg.platform_tag = GHOSTTY_PLATFORM_MACOS
    cfg.platform = ghostty_platform_u(
      macos: ghostty_platform_macos_s(nsview: Unmanaged.passUnretained(self).toOpaque())
    )
    let token = runtime.registerView(self)
    registeredAddress = token
    cfg.userdata = UnsafeMutableRawPointer(bitPattern: token)
    cfg.scale_factor = Double(window?.backingScaleFactor ?? NSScreen.main?.backingScaleFactor ?? 2.0)
    cfg.context = GHOSTTY_SURFACE_CONTEXT_TAB

    let wdCString = strdup(launch.workingDirectory.path)
    let cmdCString = strdup(launch.command)
    var cKeys: [UnsafeMutablePointer<CChar>?] = []
    var cVals: [UnsafeMutablePointer<CChar>?] = []
    var cEnvVars: [ghostty_env_var_s] = []
    cKeys.reserveCapacity(envPairs.count)
    cVals.reserveCapacity(envPairs.count)
    cEnvVars.reserveCapacity(envPairs.count)

    for (key, value) in envPairs {
      let k = strdup(key)
      let v = strdup(value)
      cKeys.append(k)
      cVals.append(v)
      cEnvVars.append(ghostty_env_var_s(key: k, value: v))
    }

    defer {
      if let wdCString { free(wdCString) }
      if let cmdCString { free(cmdCString) }
      for ptr in cKeys { if let ptr { free(ptr) } }
      for ptr in cVals { if let ptr { free(ptr) } }
    }

    cfg.working_directory = wdCString.map { UnsafePointer($0) }
    cfg.command = cmdCString.map { UnsafePointer($0) }

    let createdSurface: ghostty_surface_t? = cEnvVars.withUnsafeMutableBufferPointer { buffer in
      cfg.env_vars = buffer.baseAddress
      cfg.env_var_count = buffer.count
      return ghostty_surface_new(app, &cfg)
    }

    guard let createdSurface else {
      runtime.unregisterView(address: token)
      registeredAddress = nil
      lifecycleLog("native-frame.ghostty_surface_new failed")
      return
    }
    self.surface = createdSurface
    syncAppearance()
    syncMetrics()
    updateTrackingAreas()
  }

  // MARK: - Window, Backing Scale, Layout & Focus

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    syncAppearance()
    for observer in windowObservers {
      NotificationCenter.default.removeObserver(observer)
    }
    windowObservers.removeAll()

    guard let window else { return }
    let center = NotificationCenter.default
    windowObservers.append(
      center.addObserver(
        forName: NSWindow.didChangeScreenNotification,
        object: window,
        queue: .main
      ) { [weak self] _ in
        MainActor.assumeIsolated {
          self?.syncDisplayAndMetrics()
        }
      }
    )
    windowObservers.append(
      center.addObserver(
        forName: NSWindow.didBecomeKeyNotification,
        object: window,
        queue: .main
      ) { [weak self] _ in
        MainActor.assumeIsolated {
          guard let self, let surface = self.surface else { return }
          let focused = self.window?.firstResponder === self
          ghostty_surface_set_focus(surface, focused)
        }
      }
    )
    windowObservers.append(
      center.addObserver(
        forName: NSWindow.didResignKeyNotification,
        object: window,
        queue: .main
      ) { [weak self] _ in
        MainActor.assumeIsolated {
          guard let surface = self?.surface else { return }
          ghostty_surface_set_focus(surface, false)
        }
      }
    )
    syncDisplayAndMetrics()
    scheduleFocus()
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    syncAppearance()
  }

  override func viewDidChangeBackingProperties() {
    super.viewDidChangeBackingProperties()
    syncDisplayAndMetrics()
  }

  override func layout() {
    super.layout()
    syncMetrics()
  }

  override func setFrameSize(_ newSize: NSSize) {
    super.setFrameSize(newSize)
    syncMetrics()
  }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    if let trackingArea {
      removeTrackingArea(trackingArea)
    }
    let area = NSTrackingArea(
      rect: bounds,
      options: [.mouseEnteredAndExited, .mouseMoved, .inVisibleRect, .activeInKeyWindow],
      owner: self,
      userInfo: nil
    )
    addTrackingArea(area)
    trackingArea = area
  }

  override func resetCursorRects() {
    addCursorRect(bounds, cursor: currentCursor)
  }

  override func becomeFirstResponder() -> Bool {
    let accepted = super.becomeFirstResponder()
    if accepted, let surface {
      ghostty_surface_set_focus(surface, true)
    }
    return accepted
  }

  override func resignFirstResponder() -> Bool {
    let resigned = super.resignFirstResponder()
    if resigned, let surface {
      ghostty_surface_set_focus(surface, false)
    }
    return resigned
  }

  func updatePresentation(active: Bool, wantsFocus: Bool) {
    guard let surface else {
      DispatchQueue.main.async { [weak self] in self?.handleSurfaceClosed() }
      return
    }
    guard active != self.active || wantsFocus != self.wantsFocus else { return }
    self.active = active
    self.wantsFocus = wantsFocus
    isHidden = !active
    ghostty_surface_set_occlusion(surface, active)
    if !active {
      if window?.firstResponder === self { window?.makeFirstResponder(nil) }
      ghostty_surface_set_focus(surface, false)
    } else {
      syncAppearance()
      syncDisplayAndMetrics()
      ghostty_surface_refresh(surface)
      scheduleFocus()
    }
  }

  private func scheduleFocus() {
    DispatchQueue.main.async { [weak self] in
      guard let self, self.active, self.wantsFocus else { return }
      self.focusSurface()
    }
  }

  func focusSurface() {
    guard active, let window, window.makeFirstResponder(self), let surface else { return }
    ghostty_surface_set_focus(surface, window.isKeyWindow && window.firstResponder === self)
  }

  private func syncDisplayAndMetrics() {
    guard let surface else { return }
    if let screenNumber = window?.screen?.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber {
      ghostty_surface_set_display_id(surface, screenNumber.uint32Value)
    }
    syncMetrics()
  }

  private func syncMetrics() {
    guard let surface, bounds.width > 0, bounds.height > 0 else { return }
    let backing = convertToBacking(bounds)
    let xScale = max(1.0, backing.width / bounds.width)
    let yScale = max(1.0, backing.height / bounds.height)
    let scale = CGSize(width: xScale, height: yScale)
    let size = CGSize(width: backing.width.rounded(), height: backing.height.rounded())
    guard size != lastPixelSize || scale != lastScale else { return }
    lastPixelSize = size
    lastScale = scale
    ghostty_surface_set_content_scale(surface, xScale, yScale)
    let pxWidth = UInt32(max(1, Int(backing.width.rounded())))
    let pxHeight = UInt32(max(1, Int(backing.height.rounded())))
    ghostty_surface_set_size(surface, pxWidth, pxHeight)
    ghostty_surface_refresh(surface)
  }

  func syncAppearance() {
    guard let surface else { return }
    let appearance = window?.effectiveAppearance ?? NSApp.effectiveAppearance
    let dark = appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
    ghostty_surface_set_color_scheme(
      surface,
      dark ? GHOSTTY_COLOR_SCHEME_DARK : GHOSTTY_COLOR_SCHEME_LIGHT
    )
  }

  // MARK: - Imperative Actions (Composer & Zoom)

  func sendText(_ text: String, pressEnter: Bool) -> Bool {
    guard active, !surfaceClosed, let surface else { return false }
    if !text.isEmpty {
      let bytes = Array(text.utf8)
      bytes.withUnsafeBytes { raw in
        guard let base = raw.baseAddress?.assumingMemoryBound(to: CChar.self) else { return }
        ghostty_surface_text(surface, base, UInt(bytes.count))
      }
    }
    if pressEnter {
      var ret = ghostty_input_key_s()
      ret.action = GHOSTTY_ACTION_PRESS
      ret.keycode = UInt32(kVK_Return)
      ret.unshifted_codepoint = 0x0D
      ret.mods = GHOSTTY_MODS_NONE
      ret.consumed_mods = GHOSTTY_MODS_NONE
      ret.composing = false
      "\r".withCString { ptr in
        ret.text = ptr
        _ = ghostty_surface_key(surface, ret)
      }
      ret.action = GHOSTTY_ACTION_RELEASE
      ret.text = nil
      _ = ghostty_surface_key(surface, ret)
    }
    return true
  }

  func adjustFontSize(delta: Int) {
    guard surface != nil else { return }
    let action: String
    if delta == 0 {
      action = "reset_font_size"
    } else if delta > 0 {
      action = "increase_font_size:\(delta)"
    } else {
      action = "decrease_font_size:\(-delta)"
    }
    _ = performBindingAction(action)
  }

  private func performBindingAction(_ action: String) -> Bool {
    guard let surface else { return false }
    let bytes = Array(action.utf8)
    return bytes.withUnsafeBytes { raw in
      guard let base = raw.baseAddress?.assumingMemoryBound(to: CChar.self) else { return false }
      return ghostty_surface_binding_action(surface, base, UInt(bytes.count))
    }
  }

  // MARK: - Runtime Callbacks

  func handleTitleChange(_ title: String) {
    onTitleChange?(title)
  }

  func updateCellSize(_ size: CGSize) {
    if size.width > 0, size.height > 0 {
      cellSize = size
    }
  }

  func updateMouseCursor(_ shape: ghostty_action_mouse_shape_e) {
    switch shape {
    case GHOSTTY_MOUSE_SHAPE_POINTER: currentCursor = .pointingHand
    case GHOSTTY_MOUSE_SHAPE_TEXT: currentCursor = .iBeam
    case GHOSTTY_MOUSE_SHAPE_CROSSHAIR: currentCursor = .crosshair
    case GHOSTTY_MOUSE_SHAPE_GRAB: currentCursor = .openHand
    case GHOSTTY_MOUSE_SHAPE_GRABBING: currentCursor = .closedHand
    default: currentCursor = .arrow
    }
    window?.invalidateCursorRects(for: self)
  }

  func handleChildExited(exitCode: UInt32) {
    surfaceClosed = true
    onProcessExited?(exitCode)
  }

  func handleSurfaceClosed() {
    guard !surfaceClosed else { return }
    surfaceClosed = true
    onProcessExited?(nil)
  }

  func completeClipboardRead(state: UnsafeMutableRawPointer?) -> Bool {
    guard let surface else { return false }
    let value = NSPasteboard.general.string(forType: .string) ?? ""
    value.withCString { ptr in
      ghostty_surface_complete_clipboard_request(surface, ptr, state, false)
    }
    return true
  }

  func confirmClipboardRead(
    text: String, state: UnsafeMutableRawPointer?,
    request: ghostty_clipboard_request_e
  ) {
    // Never auto-authorize OSC 52 reads or a potentially unsafe paste.
    let alert = NSAlert()
    alert.messageText = "Paste multiple lines into the terminal?"
    alert.informativeText = "Pasting can run commands immediately."
    alert.addButton(withTitle: "Cancel")
    alert.addButton(withTitle: "Paste")
    let allow = active && request == GHOSTTY_CLIPBOARD_REQUEST_PASTE
      && alert.runModal() == .alertSecondButtonReturn
    guard let surface else { return }
    (allow ? text : "").withCString { ghostty_surface_complete_clipboard_request(surface, $0, state, true) }
  }

  // MARK: - Keyboard & IME Handling

  override func performKeyEquivalent(with event: NSEvent) -> Bool {
    guard event.type == .keyDown, window?.firstResponder === self else {
      return super.performKeyEquivalent(with: event)
    }
    let mods = event.modifierFlags.intersection([.command, .control, .option, .shift])
    let key = event.charactersIgnoringModifiers?.lowercased() ?? ""

    // Keep standard macOS app/window/deck shortcuts owned by AppKit & SwiftUI.
    if mods == [.command, .shift], key == "=" || key == "+" {
      return performBindingAction("increase_font_size:1")
    }
    if mods == .command {
      switch key {
      case "c":
        if let surface, ghostty_surface_has_selection(surface) {
          _ = performBindingAction("copy_to_clipboard")
          return true
        }
        return false
      case "k": return performBindingAction("clear_screen")
      case "v":
        return performBindingAction("paste_from_clipboard")
      case "+", "=":
        return performBindingAction("increase_font_size:1")
      case "-":
        return performBindingAction("decrease_font_size:1")
      case "0":
        return performBindingAction("reset_font_size")
      case "q", "w", "h", "m", ",", "e", "t":
        return false
      default:
        break
      }
    }

    // Forward Ctrl+chords (e.g. Ctrl+O / Ctrl+C / Ctrl+D) directly to Ghostty
    // so AppKit does not intercept them as key equivalents.
    if mods.contains(.control) && !mods.contains(.command) {
      keyDown(with: event)
      return true
    }

    return super.performKeyEquivalent(with: event)
  }

  override func keyDown(with event: NSEvent) {
    guard let surface else {
      interpretKeyEvents([event])
      return
    }

    let translatedMods = Self.eventModifiers(
      from: ghostty_surface_key_translation_mods(surface, Self.ghosttyModifiers(event.modifierFlags))
    )
    var effectiveMods = event.modifierFlags
    for flag in [NSEvent.ModifierFlags.shift, .control, .option, .command] {
      if translatedMods.contains(flag) {
        effectiveMods.insert(flag)
      } else {
        effectiveMods.remove(flag)
      }
    }

    let translationEvent: NSEvent
    if effectiveMods == event.modifierFlags {
      translationEvent = event
    } else {
      translationEvent = NSEvent.keyEvent(
        with: event.type,
        location: event.locationInWindow,
        modifierFlags: effectiveMods,
        timestamp: event.timestamp,
        windowNumber: event.windowNumber,
        context: nil,
        characters: event.characters(byApplyingModifiers: effectiveMods) ?? "",
        charactersIgnoringModifiers: event.charactersIgnoringModifiers ?? "",
        isARepeat: event.isARepeat,
        keyCode: event.keyCode
      ) ?? event
    }

    let action = event.isARepeat ? GHOSTTY_ACTION_REPEAT : GHOSTTY_ACTION_PRESS
    let markedBefore = markedTextStorage.length > 0
    keyTextAccumulator = []
    defer { keyTextAccumulator = nil }

    interpretKeyEvents([translationEvent])
    syncPreedit(clearIfNeeded: markedBefore)

    let composing = markedTextStorage.length > 0 || markedBefore
    if let accumulated = keyTextAccumulator, !accumulated.isEmpty {
      for text in accumulated {
        sendKeyEvent(
          action: action,
          event: event,
          translationMods: translationEvent.modifierFlags,
          text: text,
          composing: false
        )
      }
    } else {
      sendKeyEvent(
        action: action,
        event: event,
        translationMods: translationEvent.modifierFlags,
        text: Self.ghosttyCharacters(for: translationEvent),
        composing: composing
      )
    }
  }

  override func keyUp(with event: NSEvent) {
    sendKeyEvent(
      action: GHOSTTY_ACTION_RELEASE,
      event: event,
      translationMods: event.modifierFlags,
      text: nil,
      composing: false
    )
  }

  override func flagsChanged(with event: NSEvent) {
    let modFlag: NSEvent.ModifierFlags
    switch Int(event.keyCode) {
    case kVK_Shift, kVK_RightShift: modFlag = .shift
    case kVK_Control, kVK_RightControl: modFlag = .control
    case kVK_Option, kVK_RightOption: modFlag = .option
    case kVK_Command, kVK_RightCommand: modFlag = .command
    default: return
    }
    let action: ghostty_input_action_e = event.modifierFlags.contains(modFlag)
      ? GHOSTTY_ACTION_PRESS : GHOSTTY_ACTION_RELEASE
    sendKeyEvent(
      action: action,
      event: event,
      translationMods: event.modifierFlags,
      text: nil,
      composing: false
    )
  }

  override func doCommand(by selector: Selector) {
    // Intentionally silence AppKit NSBeep for unbound terminal key sequences.
  }

  private func sendKeyEvent(
    action: ghostty_input_action_e,
    event: NSEvent,
    translationMods: NSEvent.ModifierFlags,
    text: String?,
    composing: Bool
  ) {
    guard let surface else { return }
    var keyEv = ghostty_input_key_s()
    keyEv.action = action
    keyEv.keycode = UInt32(event.keyCode)
    keyEv.mods = Self.ghosttyModifiers(event.modifierFlags)
    keyEv.consumed_mods = Self.ghosttyModifiers(
      translationMods.subtracting([.control, .command])
    )
    keyEv.composing = composing
    keyEv.unshifted_codepoint = 0
    if event.type == .keyDown || event.type == .keyUp,
      let chars = event.characters(byApplyingModifiers: []),
      let scalar = chars.unicodeScalars.first
    {
      keyEv.unshifted_codepoint = scalar.value
    }

    if let text, !text.isEmpty, let firstScalar = text.unicodeScalars.first, firstScalar.value >= 0x20 {
      text.withCString { ptr in
        keyEv.text = ptr
        _ = ghostty_surface_key(surface, keyEv)
      }
    } else {
      keyEv.text = nil
      _ = ghostty_surface_key(surface, keyEv)
    }
  }

  private func syncPreedit(clearIfNeeded: Bool = true) {
    guard let surface else { return }
    if markedTextStorage.length > 0 {
      let str = markedTextStorage.string
      let bytes = Array(str.utf8)
      bytes.withUnsafeBytes { raw in
        guard let base = raw.baseAddress?.assumingMemoryBound(to: CChar.self) else { return }
        ghostty_surface_preedit(surface, base, UInt(bytes.count))
      }
    } else if clearIfNeeded {
      ghostty_surface_preedit(surface, nil, 0)
    }
  }

  // MARK: - NSTextInputClient

  func insertText(_ string: Any, replacementRange: NSRange) {
    let text: String
    if let attributed = string as? NSAttributedString {
      text = attributed.string
    } else if let plain = string as? String {
      text = plain
    } else {
      return
    }
    unmarkText()
    if var acc = keyTextAccumulator {
      acc.append(text)
      keyTextAccumulator = acc
    } else if !text.isEmpty {
      _ = sendText(text, pressEnter: false)
    }
  }

  func setMarkedText(_ string: Any, selectedRange: NSRange, replacementRange: NSRange) {
    if let attributed = string as? NSAttributedString {
      markedTextStorage = NSMutableAttributedString(attributedString: attributed)
    } else if let plain = string as? String {
      markedTextStorage = NSMutableAttributedString(string: plain)
    }
    if keyTextAccumulator == nil {
      syncPreedit()
    }
  }

  func unmarkText() {
    if markedTextStorage.length > 0 {
      markedTextStorage.mutableString.setString("")
      syncPreedit()
    }
  }

  func selectedRange() -> NSRange {
    NSRange(location: NSNotFound, length: 0)
  }

  func markedRange() -> NSRange {
    markedTextStorage.length > 0
      ? NSRange(location: 0, length: markedTextStorage.length)
      : NSRange(location: NSNotFound, length: 0)
  }

  func hasMarkedText() -> Bool {
    markedTextStorage.length > 0
  }

  func attributedSubstring(
    forProposedRange range: NSRange,
    actualRange: NSRangePointer?
  ) -> NSAttributedString? {
    nil
  }

  func validAttributesForMarkedText() -> [NSAttributedString.Key] {
    []
  }

  func firstRect(forCharacterRange range: NSRange, actualRange: NSRangePointer?) -> NSRect {
    guard let surface else { return .zero }
    var x: Double = 0
    var y: Double = 0
    var width: Double = cellSize.width
    var height: Double = cellSize.height
    ghostty_surface_ime_point(surface, &x, &y, &width, &height)
    let viewRect = NSRect(
      x: x,
      y: bounds.height - y,
      width: width,
      height: max(height, cellSize.height)
    )
    let winRect = convert(viewRect, to: nil)
    return window?.convertToScreen(winRect) ?? winRect
  }

  func characterIndex(for point: NSPoint) -> Int {
    0
  }

  // MARK: - Mouse & Trackpad Events

  override func mouseDown(with event: NSEvent) {
    focusSurface()
    sendMousePos(event)
    sendMouseButton(event, button: GHOSTTY_MOUSE_LEFT, state: GHOSTTY_MOUSE_PRESS)
  }

  override func mouseUp(with event: NSEvent) {
    sendMousePos(event)
    sendMouseButton(event, button: GHOSTTY_MOUSE_LEFT, state: GHOSTTY_MOUSE_RELEASE)
  }

  override func rightMouseDown(with event: NSEvent) {
    focusSurface()
    sendMousePos(event)
    sendMouseButton(event, button: GHOSTTY_MOUSE_RIGHT, state: GHOSTTY_MOUSE_PRESS)
  }

  override func rightMouseUp(with event: NSEvent) {
    sendMousePos(event)
    sendMouseButton(event, button: GHOSTTY_MOUSE_RIGHT, state: GHOSTTY_MOUSE_RELEASE)
  }

  override func otherMouseDown(with event: NSEvent) {
    focusSurface()
    sendMousePos(event)
    sendMouseButton(event, button: GHOSTTY_MOUSE_MIDDLE, state: GHOSTTY_MOUSE_PRESS)
  }

  override func otherMouseUp(with event: NSEvent) {
    sendMousePos(event)
    sendMouseButton(event, button: GHOSTTY_MOUSE_MIDDLE, state: GHOSTTY_MOUSE_RELEASE)
  }

  override func mouseDragged(with event: NSEvent) {
    sendMousePos(event)
  }

  override func rightMouseDragged(with event: NSEvent) {
    sendMousePos(event)
  }

  override func otherMouseDragged(with event: NSEvent) {
    sendMousePos(event)
  }

  override func mouseMoved(with event: NSEvent) {
    sendMousePos(event)
  }

  override func mouseExited(with event: NSEvent) {
    guard let surface else { return }
    ghostty_surface_mouse_pos(surface, -1, -1, Self.ghosttyModifiers(event.modifierFlags))
  }

  override func scrollWheel(with event: NSEvent) {
    guard let surface else { return }
    var x = event.scrollingDeltaX
    var y = event.scrollingDeltaY
    let precision = event.hasPreciseScrollingDeltas
    if precision {
      x *= 2
      y *= 2
    }
    var mods: Int32 = precision ? 1 : 0
    let momentumCode: Int32
    switch event.momentumPhase {
    case .began: momentumCode = 1
    case .stationary: momentumCode = 2
    case .changed: momentumCode = 3
    case .ended: momentumCode = 4
    case .cancelled: momentumCode = 5
    case .mayBegin: momentumCode = 6
    default: momentumCode = 0
    }
    mods |= (momentumCode << 1)
    ghostty_surface_mouse_scroll(surface, x, y, mods)
  }

  private func sendMousePos(_ event: NSEvent) {
    guard let surface else { return }
    let point = convert(event.locationInWindow, from: nil)
    ghostty_surface_mouse_pos(
      surface,
      Double(point.x),
      Double(bounds.height - point.y),
      Self.ghosttyModifiers(event.modifierFlags)
    )
  }

  private func sendMouseButton(
    _ event: NSEvent,
    button: ghostty_input_mouse_button_e,
    state: ghostty_input_mouse_state_e
  ) {
    guard let surface else { return }
    _ = ghostty_surface_mouse_button(
      surface,
      state,
      button,
      Self.ghosttyModifiers(event.modifierFlags)
    )
  }

  // MARK: - Modifier & Character Helpers

  private static func ghosttyModifiers(_ flags: NSEvent.ModifierFlags) -> ghostty_input_mods_e {
    var mods: UInt32 = GHOSTTY_MODS_NONE.rawValue
    if flags.contains(.shift) { mods |= GHOSTTY_MODS_SHIFT.rawValue }
    if flags.contains(.control) { mods |= GHOSTTY_MODS_CTRL.rawValue }
    if flags.contains(.option) { mods |= GHOSTTY_MODS_ALT.rawValue }
    if flags.contains(.command) { mods |= GHOSTTY_MODS_SUPER.rawValue }
    if flags.contains(.capsLock) { mods |= GHOSTTY_MODS_CAPS.rawValue }

    let raw = flags.rawValue
    if raw & UInt(NX_DEVICERSHIFTKEYMASK) != 0 { mods |= GHOSTTY_MODS_SHIFT_RIGHT.rawValue }
    if raw & UInt(NX_DEVICERCTLKEYMASK) != 0 { mods |= GHOSTTY_MODS_CTRL_RIGHT.rawValue }
    if raw & UInt(NX_DEVICERALTKEYMASK) != 0 { mods |= GHOSTTY_MODS_ALT_RIGHT.rawValue }
    if raw & UInt(NX_DEVICERCMDKEYMASK) != 0 { mods |= GHOSTTY_MODS_SUPER_RIGHT.rawValue }
    return ghostty_input_mods_e(mods)
  }

  private static func eventModifiers(from mods: ghostty_input_mods_e) -> NSEvent.ModifierFlags {
    var flags: NSEvent.ModifierFlags = []
    if mods.rawValue & GHOSTTY_MODS_SHIFT.rawValue != 0 { flags.insert(.shift) }
    if mods.rawValue & GHOSTTY_MODS_CTRL.rawValue != 0 { flags.insert(.control) }
    if mods.rawValue & GHOSTTY_MODS_ALT.rawValue != 0 { flags.insert(.option) }
    if mods.rawValue & GHOSTTY_MODS_SUPER.rawValue != 0 { flags.insert(.command) }
    return flags
  }

  private static func ghosttyCharacters(for event: NSEvent) -> String? {
    guard let chars = event.characters else { return nil }
    if chars.count == 1, let scalar = chars.unicodeScalars.first {
      if scalar.value < 0x20 {
        return event.characters(byApplyingModifiers: event.modifierFlags.subtracting(.control))
      }
      if scalar.value >= 0xF700 && scalar.value <= 0xF8FF {
        return nil
      }
    }
    return chars
  }
}

// MARK: - SwiftUI Representable

struct NativeFrameGhosttyRepresentable: NSViewRepresentable {
  let launch: NativeTerminalLaunch
  let handle: NativeFrameSurfaceHandle
  let active: Bool
  let wantsFocus: Bool
  var onTitleChange: (String) -> Void
  var onProcessExited: (UInt32?) -> Void

  func sizeThatFits(_ proposal: ProposedViewSize, nsView: NativeFrameGhosttyView,
    context: Context) -> CGSize? {
    proposal.replacingUnspecifiedDimensions(by: .zero)
  }

  func makeNSView(context: Context) -> NativeFrameGhosttyView {
    let view = NativeFrameGhosttyView(launch: launch)
    view.onTitleChange = onTitleChange
    view.onProcessExited = onProcessExited
    handle.view = view
    return view
  }

  func updateNSView(_ nsView: NativeFrameGhosttyView, context: Context) {
    nsView.onTitleChange = onTitleChange
    nsView.onProcessExited = onProcessExited
    handle.view = nsView
    nsView.updatePresentation(active: active, wantsFocus: wantsFocus)
  }

  static func dismantleNSView(_ nsView: NativeFrameGhosttyView, coordinator: ()) {
    nsView.teardown()
  }
}
#endif
