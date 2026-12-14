import Foundation
import UserNotifications

/// Attaches a photo to pushes that carry an "image_path" (e.g. driveway alerts:
/// "/api/driveway-alerts/12/image.jpg"). The path is fetched from the server
/// URLs saved in the app (shared through the app group): the local URL first,
/// since it's quick when home, then the Tailscale one. If every fetch fails the
/// notification is still delivered, with the reason appended, so a missing
/// photo is never silent.
class NotificationService: UNNotificationServiceExtension {

    private var contentHandler: ((UNNotificationContent) -> Void)?
    private var bestAttempt: UNMutableNotificationContent?
    private let defaults = UserDefaults(suiteName: "group.io.github.priestc.SmartHomeNotify")

    override func didReceive(
        _ request: UNNotificationRequest,
        withContentHandler contentHandler: @escaping (UNNotificationContent) -> Void
    ) {
        self.contentHandler = contentHandler
        let content = (request.content.mutableCopy() as? UNMutableNotificationContent)
            ?? UNMutableNotificationContent()
        bestAttempt = content

        guard let path = request.content.userInfo["image_path"] as? String else {
            contentHandler(content)
            return
        }
        let bases = ["localURL", "tailscaleURL"]
            .compactMap { defaults?.string(forKey: $0) }
            .compactMap(normalizeURL)
        guard !bases.isEmpty else {
            finish(error: "no server URL saved in the app")
            return
        }
        fetch(path: path, bases: bases, index: 0, errors: [])
    }

    override func serviceExtensionTimeWillExpire() {
        finish(error: "timed out downloading it")
    }

    private func fetch(path: String, bases: [String], index: Int, errors: [String]) {
        guard index < bases.count else {
            finish(error: errors.joined(separator: "; "))
            return
        }
        let base = bases[index]
        guard let url = URL(string: base + path) else {
            fetch(path: path, bases: bases, index: index + 1, errors: errors + ["bad URL \(base)"])
            return
        }
        // Short timeout on the first (local) URL so being away from home doesn't
        // burn the extension's ~30s budget before trying Tailscale.
        let timeout: TimeInterval = index == 0 && bases.count > 1 ? 4 : 12
        let req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData,
                             timeoutInterval: timeout)
        URLSession.shared.dataTask(with: req) { [weak self] data, response, error in
            guard let self else { return }
            var problem: String?
            if let error {
                problem = "\(url.host ?? base): \(error.localizedDescription)"
            } else if let http = response as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
                problem = "\(url.host ?? base): HTTP \(http.statusCode)"
            } else if data == nil || data!.isEmpty {
                problem = "\(url.host ?? base): empty response"
            }
            if let problem {
                self.fetch(path: path, bases: bases, index: index + 1, errors: errors + [problem])
                return
            }
            do {
                let file = FileManager.default.temporaryDirectory
                    .appendingPathComponent(UUID().uuidString + ".jpg")
                try data!.write(to: file)
                let attachment = try UNNotificationAttachment(identifier: "photo", url: file)
                self.bestAttempt?.attachments = [attachment]
                self.finish(error: nil)
            } catch {
                self.finish(error: "couldn't attach it: \(error.localizedDescription)")
            }
        }.resume()
    }

    private func finish(error: String?) {
        guard let handler = contentHandler, let content = bestAttempt else { return }
        contentHandler = nil
        if let error, content.attachments.isEmpty {
            content.body += "\n(Photo unavailable: \(error))"
        }
        handler(content)
    }

    private func normalizeURL(_ raw: String) -> String? {
        var s = raw.trimmingCharacters(in: .whitespaces)
        guard !s.isEmpty else { return nil }
        if !s.hasPrefix("http") { s = "http://" + s }
        if s.hasSuffix("/") { s = String(s.dropLast()) }
        return s
    }
}
