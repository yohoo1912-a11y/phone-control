import FlyingFox
import Foundation

enum Route: String, CaseIterable {
    case runningApp
    case swipe
    case swipeV2
    case inputText
    case touch
    case screenshot
    case isScreenStatic
    case pressKey
    case pressButton
    case eraseText
    case deviceInfo
    case setOrientation
    case setPermissions
    case viewHierarchy
    case status
    case keyboard
    case launchApp
    case terminateApp
    case drag
    case hostInfo
    case openURL

    func toHTTPRoute() -> HTTPRoute {
        return HTTPRoute(rawValue)
    }
}

/// Refuses any request whose X-Runner-Token header doesn't match the token.
struct TokenGuard: HTTPHandler {
    let inner: HTTPHandler
    let token: String

    func handleRequest(_ request: HTTPRequest) async throws -> HTTPResponse {
        let given = request.headers[HTTPHeader("X-Runner-Token")] ?? ""
        guard !token.isEmpty, constantTimeEqual(given, token) else {
            return HTTPResponse(statusCode: .unauthorized)
        }
        return try await inner.handleRequest(request)
    }

    private func constantTimeEqual(_ a: String, _ b: String) -> Bool {
        let x = Array(a.utf8), y = Array(b.utf8)
        guard x.count == y.count else { return false }
        var diff: UInt8 = 0
        for i in 0..<x.count { diff |= x[i] ^ y[i] }
        return diff == 0
    }
}

struct XCTestHTTPServer {
    func start() async throws {
        let port = ProcessInfo.processInfo.environment["PORT"]?.toUInt16()
        let actualPort = port ?? 22087
        NSLog("[XCTestHTTPServer] PORT env var: %@", ProcessInfo.processInfo.environment["PORT"] ?? "nil")
        NSLog("[XCTestHTTPServer] Using port: %d", actualPort)
        // Dual-stack: the host reaches the runner over the Apple device tunnel, which is IPv6-only.
        let server = HTTPServer(port: actualPort, timeout: 100)
        // The port is open on every interface (Wi-Fi included), so every request
        // must carry the token the host put in the launch environment. No token
        // in the environment means no access at all, never open access.
        let token = ProcessInfo.processInfo.environment["RUNNER_TOKEN"] ?? ""
        NSLog("[XCTestHTTPServer] token required: %@", token.isEmpty ? "yes (none set: all requests refused)" : "yes")

        for route in Route.allCases {
            let handler = await RouteHandlerFactory.createRouteHandler(route: route)
            await server.appendRoute(route.toHTTPRoute(), to: TokenGuard(inner: handler, token: token))
        }
        
        try await server.run()
    }
}
