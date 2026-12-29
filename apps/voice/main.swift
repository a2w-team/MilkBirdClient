import AppKit
import SwiftUI

let berry = Color(red: 0.81, green: 0.16, blue: 0.20)
let ink = Color(red: 0.22, green: 0.145, blue: 0.15)
let muted = Color(red: 0.46, green: 0.39, blue: 0.38)
let cream = Color(red: 1, green: 0.977, blue: 0.954)
let line = Color(red: 0.92, green: 0.88, blue: 0.85)
let mint = Color(red: 0.04, green: 0.44, blue: 0.34)
let width: CGFloat = 372
let baseHeight: CGFloat = 231
let extraHeight: CGFloat = 217

struct Bird: View {
  let pose: String
  static let frames = Dictionary(
    uniqueKeysWithValues: ["idle", "talk", "listen", "happy"].map { name in
      (
        name,
        (0..<24).compactMap {
          NSImage(
            contentsOf: Bundle.main.resourceURL!.appendingPathComponent("frames/\(name)-\($0).png"))
        }
      )
    })
  var body: some View {
    TimelineView(.periodic(from: .now, by: pose == "idle" ? 0.25 : 1.0 / 12)) { t in
      if let frames = Self.frames[pose], !frames.isEmpty {
        Image(nsImage: frames[Int(t.date.timeIntervalSince1970 * 12) % frames.count])
          .resizable().scaledToFit().frame(width: 102, height: 102)
      }
    }.frame(width: 81, height: 75).offset(y: -6)
  }
}

struct Icon: View {
  let name: String
  let hint: String
  let action: () -> Void
  @State private var hover = false
  var body: some View {
    Button(action: action) {
      Image(systemName: name).font(.system(size: 13, weight: .semibold))
        .frame(width: 26, height: 26).background(hover ? line : Color.clear, in: Circle())
        .contentShape(Rectangle())
    }.buttonStyle(.plain).help(hint).accessibilityLabel(hint).onHover { hover = $0 }
  }
}

struct Pill: ButtonStyle {
  var primary = false
  func makeBody(configuration: Configuration) -> some View {
    configuration.label.font(.system(size: 13, weight: .semibold))
      .foregroundStyle(primary ? .white : ink)
      .padding(.horizontal, 13).frame(height: 35)
      .background(primary ? berry : line.opacity(0.6), in: Capsule())
      .opacity(configuration.isPressed ? 0.65 : 1)
  }
}

struct BookingCard: View {
  @ObservedObject var a: Assistant
  let card: Card
  var body: some View {
    VStack(alignment: .leading, spacing: 10) {
      HStack {
        Label("确认会议室", systemImage: "door.left.hand.open")
          .font(.system(size: 13, weight: .semibold)).foregroundStyle(berry)
        Spacer()
        Text(a.live ? "点击后立即提交" : "模拟房源 · 不会实际下单")
          .font(.system(size: 11)).foregroundStyle(muted)
      }
      HStack(alignment: .firstTextBaseline) {
        Text(card.room).font(.system(size: 20, weight: .bold)).minimumScaleFactor(0.7)
        Spacer()
        Text(card.seats).font(.system(size: 12)).foregroundStyle(muted)
      }.lineLimit(1)
      Label(card.date + "   " + card.time, systemImage: "calendar")
        .font(.system(size: 14, weight: .medium)).monospacedDigit()
      Label(card.subject, systemImage: "text.alignleft").font(.system(size: 14))
        .lineLimit(2).help(card.subject)
      Spacer(minLength: 0)
      HStack(spacing: 7) {
        Button("取消") { a.send("取消") }.buttonStyle(Pill())
        if card.count > 1 {
          Button("换一间") { a.send("换一间") }.buttonStyle(Pill())
        }
        Spacer()
        Button(a.live ? "确认预约" : "确认模拟预约") { a.confirm(card.id) }
          .buttonStyle(Pill(primary: true))
          .disabled(a.busy || !a.partial.isEmpty || a.playing || !a.text.isEmpty)
      }
    }.padding(15).frame(width: 340, height: 205)
      .background(.white, in: RoundedRectangle(cornerRadius: 17))
      .overlay(RoundedRectangle(cornerRadius: 17).stroke(line))
  }
}

struct Panel: View {
  @ObservedObject var a: Assistant
  var status: String {
    if a.playing { return "示例语音" }
    if a.starting { return "连接中" }
    if a.listening { return "麦克风已开启" }
    return a.live ? "校园预约" : "演示模式"
  }
  var body: some View {
    VStack(spacing: 0) {
      HStack(spacing: 5) {
        Text("小奶鸟").font(.system(size: 15, weight: .bold))
        Circle().fill(a.listening ? mint : berry).frame(width: 6, height: 6).padding(.leading, 4)
        Text(status).font(.system(size: 11, weight: .medium)).foregroundStyle(
          a.listening ? mint : muted)
        Spacer()
        Icon(
          name: a.audible ? "speaker.wave.2.fill" : "speaker.slash.fill",
          hint: a.audible ? "关闭朗读" : "开启朗读"
        ) {
          a.audible.toggle()
          if !a.audible { a.hush() }
        }
        Icon(name: "stop.fill", hint: "打断（Esc）") { a.escape() }
        Icon(name: "xmark", hint: "退出小奶鸟") { NSApp.terminate(nil) }
      }.frame(height: 28)
      HStack(spacing: 9) {
        Button {
          a.call()
        } label: {
          Bird(
            pose: a.happy
              ? "happy" : a.speaking ? "talk" : a.listening || a.playing ? "listen" : "idle")
        }.buttonStyle(.plain).disabled(!a.ready || a.submitting).help("点击奶鸟开始或结束语音")
        Text(a.bubble)
          .font(.system(size: 16, weight: .semibold))
          .lineLimit(2).lineSpacing(3)
          .fixedSize(horizontal: false, vertical: true)
          .frame(maxWidth: .infinity, alignment: .leading)
          .padding(.horizontal, 13).padding(.vertical, 13)
          .background(.white, in: RoundedRectangle(cornerRadius: 17))
          .background(alignment: .leading) {
            Rectangle().fill(.white).frame(width: 10, height: 10).rotationEffect(.degrees(45))
              .offset(x: -4)
          }
          .shadow(color: ink.opacity(0.06), radius: 5, y: 2)
      }.frame(height: 79)
      if let card = a.card {
        BookingCard(a: a, card: card).frame(height: extraHeight)
      }
      HStack(spacing: 6) {
        if a.denied {
          Button("打开麦克风设置") {
            NSWorkspace.shared.open(
              URL(
                string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"
              )!)
          }.buttonStyle(.plain).foregroundStyle(berry)
        } else {
          Image(systemName: a.partial.isEmpty ? "quote.opening" : "waveform")
          Text(!a.partial.isEmpty ? a.partial : a.last.isEmpty ? "试着说「帮我订个会议室」" : a.last)
            .lineLimit(1).truncationMode(.head)
        }
        Spacer()
        if !a.live && !a.listening && !a.starting && a.card == nil {
          Button {
            a.demo()
          } label: {
            Label(
              a.playing ? "停止示例" : "语音示例",
              systemImage: a.playing ? "stop.circle.fill" : "play.circle.fill")
          }.buttonStyle(.plain).foregroundStyle(berry).disabled(!a.ready || a.submitting)
        }
      }.font(.system(size: 12, weight: .medium)).foregroundStyle(muted).frame(height: 30)
      HStack(spacing: 8) {
        HStack(spacing: 4) {
          TextField("也可以打字…", text: $a.text).textFieldStyle(.plain)
            .onSubmit { a.send(a.text) }.font(.system(size: 14))
          Button {
            a.send(a.text)
          } label: {
            Image(systemName: "arrow.up.circle.fill").font(.system(size: 23))
              .foregroundStyle(a.text.isEmpty ? line : berry)
          }.buttonStyle(.plain).help("发送")
        }.padding(.leading, 13).padding(.trailing, 8).frame(height: 40)
          .background(.white, in: Capsule()).overlay(Capsule().stroke(line))
        Button {
          a.call()
        } label: {
          Label(
            a.listening || a.starting ? "结束" : "通话",
            systemImage: a.listening || a.starting ? "phone.down.fill" : "mic.fill"
          )
          .font(.system(size: 14, weight: .bold)).foregroundStyle(.white)
          .frame(width: 85, height: 40).background(a.listening ? ink : berry, in: Capsule())
        }.buttonStyle(.plain).disabled(a.playing)
      }.disabled(!a.ready || a.submitting)
      HStack {
        Text(a.live ? "学校实约 · 请核对信息" : "本地语音 · 模拟预约")
        Spacer()
        if a.card != nil || !a.last.isEmpty {
          Button("重新开始") { a.send("重新开始") }.buttonStyle(.plain).disabled(a.submitting)
        } else {
          Text("Esc 打断")
        }
      }.font(.system(size: 11)).foregroundStyle(muted).padding(.top, 10)
    }.padding(.horizontal, 16)
      .frame(width: width, height: baseHeight + (a.card == nil ? 0 : extraHeight))
      .foregroundStyle(ink).background(cream, in: RoundedRectangle(cornerRadius: 24))
      .overlay(RoundedRectangle(cornerRadius: 24).strokeBorder(Color.white, lineWidth: 1.5))
      .environment(\.colorScheme, .light)
  }
}

class FloatingPanel: NSPanel {
  override var canBecomeKey: Bool { true }
  override var canBecomeMain: Bool { true }
}

final class App: NSObject, NSApplicationDelegate {
  let assistant = Assistant()
  var panel: NSPanel!
  func applicationDidFinishLaunching(_ note: Notification) {
    let screen = NSScreen.main!.visibleFrame
    let rect = NSRect(
      x: screen.maxX - width - 28, y: screen.minY + 35, width: width, height: baseHeight)
    panel = FloatingPanel(
      contentRect: rect, styleMask: [.borderless], backing: .buffered, defer: false)
    panel.isFloatingPanel = true
    panel.hidesOnDeactivate = false
    panel.level = .floating
    panel.isOpaque = false
    panel.hasShadow = true
    panel.backgroundColor = .clear
    panel.isMovableByWindowBackground = true
    panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
    panel.title = "小奶鸟"
    let host = NSHostingView(rootView: Panel(a: assistant))
    host.sizingOptions = []
    panel.contentView = host
    assistant.resize = { [weak self] expanded in
      guard let win = self?.panel else { return }
      var frame = win.frame
      frame.size.height = baseHeight + (expanded ? extraHeight : 0)
      if let screen = win.screen {
        frame.origin.y = min(frame.minY, screen.visibleFrame.maxY - frame.height)
      }
      win.setFrame(frame, display: true)
      win.invalidateShadow()
    }
    NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
      if event.keyCode == 53 {
        self?.assistant.escape()
        return nil
      }
      if event.modifierFlags.contains(.command) {
        if event.charactersIgnoringModifiers == "q" {
          NSApp.terminate(nil)
          return nil
        }
        let actions = ["a": "selectAll:", "v": "paste:", "x": "cut:", "c": "copy:"]
        if let action = actions[event.charactersIgnoringModifiers ?? ""] {
          NSApp.sendAction(NSSelectorFromString(action), to: nil, from: nil)
          return nil
        }
      }
      return event
    }
    panel.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps: true)
    assistant.launch()
  }
  func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
    assistant.submitting ? .terminateCancel : .terminateNow
  }
  func applicationWillTerminate(_ note: Notification) {
    assistant.disconnect()
    assistant.worker.stop()
  }
}
let application = NSApplication.shared
let delegate = App()
application.delegate = delegate
application.setActivationPolicy(.accessory)
application.run()
