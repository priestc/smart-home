import SwiftUI
import UIKit
import PhotosUI
import Combine

// Product pictures. The tab lists the items bought recently (on scanned
// receipts) that have no picture yet, or whose photos didn't show something
// (its net weight, Nutrition Facts, ingredients or expiration date); older
// ones only come back when they're bought again. Tapping one opens the camera
// for as many photos of the package as wanted (the front first: it's the
// picture). The server reads all of a product's photos together and fills in
// whatever it finds; what it couldn't find is shown on the item's row. Photos
// sent are listed below; "Change" moves one to another product.

private let photosAppGroupDefaults = UserDefaults(suiteName: "group.io.github.priestc.SmartHomeNotify")!

struct ProductPhoto: Codable, Identifiable {
    let id: Int
    let uploaded_at: String
    let status: String          // waiting (for its receipt), processing, matched, unmatched, error
    let error: String?
    let product_id: Int?
    let product_name: String?
    let match_source: String?   // model, manual, receipt (taken for the item in the app), amazon or aliexpress
    let model_seen: String?
    let model_notes: String?
    let kind: String?           // front, nutrition, net_weight, other; nil = from before kinds (a label)
}

/// The parts of a package photographed for an item, in the order the camera asks for them.
enum PhotoKind: String, CaseIterable, Codable {
    case front, nutrition, net_weight

    var order: Int { Self.allCases.firstIndex(of: self) ?? 0 }

    var title: String {
        switch self {
        case .front:      return "Label"
        case .nutrition:  return "Nutrition Facts"
        case .net_weight: return "Net weight"
        }
    }

    var hint: String {
        switch self {
        case .front:      return "The front of the package, with the name"
        case .nutrition:  return "The whole Nutrition Facts panel, flat and in focus"
        case .net_weight: return "Where the net weight or count is printed"
        }
    }

    static func title(of raw: String?) -> String {
        raw.flatMap(PhotoKind.init(rawValue:))?.title ?? (raw == "other" ? "Other" : "Label")
    }
}

/// A fact about a product that none of its photos showed, e.g. "Ingredients"
struct MissingFact: Codable, Hashable {
    let key: String     // net_weight, nutrition, ingredients, expiration
    let title: String
}

/// An item bought recently whose product still needs photos: it has no
/// picture, or its photos didn't show everything looked for.
struct NeedingItem: Codable, Identifiable {
    let product_id: Int
    let name: String
    let raw_text: String        // as printed on the receipt
    let zone: String?
    let receipt_id: Int         // the receipt it was last bought on
    let merchant: String?
    let day: String             // YYYY-MM-DD
    var photo_kinds: [String]   // photos it already has (e.g. nutrition)
    var missing: [String]?      // the photos the server still wants (nil from older servers)
    var taken: [String]? = nil  // photos taken on this phone since the list was loaded
    var has_picture: Bool? = nil
    var missing_facts: [MissingFact]? = nil  // what no photo showed yet (nil from older servers)
    var label_error: String? = nil           // why reading its photos failed
    var id: Int { product_id }

    /// The photos still to take
    var kindsToTake: [PhotoKind] {
        let done = taken ?? []
        guard let missing else {
            // Older server: the label, plus the other parts it has no photo of
            // (Nutrition Facts only for groceries or not sorted yet)
            return PhotoKind.allCases.filter { kind in
                if kind == .nutrition && zone != nil && zone != "Grocery" { return false }
                return kind == .front || !(photo_kinds + done).contains(kind.rawValue)
            }
        }
        return PhotoKind.allCases.filter { missing.contains($0.rawValue) && !done.contains($0.rawValue) }
    }

    /// What it still needs, for its row: "Needs Nutrition Facts, Net weight"
    var needsText: String {
        kindsToTake.map(\.title).joined(separator: ", ")
    }
}

private struct NeedingResponse: Codable { let days: Int; let items: [NeedingItem] }

struct ProductSummary: Codable, Identifiable {
    let id: Int
    let name: String
    let merchants: String?
    let printed: String?
    let photo_id: Int?
    let times_bought: Int
}

private struct PhotoListResponse: Codable { let photos: [ProductPhoto] }
private struct ProductListResponse: Codable { let products: [ProductSummary] }
private struct PhotoUploadResponse: Codable { let id: Int }
private struct PhotoErrorResponse: Codable { let error: String }

/// The item a photo was taken for, and which part of its package it shows.
struct PhotoTakenFor: Codable {
    let productId: Int
    let receiptId: Int
    let label: String       // the item's name
    var kind: String? = nil // PhotoKind; nil from older versions of the app
    /// One of a set of photos read all together by the server
    var together: Bool? = nil
}

/// A photo still being sent from this device. It's also saved on the phone
/// (see UnsentPhotos) until the server has it, so it can be retried after a restart.
struct PendingPhotoUpload: Identifiable {
    let id: UUID
    let thumbnail: UIImage
    let jpeg: Data
    var takenFor: PhotoTakenFor?
    var progress = UploadProgress()
    /// Set when sending failed; the row then offers Retry.
    var error: String?
}

// MARK: - Store

@MainActor
final class ProductPhotosStore: ObservableObject {
    @Published var photos: [ProductPhoto] = []
    @Published var pending: [PendingPhotoUpload] = []
    @Published var loadError: String?
    /// The server URL that last answered; images are loaded from it.
    @Published var reachableBase: String?
    /// Set when a photo couldn't be saved on the phone (it then can't be retried after a restart).
    @Published var saveError: String?
    /// Items bought in the last `needingDays` days without a picture
    @Published var needing: [NeedingItem] = []
    @Published var needingDays = 14
    @Published var needingError: String?
    @Published var needingLoaded = false
    private var pollTask: Task<Void, Never>?
    private let unsent = UnsentPhotos(folder: "product-photos")

    init() {
        pending = unsent.load().reversed().map { saved in
            PendingPhotoUpload(id: saved.id,
                               thumbnail: UIImage(data: saved.jpeg)?.resizedForUpload(maxDimension: 200) ?? UIImage(),
                               jpeg: saved.jpeg,
                               takenFor: saved.info.flatMap { try? JSONDecoder().decode(PhotoTakenFor.self, from: $0) },
                               error: "Not sent yet. Tap Retry to send it.")
        }
    }

    enum PhotosError: LocalizedError {
        case noServer, unreachable, badImage, server(String)
        var errorDescription: String? {
            switch self {
            case .noServer:        return "No server URL configured. Set one in Settings."
            case .unreachable:     return "Could not reach the smart home server."
            case .badImage:        return "Could not encode the photo."
            case .server(let msg): return msg
            }
        }
    }

    private var candidates: [String] {
        [photosAppGroupDefaults.string(forKey: "localURL") ?? "",
         photosAppGroupDefaults.string(forKey: "tailscaleURL") ?? ""].compactMap(PhotoUploader.normalizeURL)
    }

    var webURL: URL? {
        (reachableBase ?? candidates.first).flatMap { URL(string: $0 + "/receipts/items") }
    }

    func imageURL(photoId: Int) -> URL? {
        (reachableBase ?? candidates.first).flatMap { URL(string: $0 + "/api/product-photos/\(photoId)/image") }
    }

    /// Tries each configured server URL in order (local first, then Tailscale) until one responds.
    /// A reachable server that returns an error status is reported as-is rather than retried.
    func request(path: String, method: String = "GET", body: Data? = nil,
                 contentType: String? = nil, timeout: TimeInterval = 8) async throws -> Data {
        guard !candidates.isEmpty else { throw PhotosError.noServer }
        var lastError: Error = PhotosError.unreachable
        for base in candidates {
            guard let url = URL(string: base + path) else { continue }
            var req = URLRequest(url: url, timeoutInterval: timeout)
            req.httpMethod = method
            if let body {
                req.setValue(contentType, forHTTPHeaderField: "Content-Type")
                req.httpBody = body
            }
            let data: Data, response: URLResponse
            do {
                (data, response) = try await URLSession.shared.data(for: req)
            } catch {
                lastError = error
                continue
            }
            guard let http = response as? HTTPURLResponse else { lastError = PhotosError.unreachable; continue }
            reachableBase = base
            guard (200..<300).contains(http.statusCode) else {
                let msg = (try? JSONDecoder().decode(PhotoErrorResponse.self, from: data))?.error
                throw PhotosError.server(msg ?? "Server returned HTTP \(http.statusCode)")
            }
            return data
        }
        throw lastError
    }

    func refreshNeeding() async {
        do {
            let r = try JSONDecoder().decode(NeedingResponse.self,
                                             from: try await request(path: "/api/products/needing-photos"))
            needing = r.items
            needingDays = r.days
            needingError = nil
        } catch {
            needingError = "Could not load the items to photograph: \(error.localizedDescription)"
        }
        needingLoaded = true
    }

    /// Items to photograph, leaving out those photographed since the list was
    /// loaded or still being sent: the server lists them again if their
    /// photos turn out not to show everything.
    var needingShown: [NeedingItem] {
        needing.filter { item in
            (item.taken ?? []).isEmpty && !pending.contains { $0.takenFor?.productId == item.product_id }
        }
    }

    /// Photos were taken for `productId`; hidden from the list until it's reloaded.
    func noteTaken(productId: Int) {
        guard let i = needing.firstIndex(where: { $0.product_id == productId }) else { return }
        needing[i].taken = ["photos"]
    }

    func refresh() async {
        do {
            let data = try await request(path: "/api/product-photos?limit=50")
            photos = try JSONDecoder().decode(PhotoListResponse.self, from: data).photos
            loadError = nil
        } catch {
            loadError = "Could not load photos: \(error.localizedDescription)"
        }
        schedulePollIfNeeded()
    }

    /// While the model is matching a photo (usually 20–40 s), check back every few seconds;
    /// while one waits for its receipt to be scanned, less often.
    private func schedulePollIfNeeded() {
        pollTask?.cancel()
        let seconds: UInt64
        if photos.contains(where: { $0.status == "processing" }) { seconds = 3 }
        else if photos.contains(where: { $0.status == "waiting" }) { seconds = 15 }
        else { return }
        pollTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: seconds * 1_000_000_000)
            guard !Task.isCancelled else { return }
            await self?.refresh()
        }
    }

    /// `takenFor`: the receipt item the app asked for; the server then assigns the
    /// photo to it directly instead of having the model match it.
    func upload(_ image: UIImage, takenFor: PhotoTakenFor? = nil) async {
        guard let jpeg = image.resizedForUpload(maxDimension: 2400).jpegData(compressionQuality: 0.8) else {
            loadError = PhotosError.badImage.localizedDescription
            return
        }
        let item = PendingPhotoUpload(id: UUID(), thumbnail: image.resizedForUpload(maxDimension: 200), jpeg: jpeg,
                                      takenFor: takenFor)
        pending.insert(item, at: 0)
        do {
            try unsent.save(item.id, jpeg, info: try takenFor.map { try JSONEncoder().encode($0) })
            saveError = nil
        } catch {
            saveError = "Couldn't save a copy of the photo on the phone, so if it fails to send it can only be retried until the app closes: \(error.localizedDescription)"
        }
        await send(item.id)
    }

    func retryPending(_ id: UUID) async {
        guard pending.first(where: { $0.id == id })?.error != nil else { return }
        await send(id)
    }

    /// Throws away a photo that was never sent.
    func discardPending(_ id: UUID) {
        unsent.remove(id)
        pending.removeAll { $0.id == id }
    }

    private func send(_ id: UUID) async {
        guard let i = pending.firstIndex(where: { $0.id == id }) else { return }
        let jpeg = pending[i].jpeg
        var path = "/api/product-photos"
        if let t = pending[i].takenFor {
            path += "?product_id=\(t.productId)&receipt_id=\(t.receiptId)"
            if let kind = t.kind { path += "&kind=\(kind)" }
            if t.together == true { path += "&together=1" }
        }
        pending[i].error = nil
        pending[i].progress = UploadProgress()
        do {
            let base = try await PhotoUploader.firstReachable(candidates)
            reachableBase = base
            _ = try await PhotoUploader.send(jpeg, to: base, path: path) { [weak self] p in
                guard let self, let j = self.pending.firstIndex(where: { $0.id == id }),
                      self.pending[j].error == nil else { return }
                self.pending[j].progress = p
            }
        } catch {
            if let j = pending.firstIndex(where: { $0.id == id }) {
                pending[j].error = "Upload failed: \(error.localizedDescription)"
            }
            return
        }
        unsent.remove(id)
        pending.removeAll { $0.id == id }
        await refresh()
        await refreshNeeding()
    }

    func products() async throws -> [ProductSummary] {
        try JSONDecoder().decode(ProductListResponse.self, from: try await request(path: "/api/products")).products
    }

    /// Point a photo at another product, or at none (productId nil).
    func setProduct(photoId: Int, productId: Int?) async throws {
        let value: Any = productId.map { $0 as Any } ?? NSNull()
        let body = try JSONSerialization.data(withJSONObject: ["product_id": value])
        let data = try await request(path: "/api/product-photos/\(photoId)/product", method: "POST",
                                     body: body, contentType: "application/json")
        let updated = try JSONDecoder().decode(ProductPhoto.self, from: data)
        if let i = photos.firstIndex(where: { $0.id == photoId }) { photos[i] = updated }
    }

    func retry(photoId: Int) async throws {
        _ = try await request(path: "/api/product-photos/\(photoId)/retry", method: "POST")
        await refresh()
    }

    func delete(photoId: Int) async throws {
        _ = try await request(path: "/api/product-photos/\(photoId)", method: "DELETE")
        photos.removeAll { $0.id == photoId }
    }
}

// MARK: - Tab root

/// Photographing one item: as many photos of its package as wanted.
struct CaptureSession: Identifiable {
    let item: NeedingItem
    var id: Int { item.product_id }
}

/// The items bought on one receipt, for a section of the list
private struct ReceiptGroup: Identifiable {
    let id: Int
    let title: String
    var items: [NeedingItem]
}

private func shortDay(_ day: String) -> String {
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd"
    guard let d = f.date(from: day) else { return day }
    return d.formatted(.dateTime.weekday(.abbreviated).month(.abbreviated).day())
}

struct ProductPhotosView: View {
    /// Shared with the Receipts tab, which reloads the list when a receipt has been read.
    @EnvironmentObject private var store: ProductPhotosStore
    @State private var capture: CaptureSession?
    @State private var libraryItems: [PhotosPickerItem] = []
    @State private var showLibrary = false
    /// The item the photos chosen from the library are of
    @State private var libraryTarget: NeedingItem?
    @State private var errorMessage: String?
    @State private var changing: ProductPhoto?

    private var hasCamera: Bool { UIImagePickerController.isSourceTypeAvailable(.camera) }

    private var groups: [ReceiptGroup] {
        var out: [ReceiptGroup] = []
        for item in store.needingShown {
            if let i = out.firstIndex(where: { $0.id == item.receipt_id }) {
                out[i].items.append(item)
            } else {
                out.append(ReceiptGroup(id: item.receipt_id,
                                        title: [item.merchant ?? "Receipt #\(item.receipt_id)", shortDay(item.day)]
                                            .joined(separator: " · "),
                                        items: [item]))
            }
        }
        return out
    }

    var body: some View {
        NavigationStack {
            List {
                if let err = errorMessage ?? store.saveError ?? store.needingError ?? store.loadError {
                    Section { Text(err).font(.footnote).foregroundColor(.red) }
                }

                if store.needingLoaded && groups.isEmpty && store.needingError == nil {
                    Section {
                        Text("Nothing to photograph. Every item bought in the last \(store.needingDays) days has a picture.")
                            .foregroundColor(.secondary)
                    }
                }
                ForEach(Array(groups.enumerated()), id: \.element.id) { index, group in
                    Section {
                        ForEach(group.items) { item in
                            Button { startCapture(item) } label: { NeedingRow(item: item) }
                                .contextMenu {
                                    Button {
                                        libraryTarget = item
                                        showLibrary = true
                                    } label: {
                                        Label("Choose Photos from Library", systemImage: "photo.on.rectangle")
                                    }
                                }
                        }
                    } header: {
                        Text(group.title)
                    } footer: {
                        if index == groups.count - 1 {
                            Text("Items bought in the last \(store.needingDays) days without a picture, or whose photos didn't show everything. Tap one and take as many photos of the package as you like (the front first), then tap Done: they're all read together. Touch and hold to choose photos from the library instead. Older items come back only when they're bought again.")
                        }
                    }
                }

                if !store.pending.isEmpty {
                    Section("Sending") {
                        ForEach(store.pending) { p in
                            PendingRow(upload: p,
                                       onRetry: { Task { await store.retryPending(p.id) } },
                                       onDiscard: { store.discardPending(p.id) })
                        }
                    }
                }

                if !store.photos.isEmpty {
                    Section("Photos sent") {
                        ForEach(store.photos) { photo in
                            PhotoRow(photo: photo, imageURL: store.imageURL(photoId: photo.id)) {
                                changing = photo
                            }
                            .swipeActions {
                                Button(role: .destructive) {
                                    Task {
                                        do { try await store.delete(photoId: photo.id) }
                                        catch { errorMessage = "Could not delete photo: \(error.localizedDescription)" }
                                    }
                                } label: { Label("Delete", systemImage: "trash") }
                                if photo.status != "processing" {
                                    Button {
                                        Task {
                                            do { try await store.retry(photoId: photo.id) }
                                            catch { errorMessage = "Could not retry: \(error.localizedDescription)" }
                                        }
                                    } label: { Label("Read Again", systemImage: "arrow.clockwise") }
                                    .tint(.blue)
                                }
                            }
                        }
                    }
                }

                if let url = store.webURL {
                    Section {
                        Link(destination: url) {
                            Label("Open Products in Browser", systemImage: "safari")
                        }
                    }
                }
            }
            .listStyle(.insetGrouped)
            .navigationTitle("Products")
            .refreshable {
                await store.refreshNeeding()
                await store.refresh()
            }
            .task { await store.refresh() }
            // Every time the tab is shown: a receipt may have been read meanwhile
            .onAppear { Task { await store.refreshNeeding() } }
            .sheet(item: $changing) { photo in
                ProductPickerSheet(store: store, photo: photo) { changing = nil }
            }
            .fullScreenCover(item: $capture) { session in
                ProductCaptureView(session: session,
                                   onPhoto: { index, image in upload(image, for: session.item, index: index) },
                                   onDone: { capture = nil })
            }
            .photosPicker(isPresented: $showLibrary, selection: $libraryItems, maxSelectionCount: 10,
                          selectionBehavior: .ordered, matching: .images)
            .onChange(of: libraryItems) { _, picked in
                guard !picked.isEmpty, let target = libraryTarget else { return }
                libraryItems = []
                libraryTarget = nil
                Task {
                    var images: [UIImage] = []
                    for item in picked {
                        do {
                            guard let data = try await item.loadTransferable(type: Data.self),
                                  let image = UIImage(data: data) else {
                                errorMessage = "Could not load one of the photos."
                                continue
                            }
                            images.append(image)
                        } catch {
                            errorMessage = "Could not load one of the photos: \(error.localizedDescription)"
                        }
                    }
                    if images.count == picked.count { errorMessage = nil }
                    for (i, image) in images.enumerated() { upload(image, for: target, index: i) }
                }
            }
        }
    }

    private func startCapture(_ item: NeedingItem) {
        if hasCamera {
            capture = CaptureSession(item: item)
        } else {
            // No camera (e.g. the simulator): choose the photos from the library
            libraryTarget = item
            showLibrary = true
        }
    }

    /// The `index`th photo of a set taken for `item`. The first is its
    /// picture (the front) if it has none yet; the server reads them all together.
    private func upload(_ image: UIImage, for item: NeedingItem, index: Int) {
        store.noteTaken(productId: item.product_id)
        let isPicture = index == 0 && !(item.has_picture ?? false)
        Task {
            await store.upload(image, takenFor: PhotoTakenFor(productId: item.product_id, receiptId: item.receipt_id,
                                                              label: item.name,
                                                              kind: isPicture ? PhotoKind.front.rawValue : "other",
                                                              together: true))
        }
    }
}

private struct NeedingRow: View {
    let item: NeedingItem

    var body: some View {
        HStack(spacing: 12) {
            Image(systemName: "camera")
                .foregroundColor(.accentColor)
                .frame(width: 28)
            VStack(alignment: .leading, spacing: 2) {
                Text(item.name).foregroundColor(.primary)
                if item.raw_text != item.name {
                    Text(item.raw_text).font(.caption.monospaced()).foregroundColor(.secondary)
                }
                let has = Array(Set(item.photo_kinds + (item.taken ?? [])))
                    .filter { k in !item.kindsToTake.contains { $0.rawValue == k } }
                    .sorted { (PhotoKind(rawValue: $0)?.order ?? 9) < (PhotoKind(rawValue: $1)?.order ?? 9) }
                    .map { PhotoKind.title(of: $0) }
                if let facts = item.missing_facts {
                    if item.has_picture == true && !facts.isEmpty {
                        Label("Not found: \(facts.map(\.title).joined(separator: ", "))",
                              systemImage: "questionmark.circle")
                            .font(.caption).foregroundColor(.orange)
                    }
                    if let err = item.label_error {
                        Label("Reading its photos failed: \(err)", systemImage: "exclamationmark.triangle.fill")
                            .font(.caption).foregroundColor(.red)
                    }
                } else {
                    // Older server
                    if !has.isEmpty {
                        Label("Has \(has.joined(separator: ", "))", systemImage: "checkmark.circle")
                            .font(.caption).foregroundColor(.green)
                    }
                    if !item.needsText.isEmpty && item.kindsToTake != [.front] {
                        Label("Needs \(item.needsText)", systemImage: "camera.viewfinder")
                            .font(.caption).foregroundColor(.orange)
                    }
                }
            }
            Spacer()
            Image(systemName: "chevron.right").font(.caption).foregroundColor(.secondary)
        }
    }
}

/// The camera again and again for as many photos of the package as wanted;
/// Done (or Cancel) stops. The server reads them all together.
private struct ProductCaptureView: View {
    let session: CaptureSession
    let onPhoto: (Int, UIImage) -> Void
    let onDone: () -> Void
    @State private var count = 0

    var body: some View {
        let first = count == 0 && !(session.item.has_picture ?? false)
        let wanted = (session.item.missing_facts ?? []).map(\.title)
        CameraPicker(prompt: "\(first ? "Front" : "Photo \(count + 1)")\n\(session.item.name)",
                     detail: first
                        ? "The front of the package first. Then as many as you like of the rest: Nutrition Facts, ingredients, net weight, expiration date."
                        : "\(count) taken. Anything else on the package\(wanted.isEmpty ? "" : " (looking for \(wanted.joined(separator: ", ")))"), or Done.",
                     onSkip: onDone,
                     skipTitle: count == 0 ? "Cancel" : "Done (\(count) photo\(count == 1 ? "" : "s"))") { image in
            if let image {
                onPhoto(count, image)
                count += 1
            } else {
                onDone()
            }
        }
        .id(count)   // a fresh camera for each photo
        .ignoresSafeArea()
    }
}

private struct PendingRow: View {
    let upload: PendingPhotoUpload
    let onRetry: () -> Void
    let onDiscard: () -> Void
    @State private var confirmDiscard = false

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Image(uiImage: upload.thumbnail)
                .resizable().scaledToFill()
                .frame(width: 52, height: 52)
                .clipShape(RoundedRectangle(cornerRadius: 6))
            VStack(alignment: .leading, spacing: 4) {
                if let t = upload.takenFor {
                    Text(t.label).font(.subheadline.weight(.semibold))
                    if let kind = t.kind { Text(PhotoKind.title(of: kind)).font(.caption).foregroundColor(.secondary) }
                }
                if let err = upload.error {
                    Label("Not sent", systemImage: "exclamationmark.triangle.fill").foregroundColor(.red)
                    Text(err).font(.caption).foregroundColor(.red)
                    HStack {
                        Button(action: onRetry) {
                            Label("Retry", systemImage: "arrow.clockwise")
                        }
                        .buttonStyle(.borderedProminent)
                        Button("Discard", role: .destructive) { confirmDiscard = true }
                            .buttonStyle(.bordered)
                    }
                    .font(.caption)
                    .padding(.top, 2)
                } else {
                    Text("Uploading…")
                    UploadProgressBar(progress: upload.progress)
                }
            }
            Spacer(minLength: 0)
        }
        .confirmationDialog("Discard this product photo? It was never sent to the server.",
                            isPresented: $confirmDiscard, titleVisibility: .visible) {
            Button("Discard Photo", role: .destructive, action: onDiscard)
        }
    }
}

private struct PhotoThumb: View {
    let url: URL?
    var size: CGFloat = 52

    var body: some View {
        AsyncImage(url: url) { phase in
            switch phase {
            case .success(let img): img.resizable().scaledToFill()
            case .failure: Image(systemName: "photo").foregroundColor(.secondary)
            default: ProgressView()
            }
        }
        .frame(width: size, height: size)
        .background(Color(.secondarySystemBackground))
        .clipShape(RoundedRectangle(cornerRadius: 6))
    }
}

private struct PhotoRow: View {
    let photo: ProductPhoto
    let imageURL: URL?
    let onChange: () -> Void

    var body: some View {
        HStack(spacing: 12) {
            PhotoThumb(url: imageURL)
            VStack(alignment: .leading, spacing: 2) {
                switch photo.status {
                case "processing":
                    Text("Matching…")
                    Text("Usually takes 20–40 seconds").font(.caption).foregroundColor(.secondary)
                case "waiting":
                    Label("Waiting for receipt", systemImage: "clock").foregroundColor(.orange)
                    Text("Matched once the receipt it came with is scanned").font(.caption).foregroundColor(.secondary)
                case "matched":
                    Text(photo.product_name ?? "Product #\(photo.product_id ?? 0)").font(.body)
                    Text(photo.kind.map { PhotoKind.title(of: $0) }
                         ?? ["manual": "Picked by hand", "receipt": "Taken for this receipt item", "amazon": "From the Amazon order page", "aliexpress": "From the AliExpress order email"][photo.match_source ?? ""]
                         ?? "Matched by the model")
                        .font(.caption).foregroundColor(.secondary)
                case "unmatched":
                    Label("No match", systemImage: "questionmark.circle").foregroundColor(.orange)
                    if let seen = photo.model_seen {
                        Text("Looks like: \(seen)").font(.caption).foregroundColor(.secondary)
                    }
                default:
                    Label("Failed", systemImage: "exclamationmark.triangle.fill").foregroundColor(.red)
                    Text(photo.error ?? "Matching failed").font(.caption).foregroundColor(.red)
                }
            }
            Spacer()
            if photo.status == "processing" {
                ProgressView()
            } else {
                Button(photo.status == "matched" ? "Change" : "Pick", action: onChange)
                    .buttonStyle(.bordered)
                    .font(.caption)
            }
        }
    }
}

// MARK: - Picking the product by hand

private struct ProductPickerSheet: View {
    @ObservedObject var store: ProductPhotosStore
    let photo: ProductPhoto
    let onDone: () -> Void

    @State private var products: [ProductSummary] = []
    @State private var loading = true
    @State private var error: String?
    @State private var search = ""
    @State private var saving = false
    @State private var missingOnly = true

    private var shown: [ProductSummary] {
        let q = search.trimmingCharacters(in: .whitespaces).lowercased()
        return products.filter { p in
            if missingOnly && p.photo_id != nil && p.id != photo.product_id { return false }
            guard !q.isEmpty else { return true }
            return [p.name, p.merchants ?? "", p.printed ?? ""].contains { $0.lowercased().contains(q) }
        }
    }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    HStack(spacing: 12) {
                        PhotoThumb(url: store.imageURL(photoId: photo.id), size: 64)
                        VStack(alignment: .leading, spacing: 2) {
                            if let seen = photo.model_seen {
                                Text("Model saw: \(seen)").font(.caption)
                            }
                            Text("Currently: \(photo.product_name ?? "no product")")
                                .font(.caption).foregroundColor(.secondary)
                        }
                    }
                    Toggle("Only products without a picture", isOn: $missingOnly)
                }
                if let error {
                    Section { Text(error).font(.footnote).foregroundColor(.red) }
                }
                if loading {
                    Section { HStack { Spacer(); ProgressView(); Spacer() } }
                } else {
                    Section {
                        ForEach(shown) { p in
                            Button { choose(p.id) } label: {
                                HStack(spacing: 12) {
                                    if let pid = p.photo_id {
                                        PhotoThumb(url: store.imageURL(photoId: pid), size: 40)
                                    }
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(p.name).foregroundColor(.primary)
                                        let meta = [p.merchants, p.printed].compactMap { $0 }.joined(separator: " · ")
                                        if !meta.isEmpty {
                                            Text(meta).font(.caption).foregroundColor(.secondary).lineLimit(2)
                                        }
                                    }
                                    Spacer()
                                    if p.id == photo.product_id {
                                        Image(systemName: "checkmark").foregroundColor(.accentColor)
                                    }
                                }
                            }
                            .disabled(saving)
                        }
                        if shown.isEmpty {
                            Text(products.isEmpty ? "No products yet. Scan a receipt first." : "No products match.")
                                .foregroundColor(.secondary)
                        }
                    }
                    if photo.product_id != nil {
                        Section {
                            Button("Not any of these", role: .destructive) { choose(nil) }
                                .disabled(saving)
                        }
                    }
                }
            }
            .searchable(text: $search, placement: .navigationBarDrawer(displayMode: .always),
                        prompt: "Name, store or printed text")
            .navigationTitle("Which product?")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel", action: onDone) }
                if saving { ToolbarItem(placement: .confirmationAction) { ProgressView() } }
            }
            .task {
                do {
                    products = try await store.products()
                    error = nil
                } catch {
                    self.error = "Could not load products: \(error.localizedDescription)"
                }
                loading = false
            }
        }
    }

    private func choose(_ productId: Int?) {
        saving = true
        Task {
            do {
                try await store.setProduct(photoId: photo.id, productId: productId)
                onDone()
            } catch {
                self.error = "Could not save: \(error.localizedDescription)"
            }
            saving = false
        }
    }
}
