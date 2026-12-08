"""Desktop window for updating ESP32 relay firmware over USB.

Launch with ``smart-home flash-gui``. The window watches USB in real time and
reports every device that's plugged in or pulled out, so a power-only cable is
obvious straight away (the board's light comes on but nothing shows up here).
Once an ESP32's USB-serial port appears, an Update button flashes the latest
firmware. The relay's WiFi, token and name live in NVS and are kept.
"""
from __future__ import annotations

import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import tkinter as tk
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from smart_home import relay as _relay

SCAN_INTERVAL_MS = 250

# USB-to-serial bridge chips found on ESP32 boards (vendor, product) → name.
# A product of None matches any product from that vendor.
USB_SERIAL_CHIPS: dict[tuple[str, str | None], str] = {
    ("10c4", "ea60"): "Silicon Labs CP210x",
    ("1a86", "7523"): "WCH CH340",
    ("1a86", "55d4"): "WCH CH9102",
    ("1a86", "55d3"): "WCH CH343",
    ("0403", "6001"): "FTDI FT232",
    ("0403", "6010"): "FTDI FT2232",
    ("0403", "6015"): "FTDI FT231X",
    ("303a", None): "Espressif native USB",
}

# Kernel messages that mean something was plugged in but couldn't be talked
# to — the signature of a damaged cable or a loose connector.
KERNEL_USB_ERRORS = re.compile(
    r"unable to enumerate|descriptor read|not accepting address|"
    r"cannot reset|over-current|error -71|error -110|attempt power cycle",
    re.IGNORECASE,
)

COLORS = {
    "wait": "#8a8f98",
    "ok": "#1f9d55",
    "warn": "#d48806",
    "error": "#d0342c",
    "busy": "#2f6fdb",
}


@dataclass(frozen=True)
class UsbDevice:
    path: str            # sysfs name, e.g. "3-3.2.4"
    vid: str
    pid: str
    name: str

    @property
    def serial_chip(self) -> str | None:
        return (USB_SERIAL_CHIPS.get((self.vid, self.pid))
                or USB_SERIAL_CHIPS.get((self.vid, None)))

    def label(self) -> str:
        chip = self.serial_chip
        text = self.name or "Unknown device"
        if chip and chip.lower() not in text.lower():
            text = f"{text} ({chip})"
        return f"{text}  [{self.vid}:{self.pid}]"


@dataclass(frozen=True)
class SerialPort:
    device: str
    description: str
    vid: str | None
    pid: str | None

    @property
    def is_esp_bridge(self) -> bool:
        if not self.vid:
            return False
        return ((self.vid, self.pid) in USB_SERIAL_CHIPS
                or (self.vid, None) in USB_SERIAL_CHIPS)

    @property
    def writable(self) -> bool:
        return os.access(self.device, os.R_OK | os.W_OK)


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def scan_usb_devices() -> dict[str, UsbDevice]:
    """Every USB device the kernel knows about, keyed by sysfs path (Linux)."""
    devices: dict[str, UsbDevice] = {}
    root = Path("/sys/bus/usb/devices")
    if not root.is_dir():
        return devices
    for entry in root.iterdir():
        vid = _read(entry / "idVendor")
        if not vid or entry.name.startswith("usb"):   # skip interfaces & root hubs
            continue
        name = " ".join(p for p in (_read(entry / "manufacturer"),
                                    _read(entry / "product")) if p)
        devices[entry.name] = UsbDevice(entry.name, vid, _read(entry / "idProduct"), name)
    return devices


def scan_serial_ports() -> list[SerialPort]:
    from serial.tools import list_ports
    ports = []
    for p in list_ports.comports():
        if not re.search(r"ttyUSB|ttyACM|usbserial|usbmodem|SLAB|wchusb", p.device):
            continue
        ports.append(SerialPort(
            device=p.device,
            description=p.description if p.description != "n/a" else "",
            vid=f"{p.vid:04x}" if p.vid is not None else None,
            pid=f"{p.pid:04x}" if p.pid is not None else None,
        ))
    return sorted(ports, key=lambda p: (not p.is_esp_bridge, p.device))


class FlashWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.usb: dict[str, UsbDevice] = scan_usb_devices()
        self.ports: list[SerialPort] = []
        self.flashing = False
        self.result: tuple[str, str] | None = None   # (port, "ok"|"error")
        self.version, self.rev = _relay.firmware_version()
        self.firmware_error = (None if _relay._APP_BIN.exists()
                               else _relay.firmware_missing_message())

        root.title("ESP32 Relay Firmware Updater")
        root.geometry("760x620")
        root.minsize(620, 500)
        self._build()

        self._log_activity(f"Watching USB — {len(self.usb)} device(s) already connected. "
                           "Plug in the ESP32.")
        self._start_kernel_watch()
        self._tick()

    # ── Layout ──────────────────────────────────────────────────────────────
    def _build(self):
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Big.TButton", font=("TkDefaultFont", 14, "bold"), padding=(24, 10))

        outer = ttk.Frame(self.root, padding=16)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="ESP32 Relay Firmware Updater",
                  font=("TkDefaultFont", 16, "bold")).pack(anchor="w")
        fw = (f"Firmware to install: v{self.version} (rev{self.rev})"
              if not self.firmware_error else "Firmware binary missing — see below")
        ttk.Label(outer, text=fw, foreground="#555").pack(anchor="w", pady=(2, 12))

        # Status card
        card = tk.Frame(outer, bd=1, relief="solid", bg="white", padx=14, pady=12)
        card.pack(fill="x")
        top = tk.Frame(card, bg="white")
        top.pack(fill="x")
        self.dot = tk.Canvas(top, width=22, height=22, bg="white", highlightthickness=0)
        self.dot_id = self.dot.create_oval(3, 3, 19, 19, fill=COLORS["wait"], outline="")
        self.dot.pack(side="left", padx=(0, 10))
        self.headline = tk.Label(top, text="", bg="white", anchor="w",
                                 font=("TkDefaultFont", 13, "bold"))
        self.headline.pack(side="left", fill="x", expand=True)
        self.detail = tk.Label(card, text="", bg="white", anchor="w", justify="left",
                               wraplength=680, fg="#444")
        self.detail.pack(fill="x", pady=(6, 0))

        actions = tk.Frame(card, bg="white")
        actions.pack(fill="x", pady=(10, 0))
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(actions, textvariable=self.port_var,
                                     state="readonly", width=40)
        self.update_btn = ttk.Button(actions, text="Update firmware",
                                     style="Big.TButton", command=self._start_flash)

        self.progress = ttk.Progressbar(outer, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(12, 4))

        panes = ttk.PanedWindow(outer, orient="vertical")
        panes.pack(fill="both", expand=True, pady=(4, 0))

        act = ttk.LabelFrame(panes, text="USB activity", padding=4)
        self.activity = ScrolledText(act, height=7, font=("TkFixedFont", 9),
                                     state="disabled", wrap="word")
        self.activity.pack(fill="both", expand=True)
        self.activity.tag_configure("plug", foreground=COLORS["ok"])
        self.activity.tag_configure("unplug", foreground="#777")
        self.activity.tag_configure("error", foreground=COLORS["error"])
        panes.add(act, weight=1)

        out = ttk.LabelFrame(panes, text="esptool output", padding=4)
        self.output = ScrolledText(out, height=8, font=("TkFixedFont", 9),
                                   state="disabled", wrap="none")
        self.output.pack(fill="both", expand=True)
        self.output.tag_configure("error", foreground=COLORS["error"])
        panes.add(out, weight=1)

    # ── Logging helpers ─────────────────────────────────────────────────────
    @staticmethod
    def _append(widget: ScrolledText, text: str, tag: str | None = None):
        widget.configure(state="normal")
        widget.insert("end", text + "\n", tag or ())
        widget.see("end")
        widget.configure(state="disabled")

    def _log_activity(self, text: str, tag: str | None = None):
        self._append(self.activity, f"{time.strftime('%H:%M:%S')}  {text}", tag)

    # ── Kernel log (catches devices that fail to enumerate) ─────────────────
    def _start_kernel_watch(self):
        if not sys.platform.startswith("linux"):
            return

        def run():
            try:
                proc = subprocess.Popen(
                    ["journalctl", "-k", "-f", "-n", "0", "-o", "cat"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                )
            except OSError as e:
                self.events.put(("kernel-unavailable", str(e)))
                return
            for line in proc.stdout:
                if KERNEL_USB_ERRORS.search(line):
                    self.events.put(("kernel-error", line.strip()))
            code = proc.wait()
            self.events.put(("kernel-unavailable",
                             f"journalctl exited with status {code}"))

        threading.Thread(target=run, daemon=True).start()

    # ── Main loop ───────────────────────────────────────────────────────────
    def _tick(self):
        try:
            self._scan()
        except Exception as e:   # keep scanning, but say what went wrong
            self._log_activity(f"USB scan failed: {e}", "error")
        self._drain_events()
        self._refresh_status()
        self.root.after(SCAN_INTERVAL_MS, self._tick)

    def _scan(self):
        now = scan_usb_devices()
        for key in now.keys() - self.usb.keys():
            dev = now[key]
            note = "  ← USB-serial chip, data is working" if dev.serial_chip else ""
            self._log_activity(f"Plugged in: {dev.label()}{note}", "plug")
        for key in self.usb.keys() - now.keys():
            self._log_activity(f"Unplugged: {self.usb[key].label()}", "unplug")
        self.usb = now

        ports = scan_serial_ports()
        if [p.device for p in ports] != [p.device for p in self.ports]:
            added = {p.device for p in ports} - {p.device for p in self.ports}
            for p in ports:
                if p.device in added:
                    self._log_activity(f"Serial port appeared: {p.device}", "plug")
            if self.result and self.result[0] not in {p.device for p in ports}:
                self.result = None   # the board we just flashed was unplugged
            self.ports = ports
            self.port_box["values"] = [self._port_label(p) for p in ports]
            if ports and self.port_var.get() not in self.port_box["values"]:
                self.port_var.set(self.port_box["values"][0])

    def _drain_events(self):
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                return
            if kind == "kernel-error":
                self._log_activity(
                    f"Kernel USB error: {payload} — something is plugged in but "
                    "can't communicate (bad cable or loose connector)", "error")
            elif kind == "kernel-unavailable":
                self._log_activity(
                    f"Can't watch the kernel log ({payload}); failed USB "
                    "connections won't be reported.", "error")
            elif kind == "output":
                self._append(self.output, payload,
                             "error" if re.search(r"error|fatal|failed", payload, re.I) else None)
            elif kind == "progress":
                self.progress["value"] = payload
            elif kind == "done":
                self.flashing = False
                port, error = payload
                if error:
                    self.result = (port, "error")
                    self._flash_error = error
                    self._append(self.output, f"\nFAILED: {error}", "error")
                    self._log_activity(f"Firmware update on {port} failed", "error")
                else:
                    self.result = (port, "ok")
                    self.progress["value"] = 100
                    self._log_activity(f"Firmware updated on {port}", "plug")

    @staticmethod
    def _port_label(p: SerialPort) -> str:
        return f"{p.device} — {p.description}" if p.description else p.device

    def _selected_port(self) -> SerialPort | None:
        for p in self.ports:
            if self._port_label(p) == self.port_var.get():
                return p
        return self.ports[0] if self.ports else None

    def _set_status(self, color: str, headline: str, detail: str,
                    show_ports=False, show_button=False, button_enabled=True):
        self.dot.itemconfigure(self.dot_id, fill=COLORS[color])
        self.headline.configure(text=headline)
        self.detail.configure(text=detail)
        if show_ports and len(self.ports) > 1:
            self.port_box.pack(side="left", padx=(0, 12))
        else:
            self.port_box.pack_forget()
        if show_button:
            self.update_btn.pack(side="left")
            self.update_btn.state(["!disabled"] if button_enabled else ["disabled"])
        else:
            self.update_btn.pack_forget()

    def _refresh_status(self):
        if self.firmware_error:
            self._set_status("error", "Firmware binary not found", self.firmware_error)
            return

        port = self._selected_port()

        if self.flashing:
            self._set_status("busy", f"Updating firmware on {port.device if port else '…'}",
                             "Don't unplug the board until this finishes.",
                             show_button=True, button_enabled=False)
            return

        if self.result and port and self.result[0] == port.device:
            if self.result[1] == "ok":
                self._set_status(
                    "ok", f"Updated to v{self.version} (rev{self.rev})",
                    "The relay has rebooted with the new firmware and kept its WiFi "
                    "and name. You can unplug it, or plug in the next one.",
                    show_ports=True, show_button=True)
                self.update_btn.configure(text="Update again")
            else:
                self._set_status(
                    "error", "Update failed",
                    f"{self._flash_error}\n\nSee the esptool output below. If it "
                    "can't connect, hold the BOOT button while clicking Update.",
                    show_ports=True, show_button=True)
                self.update_btn.configure(text="Try again")
            return
        self.update_btn.configure(text="Update firmware")

        if port:
            if not port.writable:
                self._set_status(
                    "warn", f"Found {port.device}, but you don't have permission to use it",
                    "Add yourself to the dialout group, then log out and back in:\n"
                    f"    sudo usermod -aG dialout {os.environ.get('USER', '$USER')}",
                    show_ports=True)
                return
            chip = f" ({port.description})" if port.description else ""
            self._set_status(
                "ok", f"ESP32 ready on {port.device}{chip}",
                f"Click Update to install v{self.version} (rev{self.rev}). "
                "WiFi, token and relay name on the device are kept.",
                show_ports=True, show_button=True)
            return

        bridges = [d for d in self.usb.values() if d.serial_chip]
        if bridges:
            self._set_status(
                "warn", f"{bridges[0].serial_chip} detected, but no serial port",
                "The cable carries data, but the kernel didn't create a /dev/ttyUSB "
                "port. The driver may not be loaded (try: sudo modprobe "
                "cp210x ch341 cdc_acm), or the port is still being set up.")
            return

        self._set_status(
            "wait", "Waiting for an ESP32…",
            "Plug the board in. USB is checked 4 times a second, so it shows up here "
            "immediately when the cable carries data.\nIf the board's light comes on "
            "but nothing appears under USB activity, that cable is power-only.")

    # ── Flashing ────────────────────────────────────────────────────────────
    def _start_flash(self):
        port = self._selected_port()
        if not port or self.flashing:
            return
        self.flashing = True
        self.result = None
        self.progress["value"] = 0
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.configure(state="disabled")
        self._log_activity(f"Updating firmware on {port.device}…")
        threading.Thread(target=self._flash_worker, args=(port.device,), daemon=True).start()

    def _flash_worker(self, port: str):
        files = _relay.firmware_files()
        names = [Path(f).name for _, f in files]
        sizes = [Path(f).stat().st_size for _, f in files]
        total = sum(sizes) or 1
        file_idx = 0

        def on_line(line: str):
            nonlocal file_idx
            self.events.put(("output", line))
            # esptool announces each file ("Writing 'x.bin' at 0x1000..."), which
            # also puts the bar back to the start when a failed attempt is retried.
            m = re.search(r"Writing '([^']+)' at", line)
            if m and Path(m.group(1)).name in names:
                file_idx = names.index(Path(m.group(1)).name)
            m = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
            if m:
                pct = float(m.group(1)) / 100
                done = sum(sizes[:file_idx]) + pct * sizes[file_idx]
                self.events.put(("progress", 100 * done / total))

        try:
            _relay.flash_firmware(
                port,
                print_fn=lambda msg: self.events.put(("output", msg)),
                output_fn=on_line,
            )
        except subprocess.CalledProcessError as e:
            self.events.put(("done", (port, f"esptool exited with status {e.returncode}")))
        except Exception as e:
            self.events.put(("done", (port, str(e))))
        else:
            self.events.put(("done", (port, None)))


def run() -> None:
    root = tk.Tk()
    FlashWindow(root)
    root.mainloop()


if __name__ == "__main__":
    run()
