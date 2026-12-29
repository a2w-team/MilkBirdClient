import AppKit
import SwiftUI

private let berry = Color(red: 0.81, green: 0.16, blue: 0.20)
private let ink = Color(red: 0.22, green: 0.145, blue: 0.15)
private let muted = Color(red: 0.46, green: 0.39, blue: 0.38)

struct BookingCard: View {
  let a: Assistant
  let card: Card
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
          Text(card.subject).fixedSize(horizontal: false, vertical: true)
        }
      }.font(.system(size: 14))
      Text(a.live ? "确认后将提交至学校预约系统。" : "演示房源，确认后不会实际下单。")
        .foregroundStyle(muted).font(.system(size: 12))
      HStack(spacing: 10) {
        Button("取消") { a.send("取消") }
        if card.count > 1 { Button("换一间") { a.send("换一间") } }
        Spacer()
        Button(a.live ? "确认预约" : "确认模拟预约") { a.confirm(card.id) }
          .buttonStyle(.borderedProminent).tint(berry)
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
