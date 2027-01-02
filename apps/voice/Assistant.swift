import AVFoundation
import AppKit

struct Card: Decodable {
  let id, room, date, time, seats, subject: String
  let count: Int
}

final class Assistant {
  let root = Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent()
  let live = !CommandLine.arguments.contains("--demo") && !CommandLine.arguments.contains("--sandbox")
  let worker = LocalWorker()
  let mic = Microphone()
  private let gate = VoiceGate()
  private lazy var transcript = Transcript()
  private lazy var composer = Composer { [weak self] text in
    self?.submitText(text) ?? false
  }
  private let popup = Popup()
  private lazy var answer = AnswerPanel()
  private var pendingClick: Timer?
  private var review: Review?
  private var ready = false
  private var listening = false
  private var starting = false
  private var finishing = false
  private var playing = false
  private(set) var submitting = false
  private var turn = 0
  private var epoch = 0
  private var clip = 0
  private var accessRequest = 0
  private var timeout: Timer?
  private var partial = false
  private var speaking = false
  private var waiting = false

  func launch() {
    do {
      try worker.launch(root: root, live: live) { [weak self] in self?.receive($0) }
    } catch { bubble("启动失败，请重新构建。") }
  }

  private func bubble(_ value: String, success: Bool = false) {
    answer.hide()
    let extended = value.count > 20 || value.contains("\n")
    (extended ? "" : value).withCString { milkbird_show($0, listening, success) }
    if extended { answer.show(value) }
  }

  private func clearCard() {
    popup.dismiss()
    review = nil
  }

  private func present(_ card: Card) {
    if let review {
      if review.card.id != card.id { review.card = card }
      review.error = nil
      review.updating = false
      return
    }
    if composer.isVisible && !composer.hasDraft { composer.hide() }
    let state = Review(card)
    review = state
    popup.show(BookingCard(a: self, review: state), title: "预约确认", focus: !composer.isVisible) {
      [weak self] in
      self?.send("取消", action: "cancel")
    }
  }

  private func interrupt() {
    guard !submitting, review == nil else { return }
    turn += 1
    waiting = false
    popup.dismiss()
    worker.send(["type": "interrupt", "turn": turn])
    bubble("")
  }

  func suspend() {
    disconnect()
    interrupt()
  }

  func escape() {
    cancelPendingClick()
    if composer.isVisible {
      composer.hide()
      return
    }
    if let review, review.editing {
      review.editing = false
      return
    }
    if review != nil {
      send("取消", action: "cancel")
      return
    }
    if playing || starting { disconnect() }
    if submitting { return }
    interrupt()
    if listening { resetDecoder() }
    bubble("已暂停，可以继续或改口。")
  }

  func cancelPendingClick() {
    pendingClick?.invalidate()
    pendingClick = nil
  }

  func petClick() {
    // Stop immediately. Only opening the mic needs to wait for a possible double click.
    if listening || starting || playing {
      call()
      return
    }
    pendingClick = Timer.scheduledTimer(
      withTimeInterval: NSEvent.doubleClickInterval, repeats: false
    ) { [weak self] _ in self?.call() }
  }

  func typeInstead() {
    guard !submitting else { return }
    if listening || starting || playing { call() }
    transcript.hide()
    composer.show()
  }

  private func submitText(_ input: String) -> Bool {
    let value = input.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !value.isEmpty, !submitting else { return false }
    guard ready, !finishing else {
      bubble("稍等一下，再按回车。")
      return false
    }
    guard value.count <= 180 else {
      bubble("请缩短到180字以内。")
      return false
    }
    guard review?.editing != true else {
      bubble("请先完成标题修改。")
      return false
    }
    send(value, source: .keyboard)
    return true
  }

  enum Source: String { case ui, voice, keyboard }

  func send(_ input: String, source: Source = .ui, action: String = "text") {
    let value = input.trimmingCharacters(in: .whitespacesAndNewlines)
    guard ready, !submitting, !value.isEmpty else { return }
    if source != .voice {
      if playing { disconnect() }
      if listening { resetDecoder() }
    }
    turn += 1
    partial = false
    speaking = false
    if let review {
      if source == .voice && review.editing {
        review.hearing = false
        return
      }
      review.hearing = true
      if source == .ui && action == "cancel" { clearCard() }
    } else {
      popup.dismiss()
      bubble("")
    }
    worker.send([
      "type": action, "turn": turn,
      "source": source.rawValue, "text": String(value.prefix(180)),
    ])
  }

  func confirm(_ id: String) {
    guard !submitting, let review, review.card.id == id, review.canConfirm,
      !partial, !speaking, !playing, !finishing
    else { return }
    disconnect()
    turn += 1
    clearCard()
    submitting = true
    bubble(live ? "正在提交预约…" : "正在模拟提交…")
    worker.send(["type": "confirm", "turn": turn, "id": id])
  }

  func disconnect() {
    cancelPendingClick()
    if composer.isVisible { composer.hide() }
    timeout?.invalidate()
    accessRequest += 1
    epoch += 1
    mic.stop()
    gate.reset()
    transcript.hide()
    listening = false
    starting = false
    finishing = false
    playing = false
    partial = false
    speaking = false
    review?.hearing = false
    worker.send(["type": "stop"])
    bubble("")
  }

  private func refreshTimeout() {
    timeout?.invalidate()
    timeout = Timer.scheduledTimer(withTimeInterval: 45, repeats: false) { [weak self] _ in
      guard let self, self.listening else { return }
      self.disconnect()
      self.bubble("已停止聆听。")
    }
  }

  func call() {
    if finishing { return }
    if listening {
      // Stop capturing now but let the decoder flush audio already in its pipe.
      timeout?.invalidate()
      accessRequest += 1
      mic.stop()
      gate.reset()
      listening = false
      finishing = true
      worker.send(["type": "finish", "epoch": epoch])
      bubble("已停止聆听。")
      return
    }
    if playing || starting {
      let demo = playing
      disconnect()
      if demo { interrupt() }
      bubble("已停止聆听。")
      return
    }
    guard !submitting else { return }
    guard ready else {
      bubble("还在准备，稍后再点我。")
      return
    }
    accessRequest += 1
    let request = accessRequest
    if composer.isVisible { composer.hide() }
    starting = true
    transcript.begin("正在开麦…")
    AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
      DispatchQueue.main.async {
        guard let self, request == self.accessRequest else { return }
        self.starting = false
        if granted {
          self.startMicrophone(request)
        } else {
          self.transcript.hide()
          self.bubble("请允许麦克风，或双击打字。")
        }
      }
    }
  }

  private func startMicrophone(_ request: Int) {
    // Capture immediately. The worker reads these frames after loading the decoder.
    resetDecoder()
    do {
      var received = false
      try mic.start { [weak self] data, rate in
        DispatchQueue.main.async {
          guard let self, self.listening, self.accessRequest == request else { return }
          received = true
          self.frame(data, rate)
        }
      }
      listening = true
      refreshTimeout()
      transcript.begin()
      bubble("我在听，再点我就结束。")
      DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
        guard let self, self.listening, self.accessRequest == request, !received else { return }
        self.disconnect()
        self.bubble("麦克风没有输入，请检查设备。")
      }
    } catch {
      disconnect()
      bubble("麦克风不可用，双击可打字。")
    }
  }

  private func resetDecoder() {
    gate.reset()
    epoch += 1
    partial = false
    speaking = false
    if listening { transcript.begin() }
    worker.send(["type": "start", "epoch": epoch])
  }

  func demo() {
    guard !live else {
      bubble("实约模式不运行示例。")
      return
    }
    guard !submitting, ready else { return }
    guard review == nil else {
      bubble("请先在弹窗里选择。")
      return
    }
    if playing {
      escape()
      return
    }
    disconnect()
    turn += 1
    worker.send(["type": "reset", "turn": turn])
    turn += 1
    clearCard()
    clip = 0
    playing = true
    transcript.begin("加载示例…")
    bubble("正在加载示例语音…")
    resetDecoder()
  }

  private func frame(_ data: Data, _ rate: Int) {
    let level = gate.feed(data, rate: rate, recognizing: speaking) { packet, rate in
      worker.send([
        "type": "audio", "pcm": packet.base64EncodedString(), "rate": rate, "epoch": epoch,
      ])
    }
    transcript.level(level)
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
      bubble("找不到示例音频。")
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
      self.bubble("没听清，请重新试试。")
    }
  }

  private func receive(_ msg: [String: Any]) {
    if let t = msg["turn"] as? Int, t != turn { return }
    if let e = msg["epoch"] as? Int, e != epoch { return }
    let value = msg["text"] as? String ?? ""
    switch msg["type"] as? String {
    case "ready":
      ready = true
      if !live && CommandLine.arguments.contains("--demo") {
        demo()
      } else if live && msg["signed_in"] as? Bool != true {
        bubble("校园未登录，重启奶鸟可重新登录。")
      } else {
        bubble(live ? "校园实约 · 单击说话，双击打字" : "模拟房源 · 单击说话，双击打字")
      }
    case "exit", "error":
      waiting = false
      disconnect()
      if value.isEmpty { clearCard() }
      bubble(submitting ? "结果未知，请先检查预约。" : (value.isEmpty ? "服务已断开，请重启。" : value))
      submitting = false
      if value.isEmpty { ready = false }
    case "listening":
      if playing {
        playClip()
      }
    case "finished":
      finishing = false
      transcript.end()
    case "onset":
      guard listening || playing || finishing else { return }
      if !composer.isVisible { transcript.update("正在识别…") }
      speaking = true
      review?.hearing = true
      if listening && !partial { interrupt() }
    case "unrecognized":
      partial = false
      speaking = false
      review?.hearing = playing
      if !composer.isVisible { transcript.update("没听清，请再说一次", final: true) }
      if listening && review == nil {
        worker.send(["type": "unrecognized", "turn": turn])
      }
    case "partial", "final":
      guard listening || playing || finishing else { return }
      if listening { refreshTimeout() }
      if msg["type"] as? String == "partial" {
        if !speaking || (playing && !partial) { interrupt() }
        speaking = true
        review?.hearing = true
        partial = true
        if !composer.isVisible { transcript.update(value) }

      } else {
        if !composer.isVisible { transcript.update(value, final: true) }
        if playing { epoch += 1 }
        send(value, source: .voice)
      }
    case "busy":
      waiting = false
      if let review { review.updating = true } else { bubble(value.isEmpty ? "我查一下空房…" : value) }
    case "thinking":
      review?.updating = true
      let stamp = turn
      waiting = true
      DispatchQueue.main.asyncAfter(deadline: .now() + 0.45) { [weak self] in
        if let self, self.waiting, self.turn == stamp { self.bubble("我想想…") }
      }
    case "reply":
      if playing && msg["failed"] as? Bool == true { disconnect() }
      waiting = false
      submitting = false
      if let json = msg["card"] as? [String: Any],
        let data = try? JSONSerialization.data(withJSONObject: json),
        let preview = try? JSONDecoder().decode(Card.self, from: data)
      {
        present(preview)
      } else if msg["cancelled"] as? Bool == true {
        clearCard()
      } else if msg["invalid"] as? Bool == true {
        review?.updating = false
        review?.error = value
      }
      review?.hearing = speaking || (playing && clip < 3)
      if msg["keep"] as? Bool != true {
        bubble(value, success: msg["success"] as? Bool == true)
      }
      if playing {
        clip += 1
        if clip >= 4 {
          playing = false
          transcript.end()
          worker.send(["type": "stop"])
        } else {
          let stamp = epoch
          DispatchQueue.main.asyncAfter(deadline: .now() + (clip == 3 ? 0.6 : 2.0)) { [weak self] in
            if let self, self.playing, stamp == self.epoch { self.resetDecoder() }
          }
        }
      }
    default: break
    }
  }
}
