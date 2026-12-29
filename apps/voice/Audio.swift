import AVFoundation
import Foundation

// Audio never leaves the machine. Frames are delivered on a private pipe, in order.
final class LocalWorker {
  private let process = Process()
  private let input = Pipe()
  private let output = Pipe()
  private let writes = DispatchQueue(label: "milkbird.commands")

  func launch(root: URL, live: Bool, receive: @escaping ([String: Any]) -> Void) throws {
    process.currentDirectoryURL = root
    let config = Bundle.main.resourceURL!.appendingPathComponent("booking-path")
    var env = ProcessInfo.processInfo.environment
    env["BOOKING_ROOT"] = try String(contentsOf: config, encoding: .utf8)
    process.environment = env
    process.executableURL = root.appendingPathComponent(".build/env/bin/python")
    process.arguments = ["-u", "worker.py"] + (live ? ["--live"] : [])
    process.standardInput = input
    process.standardOutput = output
    try process.run()
    DispatchQueue.global(qos: .userInitiated).async { [self] in
      var buffer = Data()
      while true {
        let chunk = output.fileHandleForReading.availableData
        if chunk.isEmpty { break }
        buffer.append(chunk)
        while let i = buffer.firstIndex(of: 10) {
          let line = buffer[..<i]
          if let msg = try? JSONSerialization.jsonObject(with: line) as? [String: Any] {
            DispatchQueue.main.async { receive(msg) }
          }
          buffer.removeSubrange(...i)
        }
      }
      DispatchQueue.main.async { receive(["type": "exit"]) }
    }
  }

  func send(_ message: [String: Any]) {
    writes.async { [self] in
      guard process.isRunning, var line = try? JSONSerialization.data(withJSONObject: message)
      else { return }
      line.append(10)
      try? input.fileHandleForWriting.write(contentsOf: line)
    }
  }

  func stop() {
    try? input.fileHandleForWriting.close()
    if process.isRunning { process.terminate() }
  }
}

final class Microphone {
  private var engine: AVAudioEngine?
  func start(_ block: @escaping (Data, Int, Bool) -> Void) throws {
    let audio = AVAudioEngine()
    let input = audio.inputNode
    guard input.inputFormat(forBus: 0).channelCount > 0 else { throw CocoaError(.fileReadUnknown) }
    // Use the system echo canceller when available. Fall back to transcript
    // interruption with headsets/devices without voice processing.
    try? input.setVoiceProcessingEnabled(true)
    let format = input.outputFormat(forBus: 0)
    guard format.channelCount > 0, format.sampleRate > 0 else { throw CocoaError(.fileReadUnknown) }
    let aec = input.isVoiceProcessingEnabled
    var voiced = 0
    input.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
      guard let p = buffer.floatChannelData?[0], buffer.frameLength > 0 else { return }
      let n = Int(buffer.frameLength)
      var energy: Float = 0
      for i in 0..<n { energy += p[i] * p[i] }
      voiced = energy > 0.0006 * Float(n) ? voiced + n : 0
      block(
        Data(bytes: p, count: n * 4), Int(format.sampleRate),
        aec && voiced >= Int(format.sampleRate * 0.08))
    }
    engine = audio
    try audio.start()
  }

  func stop() {
    engine?.inputNode.removeTap(onBus: 0)
    engine?.stop()
    engine = nil
  }
}
