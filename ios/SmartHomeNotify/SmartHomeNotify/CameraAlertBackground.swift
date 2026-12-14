import SwiftUI
import UIKit
import Combine

private let alertAppGroupDefaults = UserDefaults(suiteName: "group.io.github.priestc.SmartHomeNotify")!

extension Notification.Name {
    /// Posted when a camera alert push arrives or is tapped, so the background reloads.
    static let cameraAlertReceived = Notification.Name("cameraAlertReceived")
}

struct DrivewayAlert: Codable, Identifiable {
    let id: Int
    let ts: String
    let status: String
    let color: String?
    let make_model: String?
    let vehicle_type: String?
    let markings: String?
    let description: String?
    let has_image: Int
    let focus_x: Double?
    let focus_y: Double?
}

/// The newest camera alert (a vehicle that pulled into the driveway) and its
/// photo, shown as the background of the app's home screen so it's easy to
/// find after the notification banner is gone.
@MainActor
final class CameraAlertStore: ObservableObject {
    static let shared = CameraAlertStore()

    @Published var alert: DrivewayAlert?
    @Published var image: UIImage?
    @Published var errorMessage: String?

    private var loadedID: Int?

    private func baseURLs() -> [String] {
        ["localURL", "tailscaleURL"]
            .compactMap { alertAppGroupDefaults.string(forKey: $0) }
            .compactMap { raw in
                var s = raw.trimmingCharacters(in: .whitespaces)
                guard !s.isEmpty else { return nil }
                if !s.hasPrefix("http") { s = "http://" + s }
                if s.hasSuffix("/") { s = String(s.dropLast()) }
                return s
            }
    }

    private func get(_ path: String) async throws -> Data {
        let bases = baseURLs()
        guard !bases.isEmpty else {
            throw NSError(domain: "CameraAlert", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "No server URL set in Settings."])
        }
        var problems: [String] = []
        for base in bases {
            guard let url = URL(string: base + path) else { continue }
            do {
                let (data, resp) = try await URLSession.shared.data(
                    for: URLRequest(url: url, timeoutInterval: 8))
                if let http = resp as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
                    problems.append("\(url.host ?? base): HTTP \(http.statusCode)")
                    continue
                }
                return data
            } catch {
                problems.append("\(url.host ?? base): \(error.localizedDescription)")
            }
        }
        throw NSError(domain: "CameraAlert", code: 2,
                      userInfo: [NSLocalizedDescriptionKey: problems.joined(separator: "; ")])
    }

    func refresh() async {
        do {
            let data = try await get("/api/driveway-alerts?limit=20")
            let alerts = try JSONDecoder().decode([DrivewayAlert].self, from: data)
            guard let latest = alerts.first(where: { $0.status == "alerted" && $0.has_image == 1 }) else {
                alert = nil; image = nil; loadedID = nil; errorMessage = nil
                return
            }
            alert = latest
            if latest.id != loadedID || image == nil {
                let imgData = try await get("/api/driveway-alerts/\(latest.id)/image.jpg")
                guard let img = UIImage(data: imgData) else {
                    throw NSError(domain: "CameraAlert", code: 3,
                                  userInfo: [NSLocalizedDescriptionKey: "Alert photo couldn't be decoded."])
                }
                image = img
                loadedID = latest.id
            }
            errorMessage = nil
        } catch {
            errorMessage = "Couldn't load the latest camera alert: \(error.localizedDescription)"
        }
    }
}

extension DrivewayAlert {
    var headline: String {
        func ok(_ s: String?) -> String? {
            guard let s, !s.isEmpty, !["unknown", "none", "n/a"].contains(s.lowercased()) else { return nil }
            return s
        }
        var parts = [ok(color), ok(make_model)].compactMap { $0 }
        if let t = ok(vehicle_type), !parts.contains(where: { $0.lowercased().contains(t.lowercased()) }) {
            parts.append(t)
        }
        let s = parts.joined(separator: " ")
        return s.isEmpty ? "Vehicle pulled in" : s.prefix(1).uppercased() + s.dropFirst()
    }

    var date: Date? {
        let f = ISO8601DateFormatter()
        if let d = f.date(from: ts) { return d }
        let g = DateFormatter()
        g.dateFormat = "yyyy-MM-dd HH:mm:ss"
        return g.date(from: ts)
    }
}

/// Full-bleed photo of the latest alert, dimmed so content on top stays readable.
struct CameraAlertBackdrop: View {
    @ObservedObject var store: CameraAlertStore

    var body: some View {
        GeometryReader { geo in
            if let image = store.image, image.size.width > 0, image.size.height > 0 {
                // Aspect-fill the screen, but position the photo so the vehicle
                // (focus_x/focus_y from the server) sits in the middle of the
                // screen, as far as the photo's edges allow.
                let gw = geo.size.width, gh = geo.size.height
                let scale = max(gw / image.size.width, gh / image.size.height)
                let dw = image.size.width * scale, dh = image.size.height * scale
                let fx = CGFloat(store.alert?.focus_x ?? 0.5)
                let fy = CGFloat(store.alert?.focus_y ?? 0.5)
                let ox = min(0, max(gw - dw, gw / 2 - fx * dw))
                let oy = min(0, max(gh - dh, gh / 2 - fy * dh))
                Image(uiImage: image)
                    .resizable()
                    .frame(width: dw, height: dh)
                    .offset(x: ox, y: oy)
                    .frame(width: gw, height: gh, alignment: .topLeading)
                    .clipped()
                    .overlay(Color.black.opacity(0.2))
            } else {
                Color(.systemGroupedBackground)
            }
        }
        .ignoresSafeArea()
    }
}

/// Caption strip for the latest alert; tap to see the photo full screen.
struct CameraAlertCaption: View {
    @ObservedObject var store: CameraAlertStore
    @State private var showFull = false

    var body: some View {
        if let err = store.errorMessage {
            Text(err)
                .font(.footnote)
                .foregroundColor(.red)
                .padding(10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 12))
                .padding(.horizontal)
        } else if let alert = store.alert, store.image != nil {
            Button { showFull = true } label: {
                HStack(spacing: 10) {
                    Image(systemName: "car.fill")
                    VStack(alignment: .leading, spacing: 2) {
                        Text(alert.headline).font(.subheadline.weight(.semibold))
                        if let d = alert.date {
                            Text("Pulled in \(d.formatted(.relative(presentation: .named))) · \(d.formatted(date: .abbreviated, time: .shortened))")
                                .font(.caption)
                                .foregroundColor(.secondary)
                        }
                    }
                    Spacer()
                    Image(systemName: "arrow.up.left.and.arrow.down.right")
                }
                .padding(12)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 12))
            }
            .buttonStyle(.plain)
            .padding(.horizontal)
            .fullScreenCover(isPresented: $showFull) {
                CameraAlertFullScreen(store: store)
            }
        }
    }
}

/// The photo at full size: pinch to zoom, drag to pan, tap Done to close.
struct CameraAlertFullScreen: View {
    @ObservedObject var store: CameraAlertStore
    @Environment(\.dismiss) private var dismiss
    @State private var scale: CGFloat = 1
    @State private var lastScale: CGFloat = 1
    @State private var offset: CGSize = .zero
    @State private var lastOffset: CGSize = .zero

    var body: some View {
        ZStack(alignment: .topTrailing) {
            Color.black.ignoresSafeArea()
            if let image = store.image {
                Image(uiImage: image)
                    .resizable()
                    .scaledToFit()
                    .scaleEffect(scale)
                    .offset(offset)
                    .gesture(
                        MagnifyGesture()
                            .onChanged { scale = max(1, lastScale * $0.magnification) }
                            .onEnded { _ in
                                lastScale = scale
                                if scale == 1 { offset = .zero; lastOffset = .zero }
                            }
                            .simultaneously(with: DragGesture()
                                .onChanged { v in
                                    guard scale > 1 else { return }
                                    offset = CGSize(width: lastOffset.width + v.translation.width,
                                                    height: lastOffset.height + v.translation.height)
                                }
                                .onEnded { _ in lastOffset = offset })
                    )
                    .onTapGesture(count: 2) {
                        withAnimation { scale = 1; lastScale = 1; offset = .zero; lastOffset = .zero }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
            Button("Done") { dismiss() }
                .buttonStyle(.borderedProminent)
                .padding()
            if let alert = store.alert {
                VStack(alignment: .leading, spacing: 4) {
                    Text(alert.headline).font(.headline)
                    if let desc = alert.description { Text(desc).font(.caption) }
                }
                .foregroundColor(.white)
                .padding()
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottomLeading)
            }
        }
    }
}
