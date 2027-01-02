import AppKit

/// Longer questions and concrete room suggestions stay legible while the composer is open.
final class AnswerPanel {
  private let panel = PetPanel(interactive: false, above: true)
  private let label = NSTextField(wrappingLabelWithString: "")
  private var timeout: Timer?

  init() {
    label.textColor = .white
    label.font = .systemFont(ofSize: 14, weight: .medium)
    label.maximumNumberOfLines = 0
    label.lineBreakMode = .byCharWrapping
    panel.contentView?.addSubview(label)
  }

  func show(_ text: String) {
    label.stringValue = text
    let width: CGFloat = 280
    label.preferredMaxLayoutWidth = width
    let height = ceil(label.cell?.cellSize(forBounds: NSRect(
      x: 0, y: 0, width: width, height: 1000)).height ?? 80) + 4
    label.frame = NSRect(x: 14, y: 11, width: width, height: height)
    panel.show(width: width + 28, height: height + 22)
    timeout?.invalidate()
    timeout = Timer.scheduledTimer(withTimeInterval: max(7, Double(text.count) / 6), repeats: false) {
      [weak self] _ in self?.hide()
    }
  }

  func hide() {
    timeout?.invalidate()
    panel.hide()
  }
}
