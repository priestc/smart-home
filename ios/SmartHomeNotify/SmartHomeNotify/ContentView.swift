import SwiftUI
import UIKit
import WidgetKit
import Darwin
import Combine

private let appGroupDefaults = UserDefaults(suiteName: "group.io.github.priestc.SmartHomeNotify")!

enum AppTab: Hashable { case garage, gas, receipts, products, settings }

/// Which tab is showing, so one tab can send you to another (a read receipt's
/// "Photograph" opens Products).
@MainActor
final class AppRouter: ObservableObject {
    @Published var tab: AppTab = .garage
}

struct ContentView: View {
    /// One uploader for product photos, used by both the Receipts and Products tabs
    @StateObject private var productPhotos = ProductPhotosStore()
    @StateObject private var router = AppRouter()

    var body: some View {
        TabView(selection: $router.tab) {
            GarageDoorsView()
                .tabItem {
                    Label("Garage Doors", systemImage: "door.garage.closed")
                }
                .tag(AppTab.garage)
            GasPricesView()
                .tabItem {
                    Label("Gas", systemImage: "fuelpump")
                }
                .tag(AppTab.gas)
            ReceiptsView()
                .tabItem {
                    Label("Receipts", systemImage: "receipt")
                }
                .tag(AppTab.receipts)
            ProductPhotosView()
                .tabItem {
                    Label("Products", systemImage: "cart")
                }
                .tag(AppTab.products)
            SettingsView()
                .tabItem {
                    Label("Settings", systemImage: "gear")
                }
                .tag(AppTab.settings)
        }
        .environmentObject(productPhotos)
        .environmentObject(router)
        .onReceive(NotificationCenter.default.publisher(for: .cameraAlertReceived)) { note in
            if note.userInfo?["open"] as? Bool == true { router.tab = .garage }
        }
    }
}

struct SettingsView: View {
    @AppStorage("localURL",     store: appGroupDefaults) private var localURL     = ""
    @AppStorage("tailscaleURL", store: appGroupDefaults) private var tailscaleURL = ""
    @AppStorage("presenceName") private var presenceName = ""
    @AppStorage("presenceRegistered") private var presenceRegistered = false

    @State private var pushStatus: String? = nil
    @State private var isRegistering = false
    @State private var presenceStatus: String? = nil
    @State private var isRegisteringPresence = false

    private enum Field { case localURL, tailscaleURL, presenceName }
    @FocusState private var focusedField: Field?

    var body: some View {
        NavigationView {
            Form {
                Section(header: Text("Server"), footer: Text("Use smart-home.lan — it works at home and over Tailscale. The second address is an optional fallback; registration is attempted on both.")) {
                    TextField("smart-home.lan", text: $localURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .listRowSeparator(.visible)
                        .focused($focusedField, equals: .localURL)
                        .submitLabel(.next)
                        .onSubmit { focusedField = .tailscaleURL }
                    TextField("Fallback (optional), e.g. 192.168.1.190:5000", text: $tailscaleURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .focused($focusedField, equals: .tailscaleURL)
                        .submitLabel(.done)
                        .onSubmit { focusedField = nil }
                }

                Section {
                    Button(action: registerForPush) {
                        if isRegistering {
                            HStack {
                                ProgressView()
                                Text("Registering…").padding(.leading, 8)
                            }
                        } else {
                            Text("Register for Notifications")
                        }
                    }
                    .disabled((localURL.isEmpty && tailscaleURL.isEmpty) || isRegistering)
                }

                if let pushStatus {
                    Section {
                        Text(pushStatus)
                            .font(.footnote)
                            .foregroundColor(pushStatus.hasPrefix("✓") ? .green : .red)
                    }
                }

                Section(
                    header: Text("Presence Detection"),
                    footer: Text("The server detects you at home via your local IP and Bluetooth name. Both must be absent to mark you away.")
                ) {
                    TextField("Device name", text: $presenceName)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .focused($focusedField, equals: .presenceName)
                        .submitLabel(.done)
                        .onSubmit { focusedField = nil }
                    Button(action: registerPresenceDevice) {
                        if isRegisteringPresence {
                            HStack {
                                ProgressView()
                                Text("Registering…").padding(.leading, 8)
                            }
                        } else {
                            Text(presenceRegistered ? "Re-register as Presence Device" : "Register as Presence Device")
                        }
                    }
                    .disabled(localURL.isEmpty || presenceName.isEmpty || isRegisteringPresence)
                }

                if let presenceStatus {
                    Section {
                        Text(presenceStatus)
                            .font(.footnote)
                            .foregroundColor(presenceStatus.hasPrefix("✓") ? .green : .red)
                    }
                }

                Section(header: Text("About")) {
                    Text("You'll receive a push notification when the smart home server detects you've left home.")
                        .font(.footnote)
                        .foregroundColor(.secondary)
                }
            }
            .scrollDismissesKeyboard(.interactively)
            .navigationTitle("Smart Home")
            .toolbar {
                ToolbarItemGroup(placement: .keyboard) {
                    Spacer()
                    Button("Done") { focusedField = nil }
                }
            }
        }
        .onDisappear { focusedField = nil }
        .onAppear {
            if presenceName.isEmpty || presenceName == "iPhone" || presenceName == "iPad" {
                presenceName = resolveDeviceName()
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .apnsTokenReceived)) { _ in
            if !localURL.isEmpty || !tailscaleURL.isEmpty {
                registerForPush()
            }
        }
    }

    private func normalizeURL(_ raw: String) -> String? {
        var s = raw.trimmingCharacters(in: .whitespaces)
        guard !s.isEmpty else { return nil }
        if !s.hasPrefix("http") { s = "http://" + s }
        if s.hasSuffix("/") { s = String(s.dropLast()) }
        return s
    }

    private func getLocalIPAddress() -> String? {
        var addr: String?
        var ifaddr: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifaddr) == 0 else { return nil }
        defer { freeifaddrs(ifaddr) }
        var ptr = ifaddr
        while ptr != nil {
            defer { ptr = ptr?.pointee.ifa_next }
            let iface = ptr!.pointee
            guard iface.ifa_addr.pointee.sa_family == UInt8(AF_INET),
                  String(cString: iface.ifa_name) == "en0" else { continue }
            var hostname = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            getnameinfo(iface.ifa_addr, socklen_t(iface.ifa_addr.pointee.sa_len),
                        &hostname, socklen_t(hostname.count), nil, 0, NI_NUMERICHOST)
            addr = String(cString: hostname)
        }
        return addr
    }

    private func registerForPush() {
        focusedField = nil
        guard let token = UserDefaults.standard.string(forKey: "apnsDeviceToken"), !token.isEmpty else {
            pushStatus = "No device token yet — make sure notifications are allowed in Settings."
            return
        }

        let candidates = [localURL, tailscaleURL].compactMap { normalizeURL($0) }
        guard !candidates.isEmpty else {
            pushStatus = "Enter at least one server URL."
            return
        }

        isRegistering = true
        pushStatus = nil

        let body = try? JSONSerialization.data(withJSONObject: ["token": token])
        let group = DispatchGroup()
        var successes: [String] = []
        var failures:  [String] = []
        let lock = NSLock()

        for urlStr in candidates {
            guard let url = URL(string: "\(urlStr)/api/register-push-token") else {
                lock.lock(); failures.append(urlStr); lock.unlock()
                continue
            }
            var request = URLRequest(url: url, timeoutInterval: 10)
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = body

            group.enter()
            URLSession.shared.dataTask(with: request) { _, response, error in
                lock.lock()
                if error == nil, let http = response as? HTTPURLResponse, http.statusCode == 200 {
                    successes.append(urlStr)
                } else {
                    failures.append(urlStr)
                }
                lock.unlock()
                group.leave()
            }.resume()
        }

        group.notify(queue: .main) {
            isRegistering = false
            if successes.isEmpty {
                pushStatus = "Could not reach any server. Check URLs and try again."
            } else if successes.count == candidates.count {
                pushStatus = "✓ Registered on all \(successes.count) server URL(s)."
            } else {
                pushStatus = "✓ Registered on \(successes.count) of \(candidates.count) URLs (local may be unreachable when away)."
            }
            WidgetCenter.shared.reloadAllTimelines()
        }
    }

    private func resolveDeviceName() -> String {
        let name = UIDevice.current.name
        if name != "iPhone" && name != "iPad" && name != "iPod touch" {
            return name
        }
        // iOS 16+ privacy restriction — derive from mDNS hostname
        var buf = [CChar](repeating: 0, count: 256)
        gethostname(&buf, buf.count)
        return String(cString: buf).replacingOccurrences(of: ".local", with: "")
    }

    private func deviceModelName() -> String {
        var sysinfo = utsname()
        uname(&sysinfo)
        let machine = withUnsafeBytes(of: &sysinfo.machine) { bytes in
            String(bytes: bytes.prefix(while: { $0 != 0 }), encoding: .utf8) ?? ""
        }
        let models: [String: String] = [
            "iPhone17,1": "iPhone 16 Pro",
            "iPhone17,2": "iPhone 16 Pro Max",
            "iPhone17,3": "iPhone 16",
            "iPhone17,4": "iPhone 16 Plus",
            "iPhone16,1": "iPhone 15 Pro",
            "iPhone16,2": "iPhone 15 Pro Max",
            "iPhone15,4": "iPhone 15",
            "iPhone15,5": "iPhone 15 Plus",
            "iPhone15,2": "iPhone 14 Pro",
            "iPhone15,3": "iPhone 14 Pro Max",
            "iPhone14,7": "iPhone 14",
            "iPhone14,8": "iPhone 14 Plus",
            "iPhone14,2": "iPhone 13 Pro",
            "iPhone14,3": "iPhone 13 Pro Max",
            "iPhone14,4": "iPhone 13 mini",
            "iPhone14,5": "iPhone 13",
            "iPhone13,1": "iPhone 12 mini",
            "iPhone13,2": "iPhone 12",
            "iPhone13,3": "iPhone 12 Pro",
            "iPhone13,4": "iPhone 12 Pro Max",
            "iPhone12,1": "iPhone 11",
            "iPhone12,3": "iPhone 11 Pro",
            "iPhone12,5": "iPhone 11 Pro Max",
            "i386": "Simulator", "x86_64": "Simulator", "arm64": "Simulator",
        ]
        return models[machine] ?? machine
    }

    private func registerPresenceDevice() {
        focusedField = nil
        guard let urlStr = normalizeURL(localURL),
              let url = URL(string: "\(urlStr)/api/register-presence-device") else {
            presenceStatus = "Enter a local server URL first."
            return
        }
        isRegisteringPresence = true
        presenceStatus = nil

        let localIP = getLocalIPAddress() ?? ""
        let body = try? JSONSerialization.data(withJSONObject: [
            "name": presenceName,
            "local_ip": localIP,
            "bluetooth_name": presenceName,
            "model_name": deviceModelName(),
        ])
        var request = URLRequest(url: url, timeoutInterval: 10)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = body

        URLSession.shared.dataTask(with: request) { _, response, error in
            DispatchQueue.main.async {
                isRegisteringPresence = false
                if error == nil, let http = response as? HTTPURLResponse, http.statusCode == 200 {
                    presenceStatus = "✓ Registered. Local IP: \(localIP.isEmpty ? "unknown" : localIP)"
                    presenceRegistered = true
                } else {
                    presenceStatus = "Registration failed. Is the local URL reachable?"
                }
            }
        }.resume()
    }
}
