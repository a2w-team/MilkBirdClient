import AVFoundation
import SwiftUI

struct Card: Decodable {
  let id, room, date, time, seats, subject: String
  let count: Int
}

final class Assistant: NSObject, ObservableObject, AVSpeechSynthesizerDelegate, @unchecked Sendable
{
  let root = Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent()
  let live = CommandLine.arguments.contains("--live")
  let worker = LocalWorker()
  let mic = Microphone()
  let voice = AVSpeechSynthesizer()
  @Published var bubble = "奶鸟正在醒来…"
  @Published var last = ""
  @Published var text = ""
  @Published var partial = ""
  @Published var card: Card? { didSet { resize?(card != nil) } }
  @Published var ready = false
  @Published var listening = false
  @Published var starting = false
  @Published var playing = false
  @Published var speaking = false
  @Published var busy = false
  @Published var submitting = false
  @Published var audible = true
  @Published var happy = false
  @Published var denied = false
  var resize: ((Bool) -> Void)?
  private var turn = 0
  private var epoch = 0
  private var clip = 0
  private var utterance: AVSpeechUtterance?
  private var echoUntil = Date.distantPast
  private var spoken = ""
  private var accessRequest = 0

  func launch() {
    voice.delegate = self
    do {
      try worker.launch(root: root, live: live) { [weak self] in self?.receive($0) }
    } catch { bubble = "启动失败，请重新构建。" }
  }

  private func clean(_ s: String) -> String {
    s.filter { $0.isLetter || $0.isNumber }
  }

  func hush() {
    if speaking { echoUntil = Date().addingTimeInterval(1.1) }
    utterance = nil
    voice.stopSpeaking(at: .immediate)
    speaking = false
  }

  func say(_ value: String, quiet: Bool = false) {
    hush()
    bubble = String(value.prefix(20))
    guard audible, !quiet else { return }
    spoken = clean(bubble)
    let u = AVSpeechUtterance(string: bubble)
    u.voice = AVSpeechSynthesisVoice(language: "zh-CN")
    u.rate = 0.51
    utterance = u
    speaking = true
    voice.speak(u)
  }

  func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish u: AVSpeechUtterance) {
    DispatchQueue.main.async { [weak self] in
      guard let self, self.utterance === u else { return }
      self.speaking = false
      self.echoUntil = Date().addingTimeInterval(1.1)
    }
  }

  func interrupt() {
    hush()
    guard !submitting else { return }
    turn += 1
    happy = false
    busy = false
    card = nil
    worker.send(["type": "interrupt", "turn": turn])
    bubble = "我在听。"
  }

  func escape() {
    if !ready { return }
    if playing || starting { disconnect() }
    if submitting {
      hush()
      return
    }
    interrupt()
    partial = ""
    bubble = "已暂停，可以继续或改口。"
    if listening { resetDecoder() }
  }

  func send(_ input: String, fromAudio: Bool = false) {
    let value = input.trimmingCharacters(in: .whitespacesAndNewlines)
    guard ready, !submitting, !value.isEmpty else { return }
    if !fromAudio {
      if playing { disconnect() }
      if listening { resetDecoder() }
    }
    hush()
    turn += 1
    happy = false
    partial = ""
    last = value
    text = ""
    card = nil
    busy = true
    worker.send(["type": "text", "turn": turn, "text": String(value.prefix(150))])
  }

  func confirm(_ id: String) {
    guard !submitting, !busy, card?.id == id, partial.isEmpty else { return }
    disconnect()
    turn += 1
    card = nil
    submitting = true
    bubble = live ? "正在提交预约…" : "正在模拟提交…"
    worker.send(["type": "confirm", "turn": turn, "id": id])
  }

  func disconnect() {
    accessRequest += 1
    epoch += 1
    mic.stop()
    hush()
    listening = false
    starting = false
    playing = false
    partial = ""
    worker.send(["type": "stop"])
  }

  func call() {
    if playing || listening || starting {
      disconnect()
      if card == nil && !busy { bubble = "已结束语音，随时再聊。" }
      return
    }
    guard ready, !submitting else { return }
    hush()
    accessRequest += 1
    let request = accessRequest
    starting = true
    AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
      DispatchQueue.main.async {
        guard let self, request == self.accessRequest else { return }
        self.denied = !granted
        if granted {
          self.bubble = "正在开启本地识别…"
          self.resetDecoder()
        } else {
          self.starting = false
          self.bubble = "请允许麦克风，或打字试试。"
        }
      }
    }
  }

  private func resetDecoder() {
    epoch += 1
    partial = ""
    worker.send(["type": "start", "epoch": epoch])
  }

  func demo() {
    guard !live, !submitting, ready else { return }
    if playing {
      escape()
      return
    }
    disconnect()
    turn += 1
    worker.send(["type": "text", "text": "重来", "turn": turn])
    turn += 1
    card = nil
    last = ""
    happy = false
    clip = 0
    playing = true
    bubble = "正在加载示例语音…"
    resetDecoder()
  }

  private func frame(_ data: Data, _ rate: Int, _ loud: Bool = false) {
    if loud && speaking { hush() }
    worker.send(["type": "audio", "pcm": data.base64EncodedString(), "rate": rate, "epoch": epoch])
  }

  // Feed actual Mandarin speech through exactly the same pipe as microphone frames.
  private func playClip() {
    guard playing else { return }
    let stamp = epoch
    let url = root.appendingPathComponent(".build/samples/\(clip).wav")
    guard let file = try? AVAudioFile(forReading: url),
      let buf = AVAudioPCMBuffer(
        pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length)),
      (try? file.read(into: buf)) != nil, let p = buf.floatChannelData?[0]
    else {
      disconnect()
      bubble = "找不到示例音频。"
      return
    }
    var samples = Data(bytes: p, count: Int(buf.frameLength) * 4)
    samples.append(Data(count: 16000 * 4 * 2))
    let chunks = stride(from: 0, to: samples.count, by: 3200)
    for offset in chunks {
      let bytes = samples.subdata(in: offset..<min(offset + 3200, samples.count))
      DispatchQueue.main.asyncAfter(deadline: .now() + Double(offset) / 90000) { [weak self] in
        guard let self, self.playing, self.epoch == stamp else { return }
        self.frame(bytes, 16000)
      }
    }
    DispatchQueue.main.asyncAfter(deadline: .now() + 10) { [weak self] in
      guard let self, self.playing, self.epoch == stamp else { return }
      self.disconnect()
      self.bubble = "没听清，请重新试试。"
    }
  }

  private func receive(_ msg: [String: Any]) {
    if let t = msg["turn"] as? Int, t != turn { return }
    if let e = msg["epoch"] as? Int, e != epoch { return }
    let value = msg["text"] as? String ?? ""
    switch msg["type"] as? String {
    case "ready":
      ready = true
      bubble = "我在！要帮你订会议室吗？"
      if !live && CommandLine.arguments.contains("--demo") { demo() }
    case "exit", "error":
      disconnect()
      busy = false
      bubble = submitting ? "结果未知，请先检查预约。" : (value.isEmpty ? "服务已断开，请重启。" : value)
      submitting = false
      if value.isEmpty { ready = false; card = nil }
    case "listening":
      if playing {
        playClip()
        return
      }
      if listening { return }
      starting = false
      do {
        let request = accessRequest
        try mic.start { [weak self] data, rate, loud in
          DispatchQueue.main.async {
            guard let self, self.listening, self.accessRequest == request else { return }
            self.frame(data, rate, loud)
          }
        }
        listening = true
        bubble = card == nil ? "我在听，随时可以打断我。" : "可以改口，也可以点确认。"
      } catch {
        disconnect()
        bubble = "麦克风不可用，试试打字。"
      }
    case "partial", "final":
      guard listening || playing else { return }
      let heard = clean(value)
      if !playing && partial.isEmpty && !spoken.isEmpty && (speaking || Date() < echoUntil)
        && spoken.contains(heard)
      {
        return
      }
      if msg["type"] as? String == "partial" {
        if partial.isEmpty { interrupt() }
        partial = value
      } else {
        if playing { epoch += 1 }
        send(value, fromAudio: true)
      }
    case "busy":
      busy = true
      bubble = "我查一下空房…"
    case "reply":
      busy = false
      submitting = false
      happy = msg["success"] as? Bool == true
      if let json = msg["card"] as? [String: Any],
        let data = try? JSONSerialization.data(withJSONObject: json)
      {
        card = try? JSONDecoder().decode(Card.self, from: data)
      }
      say(value, quiet: msg["quiet"] as? Bool == true)
      if playing {
        clip += 1
        if clip >= 4 {
          playing = false
          worker.send(["type": "stop"])
        } else {
          let stamp = epoch
          DispatchQueue.main.asyncAfter(deadline: .now() + (clip == 3 ? 0.45 : 2.2)) {
            [weak self] in
            if let self, self.playing, stamp == self.epoch { self.resetDecoder() }
          }
        }
      }
    default: break
    }
  }
}
