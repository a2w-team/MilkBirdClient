import AppKit

final class Composer: NSObject, NSTextFieldDelegate {
  private let panel = PetPanel(interactive: true)
  private let field = NSTextField(string: "")
  private let submit: (String) -> Bool
  private let send = NSButton()
  var isVisible: Bool { panel.isVisible }
  private var text: String { field.currentEditor()?.string ?? field.stringValue }
  var hasDraft: Bool { !text.isEmpty }

  init(submit: @escaping (String) -> Bool) {
    self.submit = submit
    super.init()
    panel.appearance = NSAppearance(named: .darkAqua)
    panel.title = "打字给奶鸟"
    field.isBordered = false
    field.drawsBackground = false
    field.focusRingType = .none
    field.font = .systemFont(ofSize: 14)
    field.textColor = .white
    field.placeholderAttributedString = NSAttributedString(
      string: "打字给奶鸟…", attributes: [.foregroundColor: NSColor(white: 0.76, alpha: 1)])
    field.setAccessibilityLabel("打字给奶鸟")
    field.usesSingleLineMode = true
    field.cell?.isScrollable = true
    field.cell?.sendsActionOnEndEditing = false
    field.delegate = self
    field.frame = NSRect(x: 14, y: 11, width: 205, height: 20)
    panel.contentView?.addSubview(field)

    let close = NSButton()
    configure(close, symbol: "xmark", help: "收起 (Esc)", x: 222, action: #selector(hide))
    close.contentTintColor = .lightGray
    configure(send, symbol: "arrow.up", help: "发送 (回车)", x: 251, action: #selector(sendText))
    send.wantsLayer = true
    send.layer?.backgroundColor = PetPanel.mint.cgColor
    send.layer?.cornerRadius = 14
    send.contentTintColor = .black
    updateButton()
  }

  private func configure(
    _ button: NSButton, symbol: String, help: String, x: CGFloat, action: Selector
  ) {
    button.frame = NSRect(x: x, y: 7, width: 28, height: 28)
    button.title = ""
    button.image = NSImage(systemSymbolName: symbol, accessibilityDescription: help)
    button.imagePosition = .imageOnly
    button.isBordered = false
    button.toolTip = help
    button.target = self
    button.action = action
    panel.contentView?.addSubview(button)
  }

  func show() {
    panel.show(width: 286, height: 42)
    NSApp.activate(ignoringOtherApps: true)
    panel.makeKeyAndOrderFront(nil)
    if field.currentEditor() == nil { panel.makeFirstResponder(field) }
  }

  @objc func hide() {
    panel.hide()
    field.stringValue = ""
    updateButton()
  }

  private func updateButton() {
    send.isEnabled = !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    send.alphaValue = send.isEnabled ? 1 : 0.5
  }

  func controlTextDidChange(_ notification: Notification) { updateButton() }

  func control(
    _ control: NSControl, textView: NSTextView, doCommandBy commandSelector: Selector
  ) -> Bool {
    guard commandSelector == #selector(NSResponder.insertNewline(_:)), !textView.hasMarkedText()
    else { return false }
    sendText()
    return true
  }

  @objc private func sendText() {
    guard (field.currentEditor() as? NSTextView)?.hasMarkedText() != true, submit(text) else {
      return
    }
    field.stringValue = ""
    updateButton()
    panel.makeFirstResponder(field)
  }
}
