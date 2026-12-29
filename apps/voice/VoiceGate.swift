import Accelerate
import Foundation

/// Keep silence and steady background sound off the worker pipe. This is only
/// a cheap prefilter. Silero still decides when to interrupt and run the ASR.
final class VoiceGate {
  private var rate = 0
  private var floor: Float = 0
  private var rising = false
  private var tail = 0
  private var recent: [Data] = []
  private var bytes = 0

  func reset() {
    rate = 0
    floor = 0
    rising = false
    tail = 0
    recent.removeAll(keepingCapacity: true)
    bytes = 0
  }

  @discardableResult
  func feed(_ data: Data, rate: Int, recognizing: Bool, send: (Data, Int) -> Void) -> Float {
    guard rate > 0, !data.isEmpty else { return 0 }
    if rate != self.rate {
      reset()
      self.rate = rate
    }
    let count = data.count / MemoryLayout<Float>.size
    var peak: Float = 0
    // Check short windows even if AVAudioEngine batches a whole syllable in one tap.
    data.withUnsafeBytes { bytes in
      let x = bytes.bindMemory(to: Float.self)
      guard let start = x.baseAddress else { return }
      let windows = max(1, count * 100 / rate)
      for j in 0..<windows {
        let i = j * count / windows
        let end = (j + 1) * count / windows
        var rms: Float = 0
        vDSP_rmsqv(start + i, 1, &rms, vDSP_Length(end - i))
        peak = max(peak, rms)
        let above = rms > max(0.00012, min(0.004, floor * 1.45))
        if above && rising { tail = rate * 3 / 4 }
        rising = above
        // Rise slowly, recover quickly after a loud sound.
        floor += (rms - floor) * (rms > floor ? 0.04 : 0.35)
      }
    }

    if recognizing || tail > 0 {
      // Never gate an active utterance. The worker owns its endpoint.
      tail = max(0, tail - count)
      if recent.isEmpty {
        send(data, rate)
      } else {
        var packet = Data(capacity: bytes + data.count)
        for chunk in recent { packet.append(chunk) }
        packet.append(data)
        recent.removeAll(keepingCapacity: true)
        bytes = 0
        send(packet, rate)
      }
    } else {
      // Keep at least 320 ms so quiet consonants before a vowel are not lost.
      recent.append(data)
      bytes += data.count
      let limit = rate * 320 / 1000 * MemoryLayout<Float>.size
      while let first = recent.first, bytes - first.count >= limit {
        bytes -= recent.removeFirst().count
      }
    }
    return peak
  }
}
