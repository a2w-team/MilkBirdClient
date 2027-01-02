import Foundation
import CoreML
private var network: CoreMLSenseVoice?

@_cdecl("load_sv")
public func load_sv(_ path: UnsafePointer<CChar>) -> Int32 {
    do {
        network = try CoreMLSenseVoice(models: URL(fileURLWithPath:String(cString:path)), cpuOnly:true)
        return 0
    } catch {return -1}
}
@_cdecl("sv_decode")
public func sv_decode(_ samples: UnsafePointer<Float>, _ count:Int32, _ target:UnsafeMutablePointer<CChar>, _ limit:Int32) -> Int32 {
    autoreleasepool {
        do {
            let audio=Array(UnsafeBufferPointer(start:samples,count:Int(count)))
            let text=try network!.transcribe(audio,language:.zh).text
            let bytes=text.utf8CString
            guard bytes.count <= limit else { return -2 }
            bytes.withUnsafeBufferPointer{target.update(from:$0.baseAddress!,count:bytes.count)}
            return 0
        } catch { return -1 }
    }
}
