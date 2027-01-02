import AppKit

/// Both input modes occupy the same space below the pet. Only typing takes focus.
final class PetPanel: NSPanel {
  static let mint = NSColor(srgbRed: 0.4, green: 0.94, blue: 0.76, alpha: 1)
  override var canBecomeKey: Bool { !ignoresMouseEvents }

  private let above: Bool

  init(interactive: Bool, above: Bool = false) {
    self.above = above
    super.init(
      contentRect: .zero,
      styleMask: interactive ? [.borderless] : [.borderless, .nonactivatingPanel],
      backing: .buffered,
      defer: false)
    isOpaque = false
    backgroundColor = .clear
    hasShadow = true
    ignoresMouseEvents = !interactive
    hidesOnDeactivate = false
    collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
    level = NSWindow.Level(rawValue: NSWindow.Level.floating.rawValue + 1)
    let body = NSView(frame: .zero)
    body.wantsLayer = true
    body.layer?.backgroundColor =
      NSColor(
        srgbRed: 0.10, green: 0.11, blue: 0.15, alpha: interactive ? 0.96 : 0.91
      ).cgColor
    contentView = body
  }

  func show(width: CGFloat, height: CGFloat) {
    if parent == nil {
      guard let pet = NSApp.window(withWindowNumber: milkbird_pet_window_number()) else { return }
      pet.addChildWindow(self, ordered: .above)
      NotificationCenter.default.addObserver(
        self, selector: #selector(position), name: NSWindow.didMoveNotification, object: pet)
    }
    contentView?.layer?.cornerRadius = min(height / 2, 16)
    setContentSize(NSSize(width: width, height: height))
    position()
    if !isVisible { orderFrontRegardless() }
  }

  @objc private func position() {
    guard let pet = parent, let screen = pet.screen?.visibleFrame else { return }
    let petFrame = pet.frame
    let x = min(
      max(petFrame.midX - frame.width / 2, screen.minX + 6), screen.maxX - frame.width - 6)
    // Near the menu bar the reply flips below the pet. Reserve room for it.
    let offset: CGFloat = petFrame.maxY + 44 > screen.maxY ? 55 : 0
    let y: CGFloat
    if above {
      let top = petFrame.maxY + 5
      y = top + frame.height < screen.maxY ? top : max(screen.minY + 3, petFrame.minY - frame.height - 86)
    } else {
      y = max(screen.minY + 3, petFrame.minY - frame.height - offset)
    }
    setFrameOrigin(NSPoint(x: x.rounded(), y: y.rounded()))
  }

  func hide() {
    if let pet = parent {
      NotificationCenter.default.removeObserver(
        self, name: NSWindow.didMoveNotification, object: pet)
      pet.removeChildWindow(self)
    }
    orderOut(nil)
  }
}
