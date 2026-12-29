import Accelerate
import AppKit

/// A click-through subtitle under the pet. Its lifecycle is independent of replies.
final class Transcript: NSObject {
  private let panel = PetPanel(interactive: false)
  private let label = NSTextField(labelWithString: "")
  private let bars = (0..<5).map { _ in CALayer() }
  private var lastUpdate = 0.0
  private var lastSignal = 0.0
  private var reset: Timer?
  private var listening = false
  private var idle = false

  override init() {
    super.init()
    for bar in bars {
      bar.cornerRadius = 1.1
      bar.backgroundColor = PetPanel.mint.cgColor
      panel.contentView?.layer?.addSublayer(bar)
    }
    label.font = .systemFont(ofSize: 13, weight: .medium)
    label.maximumNumberOfLines = 1
    label.lineBreakMode = .byTruncatingHead
    label.textColor = .white
    panel.contentView?.addSubview(label)
  }

  private func show(_ text: String) {
    label.stringValue = text
    let width = min(292, max(98, ceil(label.intrinsicContentSize.width) + 50))
    label.frame = NSRect(x: 34, y: 6, width: width - 46, height: 18)
    panel.show(width: width, height: 30)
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
    panel.hide()
  }
}
