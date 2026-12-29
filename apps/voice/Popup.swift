import AppKit
import SwiftUI

private let berry = Color(red: 0.81, green: 0.16, blue: 0.20)
private let ink = Color(red: 0.22, green: 0.145, blue: 0.15)
private let muted = Color(red: 0.46, green: 0.39, blue: 0.38)

// One review owns one NSPanel. A correction updates its contents, never its
// position, focus, or lifetime. Only the latest validated card can be used.
final class Review: ObservableObject {
  @Published var card: Card
  @Published var hearing = false
  @Published var updating = false
  @Published var editing = false
  @Published var error: String?
  weak var titleField: NSTextField?

  init(_ card: Card) { self.card = card }

  var canConfirm: Bool { !hearing && !updating && !editing && error == nil }
}

private struct TitleField: NSViewRepresentable {
  let review: Review
  let save: () -> Void

  final class Coordinator: NSObject {
    let save: () -> Void
    init(_ save: @escaping () -> Void) { self.save = save }
    @objc func submit() { save() }
  }

  func makeCoordinator() -> Coordinator { Coordinator(save) }
  func makeNSView(context: Context) -> NSTextField {
    let field = NSTextField(string: review.card.subject)
    field.placeholderString = "会议主题"
    field.target = context.coordinator
    field.action = #selector(Coordinator.submit)
    field.cell?.sendsActionOnEndEditing = false
    field.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    review.titleField = field
    DispatchQueue.main.async { [weak field] in
      field?.window?.makeFirstResponder(field)
      field?.selectText(nil)
    }
    return field
  }
  func updateNSView(_ field: NSTextField, context: Context) {}
}

struct BookingCard: View {
  let a: Assistant
  @ObservedObject var review: Review
  private var card: Card { review.card }
  private func saveTitle() {
    guard review.editing, let field = review.titleField else { return }
    let value = (field.currentEditor()?.string ?? field.stringValue)
      .trimmingCharacters(in: .whitespacesAndNewlines)
    guard !value.isEmpty, value.count <= 40 else {
      field.selectText(nil)
      return
    }
    review.editing = false
    if value != card.subject { a.send(value, action: "title") }
  }

  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      HStack {
        Label("确认会议室预约", systemImage: "calendar.badge.clock")
          .font(.system(size: 15, weight: .semibold))
          .foregroundStyle(berry)
        Spacer()
        Text(a.live ? "校园实约" : "模拟预约")
          .font(.system(size: 12, weight: .medium)).foregroundStyle(berry)
          .padding(.horizontal, 10).padding(.vertical, 5)
          .background(berry.opacity(0.08), in: Capsule())
      }
      VStack(alignment: .leading, spacing: 7) {
        Text(card.room).font(.system(size: 23, weight: .bold))
        Text(card.seats).foregroundStyle(muted)
      }
      Divider()
      Grid(alignment: .leading, horizontalSpacing: 20, verticalSpacing: 10) {
        GridRow {
          Text("日期").foregroundStyle(muted)
          Text(card.date)
        }
        GridRow {
          Text("时间").foregroundStyle(muted)
          Text(card.time).monospacedDigit().fontWeight(.semibold)
        }
        GridRow {
          Text("主题").foregroundStyle(muted)
          HStack(spacing: 8) {
            if review.editing {
              TitleField(review: review, save: saveTitle).frame(height: 22)
              Button("保存", action: saveTitle)
            } else {
              Text(card.subject).lineLimit(2)
              Button("修改") { review.editing = true }.disabled(!review.canConfirm)
            }
          }.buttonStyle(.link).tint(berry).foregroundStyle(berry)
        }
      }.font(.system(size: 14))
      VStack(alignment: .leading, spacing: 5) {
        if review.editing {
          Text("标题最多 40 个字，按回车保存，Esc 放弃修改。")
        } else if review.updating {
          Label("正在核对新的时段和房间…", systemImage: "arrow.triangle.2.circlepath")
        } else if let error = review.error {
          Label(error, systemImage: "exclamationmark.circle")
        } else {
          Label("等你点击选择，也可以说「改成四点」", systemImage: "hand.tap")
        }
        Text(a.live ? "点击确认后提交至学校预约系统。" : "演示房源，确认后不会实际下单。")
          .foregroundStyle(muted)
      }.foregroundStyle(berry).font(.system(size: 12))
      HStack(spacing: 10) {
        Button("取消") { a.send("取消") }
        if card.count > 1 && review.error == nil {
          Button("换一间") { a.send("换一间") }.disabled(!review.canConfirm)
        }
        Spacer()
        if review.error != nil {
          Button("重新查询") { a.send("重新查询", action: "refresh") }
            .disabled(review.updating || review.hearing)
        } else {
          Button(a.live ? "确认预约" : "确认模拟预约") { a.confirm(card.id) }
            .buttonStyle(.borderedProminent).tint(berry)
            .disabled(!review.canConfirm)
        }
      }.controlSize(.large)
    }.padding(24).frame(width: 380, alignment: .leading)
      .foregroundStyle(ink).background(Color.white)
      .environment(\.colorScheme, .light)
  }
}

final class Popup: NSObject, NSWindowDelegate {
  private var window: NSPanel?
  var onClose: (() -> Void)?
  func dismiss() {
    window?.orderOut(nil)
    window = nil
    onClose = nil
  }
  func windowShouldClose(_ sender: NSWindow) -> Bool {
    let callback = onClose
    dismiss()
    callback?()
    return false
  }

  func show<Content: View>(_ content: Content, title: String, close: @escaping () -> Void) {
    dismiss()
    let panel = NSPanel(
      contentRect: .zero, styleMask: [.titled, .closable, .fullSizeContentView], backing: .buffered,
      defer: false)
    panel.title = title
    panel.titleVisibility = .hidden
    panel.titlebarAppearsTransparent = true
    panel.isMovableByWindowBackground = true
    panel.standardWindowButton(.zoomButton)?.isHidden = true
    panel.standardWindowButton(.miniaturizeButton)?.isHidden = true
    panel.standardWindowButton(.closeButton)?.isHidden = true
    panel.level = .floating
    panel.hidesOnDeactivate = false
    panel.isReleasedWhenClosed = false
    let host = NSHostingView(rootView: content)
    host.safeAreaRegions = []
    panel.contentView = host
    panel.setContentSize(host.fittingSize)
    panel.center()
    self.window = panel
    self.onClose = close
    panel.delegate = self
    NSApp.activate(ignoringOtherApps: true)
    panel.makeKeyAndOrderFront(nil)
  }
}

struct TypePrompt: View {
  let a: Assistant
  @State private var text = ""
  @FocusState private var focused: Bool
  var body: some View {
    HStack {
      TextField("想问奶鸟什么？", text: $text).textFieldStyle(.plain)
        .focused($focused).onSubmit { if !text.isEmpty { a.send(text) } }
      Button("取消") { a.popup.dismiss() }
      Button("发送") { a.send(text) }.disabled(
        text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
    }.padding(18).frame(width: 380).onAppear { focused = true }
  }
}
