import FlyingFox
import XCTest
import os

@MainActor
struct LaunchAppHandler: HTTPHandler {
    
    private let logger = Logger(
        subsystem: Bundle.main.bundleIdentifier!,
        category: String(describing: Self.self)
    )
 
    func handleRequest(_ request: FlyingFox.HTTPRequest) async throws -> HTTPResponse {
        guard let requestBody = try? await JSONDecoder().decode(LaunchAppRequest.self, from: request.bodyData) else {
            return AppError(type: .precondition, message: "incorrect request body provided").httpResponse
        }
        
        NSLog("[Start] Launching app with bundle ID: \(requestBody.bundleId)")
        XCUIApplication(bundleIdentifier: requestBody.bundleId).activate()
        NSLog("[Done] Launching app with bundle ID: \(requestBody.bundleId)")

        
        return HTTPResponse(statusCode: .ok)
    }

}

// POST /openURL {"url": "https://…" | "app-scheme://…"}
// Opens a web URL or deep link the way the system would (Safari, or the app
// that claims the scheme / universal link). Kept in this file so the Xcode
// project needs no new file reference.
struct OpenURLRequest: Codable {
    let url: String
}

@MainActor
struct OpenURLHandler: HTTPHandler {
    func handleRequest(_ request: FlyingFox.HTTPRequest) async throws -> HTTPResponse {
        guard let body = try? await JSONDecoder().decode(OpenURLRequest.self, from: request.bodyData),
              let url = URL(string: body.url), url.scheme != nil else {
            return AppError(type: .precondition, message: "body must be {\"url\": \"scheme://…\"}").httpResponse
        }
        guard #available(iOS 16.4, *) else {
            return AppError(type: .precondition, message: "openURL needs iOS 16.4 or later").httpResponse
        }
        NSLog("[Start] Opening URL \(url.absoluteString)")
        XCUIDevice.shared.system.open(url)
        NSLog("[Done] Opening URL")
        return HTTPResponse(statusCode: .ok)
    }
}
