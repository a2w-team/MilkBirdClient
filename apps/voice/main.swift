import AppKit
import SwiftUI

// The Rust pet owns the application event loop. No persistent Swift window.
let assistant = Assistant()

final class App: NSObject, NSApplicationDelegate {
  func applicationDidFinishLaunching(_ note: Notification) {
    assistant.launch()
    NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
      if event.modifierFlags.contains(.command),
        let selector = ["v": "paste:", "c": "copy:", "a": "selectAll:", "x": "cut:"][
          event.charactersIgnoringModifiers ?? ""],
        NSApp.sendAction(NSSelectorFromString(selector), to: nil, from: nil)
      {
        return nil
      }
      guard event.keyCode == 53 else { return event }
      if event.isARepeat { return nil }
      if let editor = NSApp.keyWindow?.firstResponder as? NSTextView, editor.hasMarkedText() {
        return event
      }
      assistant.escape()
      return nil
    }
  }

  func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
    assistant.submitting ? .terminateCancel : .terminateNow
  }

  func applicationWillTerminate(_ note: Notification) {
    assistant.disconnect()
    assistant.worker.stop()
  }
}

private func receivePetEvent(_ code: Int32) {
  // Never reenter the Rust runtime during a menu or mouse callback.
  DispatchQueue.main.async {
    assistant.cancelPendingClick()
    switch code {
    case 301: assistant.call()
    case 302: assistant.typeInstead()
    case 303: assistant.demo()
    case 304: assistant.suspend()
    case 305: assistant.send("取消", action: "cancel")
    case 306: assistant.petClick()
    case 307: break  // Mouse down already cancelled the pending single click above.
    default: break
    }
  }
}

let app = App()
NSApplication.shared.delegate = app
exit(milkbird_run(receivePetEvent))
