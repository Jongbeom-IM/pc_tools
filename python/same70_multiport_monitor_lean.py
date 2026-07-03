#!/usr/bin/env python3
"""Lean SAME70 multi-port monitor.

Keeps the core workflow from the original tool:
- connect/disconnect per port
- send test commands
- send sample waveform packets once or continuously
- minimal log view and status display
"""

from __future__ import annotations

import threading
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Dict, List, Optional

import serial
import serial.tools.list_ports

from cmd_gen import CommandGenerator, DataSegment, WaveformType


@dataclass
class PortState:
    port_name: str = ""
    baudrate: int = 115200
    serial_port: Optional[serial.Serial] = None
    connected: bool = False
    sample_running: bool = False
    sequence: int = 0
    worker: Optional[threading.Thread] = None


class LeanMultiPortMonitor:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("SAME70 Lean Multi-Port Monitor")
        self.root.geometry("1100x760")
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self.port_count = 6
        self.states: List[PortState] = [PortState() for _ in range(self.port_count)]
        self.widgets: Dict[int, Dict[str, tk.Widget]] = {}
        self.log_filter_var = tk.StringVar(value="All")
        self.command_lists: Dict[int, Dict[str, object]] = {}

        self.build_ui()
        self.refresh_ports()

    def build_ui(self) -> None:
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True)

        ports_tab = ttk.Frame(notebook, padding=10)
        notebook.add(ports_tab, text="Ports")

        controls = ttk.Frame(ports_tab)
        controls.pack(fill="x", pady=(0, 8))
        ttk.Label(controls, text="Log filter:").pack(side="left")
        ttk.Combobox(
            controls,
            textvariable=self.log_filter_var,
            values=["All"] + [f"Port {i + 1}" for i in range(self.port_count)],
            state="readonly",
            width=12,
        ).pack(side="left", padx=6)
        ttk.Button(controls, text="Refresh Ports", command=self.refresh_ports).pack(side="left", padx=6)
        ttk.Button(controls, text="Clear Log", command=self.clear_log).pack(side="left", padx=6)

        self.log = scrolledtext.ScrolledText(ports_tab, height=12, font=("Consolas", 9))
        self.log.pack(fill="both", expand=False, pady=(0, 8))
        self.log.tag_configure("info", foreground="#555555")
        self.log.tag_configure("tx", foreground="#0b5ed7")
        self.log.tag_configure("rx", foreground="#198754")
        self.log.tag_configure("error", foreground="#dc3545")
        self.log.tag_configure("warn", foreground="#fd7e14")

        self.port_frame = ttk.Frame(ports_tab)
        self.port_frame.pack(fill="both", expand=True)

        for port_id in range(self.port_count):
            self._build_port_row(self.port_frame, port_id)

        self.root.after(100, self._poll_logs)

    def _build_port_row(self, parent: tk.Widget, port_id: int) -> None:
        row = ttk.LabelFrame(parent, text=f"Port {port_id + 1}", padding=8)
        row.pack(fill="x", pady=4)
        row.columnconfigure(7, weight=1)

        widgets: Dict[str, tk.Widget] = {}

        ttk.Label(row, text="COM").grid(row=0, column=0, sticky="w")
        widgets["port_var"] = tk.StringVar()
        widgets["port_combo"] = ttk.Combobox(row, textvariable=widgets["port_var"], width=14, state="readonly")
        widgets["port_combo"].grid(row=0, column=1, padx=4, sticky="w")

        ttk.Label(row, text="Baud").grid(row=0, column=2, sticky="w")
        widgets["baud_var"] = tk.StringVar(value="115200")
        widgets["baud_combo"] = ttk.Combobox(
            row,
            textvariable=widgets["baud_var"],
            values=["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"],
            width=10,
            state="readonly",
        )
        widgets["baud_combo"].grid(row=0, column=3, padx=4, sticky="w")

        widgets["connect_btn"] = ttk.Button(row, text="Connect", command=lambda p=port_id: self.toggle_connection(p))
        widgets["connect_btn"].grid(row=0, column=4, padx=4)

        widgets["status_lbl"] = ttk.Label(row, text="Disconnected", foreground="red")
        widgets["status_lbl"].grid(row=0, column=5, padx=4, sticky="w")

        ttk.Label(row, text="Cmd").grid(row=1, column=0, sticky="w", pady=(6, 0))
        widgets["cmd_var"] = tk.StringVar(value=f"TEST_P{port_id + 1}")
        widgets["cmd_entry"] = ttk.Entry(row, textvariable=widgets["cmd_var"], width=18)
        widgets["cmd_entry"].grid(row=1, column=1, padx=4, sticky="w", pady=(6, 0))
        widgets["cmd_entry"].bind("<Return>", lambda e, p=port_id: self.send_test_packet(p))

        widgets["send_btn"] = ttk.Button(row, text="Send", command=lambda p=port_id: self.send_test_packet(p))
        widgets["send_btn"].grid(row=1, column=2, padx=4, pady=(6, 0))

        widgets["load_btn"] = ttk.Button(row, text="Load List", command=lambda p=port_id: self.load_commands(p))
        widgets["load_btn"].grid(row=1, column=3, padx=4, pady=(6, 0))

        widgets["auto_var"] = tk.BooleanVar(value=False)
        widgets["auto_cb"] = ttk.Checkbutton(row, text="Auto", variable=widgets["auto_var"], command=lambda p=port_id: self.toggle_sample_loop(p))
        widgets["auto_cb"].grid(row=1, column=4, padx=4, pady=(6, 0))

        ttk.Label(row, text="Wave").grid(row=1, column=5, sticky="e", pady=(6, 0))
        widgets["wave_var"] = tk.StringVar(value="SINE")
        widgets["wave_combo"] = ttk.Combobox(
            row,
            textvariable=widgets["wave_var"],
            values=["SINE", "TRIANGLE", "SAWTOOTH", "SQUARE"],
            width=11,
            state="readonly",
        )
        widgets["wave_combo"].grid(row=1, column=6, padx=4, pady=(6, 0), sticky="w")

        ttk.Label(row, text="Samples").grid(row=1, column=7, sticky="e", pady=(6, 0))
        widgets["samples_var"] = tk.StringVar(value="512")
        ttk.Combobox(
            row,
            textvariable=widgets["samples_var"],
            values=["128", "256", "512", "1024"],
            width=8,
            state="readonly",
        ).grid(row=1, column=8, padx=4, pady=(6, 0), sticky="w")

        ttk.Label(row, text="Pkt").grid(row=1, column=9, sticky="e", pady=(6, 0))
        widgets["size_var"] = tk.StringVar(value="256")
        ttk.Combobox(
            row,
            textvariable=widgets["size_var"],
            values=["64", "128", "256", "512"],
            width=8,
            state="readonly",
        ).grid(row=1, column=10, padx=4, pady=(6, 0), sticky="w")

        widgets["sample_btn"] = ttk.Button(row, text="Start Sample", command=lambda p=port_id: self.toggle_sample_packets(p))
        widgets["sample_btn"].grid(row=1, column=11, padx=(10, 4), pady=(6, 0))

        widgets["single_btn"] = ttk.Button(row, text="1 Packet", command=lambda p=port_id: self.send_single_sample_packet(p))
        widgets["single_btn"].grid(row=1, column=12, padx=4, pady=(6, 0))

        widgets["count_lbl"] = ttk.Label(row, text="TX: 0")
        widgets["count_lbl"].grid(row=0, column=6, padx=8, sticky="w")

        self.widgets[port_id] = widgets

    def refresh_ports(self) -> None:
        ports = [port.device for port in serial.tools.list_ports.comports()]
        for port_id, widgets in self.widgets.items():
            current = widgets["port_var"].get()
            widgets["port_combo"]["values"] = ports
            if current not in ports:
                widgets["port_var"].set(ports[0] if ports else "")
        self._log("Ports refreshed", "info")

    def toggle_connection(self, port_id: int) -> None:
        state = self.states[port_id]
        widgets = self.widgets[port_id]

        if state.connected:
            self.disconnect(port_id)
            return

        port_name = widgets["port_var"].get()
        if not port_name:
            messagebox.showwarning("Port", f"Port {port_id + 1}: select a COM port first")
            return

        try:
            baudrate = int(widgets["baud_var"].get())
            state.serial_port = serial.Serial(port=port_name, baudrate=baudrate, timeout=1.0, bytesize=8, parity="N", stopbits=1)
            state.port_name = port_name
            state.baudrate = baudrate
            state.connected = True
            state.sample_running = False
            widgets["connect_btn"].configure(text="Disconnect")
            widgets["status_lbl"].configure(text=f"Connected @ {baudrate}", foreground="green")
            self._log(f"Port {port_id + 1}: connected to {port_name} @ {baudrate}", "info")
        except Exception as exc:
            self._log(f"Port {port_id + 1}: connect failed - {exc}", "error")
            messagebox.showerror("Connect failed", str(exc))

    def disconnect(self, port_id: int) -> None:
        state = self.states[port_id]
        widgets = self.widgets[port_id]

        state.sample_running = False
        if state.serial_port and state.serial_port.is_open:
            try:
                state.serial_port.close()
            except Exception:
                pass
        state.serial_port = None
        state.connected = False
        widgets["connect_btn"].configure(text="Connect")
        widgets["status_lbl"].configure(text="Disconnected", foreground="red")
        widgets["sample_btn"].configure(text="Start Sample")
        widgets["auto_var"].set(False)
        self._log(f"Port {port_id + 1}: disconnected", "info")

    def send_test_packet(self, port_id: int) -> None:
        state = self.states[port_id]
        widgets = self.widgets[port_id]
        if not state.connected or not state.serial_port:
            messagebox.showwarning("Port", f"Port {port_id + 1} is not connected")
            return

        text = widgets["cmd_var"].get().strip()
        if not text:
            return

        try:
            state.serial_port.write((text + "\n").encode("utf-8"))
            state.serial_port.flush()
            state.sequence += 1
            widgets["count_lbl"].configure(text=f"TX: {state.sequence}")
            self._log(f"Port {port_id + 1}: TX {text}", "tx")
        except Exception as exc:
            self._log(f"Port {port_id + 1}: TX error - {exc}", "error")

    def load_commands(self, port_id: int) -> None:
        path = filedialog.askopenfilename(title=f"Load commands for Port {port_id + 1}", filetypes=[("Text files", "*.txt"), ("All files", "*.*")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                commands = [line.strip() for line in handle if line.strip()]
            if not commands:
                messagebox.showwarning("Load", "The file is empty")
                return
            self.command_lists[port_id] = {"commands": commands, "index": 0}
            self.widgets[port_id]["cmd_var"].set(commands[0])
            self._log(f"Port {port_id + 1}: loaded {len(commands)} commands from {path.split('/')[-1]}", "info")
        except Exception as exc:
            self._log(f"Port {port_id + 1}: load failed - {exc}", "error")

    def toggle_sample_packets(self, port_id: int) -> None:
        state = self.states[port_id]
        widgets = self.widgets[port_id]

        if not state.connected:
            messagebox.showwarning("Port", f"Port {port_id + 1} is not connected")
            widgets["auto_var"].set(False)
            return

        if state.sample_running:
            state.sample_running = False
            widgets["sample_btn"].configure(text="Start Sample")
            self._log(f"Port {port_id + 1}: sample loop stopped", "info")
            return

        state.sample_running = True
        widgets["sample_btn"].configure(text="Stop Sample")
        worker = threading.Thread(target=self._sample_loop, args=(port_id,), daemon=True)
        state.worker = worker
        worker.start()

    def send_single_sample_packet(self, port_id: int) -> None:
        state = self.states[port_id]
        if not state.connected:
            messagebox.showwarning("Port", f"Port {port_id + 1} is not connected")
            return
        self._send_sample_packet(port_id, limit=1)

    def _sample_loop(self, port_id: int) -> None:
        while self.states[port_id].sample_running and self.states[port_id].connected:
            self._send_sample_packet(port_id, limit=None)
            time.sleep(1.0)

    def _send_sample_packet(self, port_id: int, limit: Optional[int]) -> None:
        state = self.states[port_id]
        widgets = self.widgets[port_id]
        if not state.connected or not state.serial_port:
            return

        try:
            waveform_map = {
                "SINE": WaveformType.SINE,
                "TRIANGLE": WaveformType.TRIANGLE,
                "SAWTOOTH": WaveformType.SAWTOOTH,
                "SQUARE": WaveformType.SQUARE,
            }
            waveform = waveform_map.get(widgets["wave_var"].get(), WaveformType.SINE)
            num_samples = int(widgets["samples_var"].get())
            max_packet_size = int(widgets["size_var"].get())

            data = DataSegment(waveform_type=waveform, num_samples=num_samples)
            generator = CommandGenerator(version=0, app_process_id=port_id)
            packets = generator.generate_packet(data, max_packet_size=max_packet_size)
            if limit is not None:
                packets = packets[:max(0, limit)]

            total = 0
            for packet in packets:
                state.serial_port.write(packet)
                state.serial_port.flush()
                total += len(packet)
                self._log(f"Port {port_id + 1}: sample TX {len(packet)} bytes", "tx")

            if packets:
                self._log(f"Port {port_id + 1}: sent {len(packets)} packet(s), {total} bytes", "info")
            else:
                self._log(f"Port {port_id + 1}: no packet generated", "warn")
        except Exception as exc:
            self._log(f"Port {port_id + 1}: sample TX error - {exc}", "error")

    def _poll_logs(self) -> None:
        self.root.after(100, self._poll_logs)

    def _log(self, message: str, tag: str = "info") -> None:
        if self.log_filter_var.get() != "All" and self.log_filter_var.get() not in message:
            return
        stamp = time.strftime("%H:%M:%S")
        self.log.insert(tk.END, f"[{stamp}] {message}\n", tag)
        self.log.see(tk.END)

    def clear_log(self) -> None:
        self.log.delete("1.0", tk.END)

    def close(self) -> None:
        for index in range(self.port_count):
            try:
                self.disconnect(index)
            except Exception:
                pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    LeanMultiPortMonitor().run()
