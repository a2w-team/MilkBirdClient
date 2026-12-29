import Foundation

/// Replays synthetic tap buffers without opening an input device.
@main
struct VoiceGateTests {
  static func main() {
    let gate = VoiceGate()
    var packets: [Data] = []
    func feed(_ level: Float, active: Bool = false, rate: Int = 48000) {
      let bytes = [Float](repeating: level, count: rate / 50).withUnsafeBytes { Data($0) }
      gate.feed(bytes, rate: rate, recognizing: active) { packet, inputRate in
        precondition(inputRate == rate)
        packets.append(packet)
      }
    }
    for _ in 0..<500 { feed(0) }
    precondition(packets.isEmpty)

    // Retain the weak leading consonant and forward the vowel on the very first tap.
    feed(0.00005)
    feed(0.002)
    precondition(packets.count == 1)
    let lead = packets[0].withUnsafeBytes { Array($0.bindMemory(to: Float.self)) }
    precondition(lead.count == 17 * 960 && lead[15 * 960] == 0.00005 && lead.last == 0.002)

    for _ in 0..<75 { feed(0, active: true) }
    precondition(packets.count == 76, "the ASR owns the end of an active utterance")
    for _ in 0..<100 { feed(0) }
    precondition(packets.count == 76)

    gate.reset()
    packets.removeAll()
    for _ in 0..<500 { feed(0.001) }
    precondition(packets.count < 80, "steady background should settle")
    let count = packets.count
    feed(0.002)
    precondition(packets.count == count + 1)

    gate.reset()
    feed(0.1, rate: 16000)
    precondition(packets.last?.count == 320 * MemoryLayout<Float>.size)
    gate.reset()
    for _ in 0..<50 { feed(0.00005) }
    feed(0.01, rate: 16000)
    precondition(packets.last?.count == 320 * MemoryLayout<Float>.size)
    print("Voice gate checks passed")
  }
}
