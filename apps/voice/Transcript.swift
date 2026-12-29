import AppKit
import Accelerate

/// A click-through subtitle under the pet. Its lifecycle is independent of replies.
final class Transcript: NSObject {
  private let panel = NSPanel(
    contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered,
    defer: false)
  private let label = NSTextField(labelWithString: "")
  private let bars = (0..<5).map { _ in CALayer() }
  private var lastUpdate = 0.0
  private var lastSignal = 0.0
  private var reset: Timer?
  private var listening = false
  private var idle = false

  override init() {
    super.init()
    panel.isOpaque = false
    panel.backgroundColor = .clear
    panel.hasShadow = true
    panel.ignoresMouseEvents = true
    panel.hidesOnDeactivate = false
    panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
    panel.level = NSWindow.Level(rawValue: NSWindow.Level.floating.rawValue + 1)
    let body = NSView(frame: .zero)
    body.wantsLayer = true
    body.layer?.backgroundColor = NSColor(srgbRed: 0.10, green: 0.11, blue: 0.15, alpha: 0.91).cgColor
    body.layer?.cornerRadius = 15
    for bar in bars {
      bar.cornerRadius = 1.1
      bar.backgroundColor = NSColor(srgbRed: 0.4, green: 0.94, blue: 0.76, alpha: 1).cgColor
      body.layer?.addSublayer(bar)
    }
    label.font = .systemFont(ofSize: 13, weight: .medium)
    label.maximumNumberOfLines = 1
    label.lineBreakMode = .byTruncatingHead
    label.textColor = .white
    body.addSubview(label)
    panel.contentView = body
  }

  @objc private func position() {
    guard let pet = panel.parent, let screen = pet.screen?.visibleFrame else { return }
    let width = min(292, max(98, ceil(label.intrinsicContentSize.width) + 50))
    let frame = pet.frame
    let x = min(max(frame.midX - width / 2, screen.minX + 6), screen.maxX - width - 6)
    // Near the menu bar the reply flips below the pet. Reserve room for it.
    let offset: CGFloat = frame.maxY + 44 > screen.maxY ? 55 : 0
    let y = max(screen.minY + 3, frame.minY - 30 - offset)
    panel.setFrame(NSRect(x: x.rounded(), y: y.rounded(), width: width, height: 30), display: true)
    label.frame = NSRect(x: 34, y: 6, width: width - 46, height: 18)
  }

  private func show(_ text: String) {
    if panel.parent == nil {
      guard let pet = NSApp.window(withWindowNumber: milkbird_pet_window_number()) else { return }
      pet.addChildWindow(panel, ordered: .above)
      NotificationCenter.default.addObserver(
        self, selector: #selector(position), name: NSWindow.didMoveNotification, object: pet)
    }
    label.stringValue = text
    position()
    if !panel.isVisible { panel.orderFrontRegardless() }
  }

  private func meter(_ level: CGFloat) {
    CATransaction.begin()
    CATransaction.setDisableActions(true)
    for (i, bar) in bars.enumerated() {
      let peak: [CGFloat] = [6, 11, 16, 10, 6]
      let h = 3 + peak[i] * level
      bar.frame = CGRect(x: 11 + CGFloat(i) * 3.8, y: (30 - h) * 0.5, width: 2.3, height: h)
    }
    CATransaction.commit()
  }

  func begin(_ message: String = "在听…") {
    reset?.invalidate()
    listening = true
    idle = true
    lastSignal = ProcessInfo.processInfo.systemUptime
    meter(0)
    show(message)
  }

  // Drive the indicator directly from input samples, even during model startup.
  func level(_ data: Data) {
    let now = ProcessInfo.processInfo.systemUptime
    guard listening, now - lastUpdate >= 0.065 else { return }
    lastUpdate = now
    var rms: Float = 0
    data.withUnsafeBytes { bytes in
      let values = bytes.bindMemory(to: Float.self)
      if let p = values.baseAddress { vDSP_rmsqv(p, 1, &rms, vDSP_Length(values.count)) }
    }
    if rms > 0.0001 { lastSignal = now }
    meter(CGFloat(min(1, max(0, (log10(max(rms, 0.0001)) + 3.5) / 2.3))))
    if idle {
      let hint = now - lastSignal > 3 ? "没有声音，检查麦克风" : "在听…"
      if label.stringValue != hint { show(hint) }
    }
  }

  func update(_ text: String, final: Bool = false) {
    reset?.invalidate()
    idle = false
    show(text)
    if final {
      reset = Timer.scheduledTimer(withTimeInterval: 2.8, repeats: false) { [weak self] _ in
        guard let self else { return }
        if self.listening { self.begin() } else { self.hide() }
      }
    }
  }

  func end() {
    listening = false
    meter(0)
    if reset?.isValid != true { hide() }
  }

  func hide() {
    listening = false
    reset?.invalidate()
    if let pet = panel.parent {
      NotificationCenter.default.removeObserver(self, name: NSWindow.didMoveNotification, object: pet)
      pet.removeChildWindow(panel)
    }
    panel.orderOut(nil)
  }
}
