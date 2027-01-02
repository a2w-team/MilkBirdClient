import AppKit
import Network
import WebKit

// An ephemeral web view for the school's own login and second factor.
// The password stays inside WebKit. Only the one-time OAuth response is returned.
@main
@MainActor
class CampusSSO: NSObject, WKNavigationDelegate, NSWindowDelegate {
  let window = NSWindow(
    contentRect: NSRect(x: 0, y: 0, width: 890, height: 690),
    styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
  let start: URL
  let state: String
  init(_ start: URL, _ state: String) {
    self.start = start
    self.state = state
  }
  static func main() {
    guard ProcessInfo.processInfo.environment["MILKBIRD_LOGIN_PIPE"] == "1",
      isatty(STDOUT_FILENO) == 0,
      let raw = readLine(), let start = URL(string: raw),
      start.scheme == "https", start.host == "sso.hkust-gz.edu.cn",
      let state = readLine(), !state.isEmpty
    else { exit(1) }
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let session = CampusSSO(start, state)
    session.show()
    withExtendedLifetime(session) { app.run() }
  }
  func show() {
    let config = WKWebViewConfiguration()
    config.websiteDataStore = .nonPersistent()
    if #available(macOS 14.0, *),
      let system = CFNetworkCopySystemProxySettings()?.takeRetainedValue() as? [String: Any],
      system["HTTPSEnable"] as? Int == 1,
      let host = system["HTTPSProxy"] as? String, let port = system["HTTPSPort"] as? UInt16,
      let endpointPort = NWEndpoint.Port(rawValue: port)
    {
      var proxy = ProxyConfiguration(
        httpCONNECTProxy: .hostPort(host: NWEndpoint.Host(host), port: endpointPort))
      proxy.excludedDomains = [
        "hkust-gz.edu.cn", "sso.hkust-gz.edu.cn", "2fa.hkust-gz.edu.cn", "booking.hkust-gz.edu.cn",
      ]
      config.websiteDataStore.proxyConfigurations = [proxy]
    }
    let web = WKWebView(frame: window.contentView!.bounds, configuration: config)
    web.navigationDelegate = self
    window.contentView = web
    window.delegate = self
    window.center()
    window.title = "奶鸟 · 学校统一身份认证 · sso.hkust-gz.edu.cn"
    web.load(URLRequest(url: start, timeoutInterval: 25))
  }
  func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
    window.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps: true)
  }
  func windowWillClose(_ notification: Notification) { exit(1) }
  func webView(
    _ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
    withError error: Error
  ) {
    if (error as NSError).code != NSURLErrorCancelled {
      exit(2)
    }
  }
  func webView(
    _ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
    decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
  ) {
    guard let url = action.request.url, let host = url.host, url.scheme == "https",
      host.hasSuffix(".hkust-gz.edu.cn"), url.port == nil || url.port == 443
    else {
      decisionHandler(.cancel)
      return
    }
    if action.targetFrame?.isMainFrame == true {
      window.title = "奶鸟 · 学校统一身份认证 · " + host
      if host == "booking.hkust-gz.edu.cn", url.path == "/login" {
        decisionHandler(.cancel)
        let query = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
        guard query.first(where: { $0.name == "state" })?.value == state,
          let code = query.first(where: { $0.name == "code" })?.value, !code.isEmpty
        else { exit(3) }
        FileHandle.standardOutput.write(Data(code.utf8))
        exit(0)
      }
    }
    decisionHandler(.allow)
  }
}
