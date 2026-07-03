#!/usr/bin/env python3
"""
SAME70-XPLD Multi-Port Visual Monitor
======================================

GUI-based tool for visualizing UART data from multiple slave ports via Master device.

Features:
- Master device connection for receiving data from 6 slave ports
- Real-time waveform visualization in 2x3 grid layout
- Automatic data parsing and port identification from packet headers
- Per-port data monitoring with independent graphs

Packet Structure (from Master):
- Header byte 0: 0x30 (fixed)
- Header byte 1: 0x00~0x05 (slave port ID)
- Header bytes 2-3: Seg Flags / Sequence Count / MsgID
- Header bytes 4-5: Packet Length
- Data: Variable length payload
- CRC: 2 bytes at end

Author: Jongbeom-IM
Date: 2025-11-17
"""

import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog
import serial
import serial.tools.list_ports
import threading
import time
import queue
from datetime import datetime
from typing import Optional, Dict
from dataclasses import dataclass, field
from collections import deque
import numpy as np
from concurrent.futures import ThreadPoolExecutor
import matplotlib
matplotlib.use('TkAgg')
matplotlib.rcParams['path.simplify'] = True
matplotlib.rcParams['path.simplify_threshold'] = 1.0
matplotlib.rcParams['agg.path.chunksize'] = 10000
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure


class ToolTip:
    """Simple tooltip widget."""
    def __init__(self, widget, text=''):
        self.widget, self.text, self.tipwindow = widget, text, None
        widget.bind("<Enter>", lambda e: self.show())
        widget.bind("<Leave>", lambda e: self.hide())
        
    def show(self):
        if self.tipwindow or not self.text: return
        x, y, _, cy = self.widget.bbox("insert")
        self.tipwindow = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{x + self.widget.winfo_rootx() + 25}+{y + cy + self.widget.winfo_rooty() + 25}")
        tk.Label(tw, text=self.text, background="#ffffe0", relief=tk.SOLID, borderwidth=1,
                font=("tahoma", 8)).pack(ipadx=1)
        
    def hide(self):
        if self.tipwindow: self.tipwindow.destroy()
        self.tipwindow = None


@dataclass
class PacketFormatConfig:
    """User-configurable packet format definition."""
    # Header configuration
    use_start_marker: bool = True
    start_marker_bytes: bytes = b'\xFF'  # Start marker pattern (FF)
    start_marker_length: int = 1
    
    # Port ID configuration
    use_port_id: bool = True
    port_id_offset: int = 1  # Byte offset from packet start
    port_id_length: int = 1  # Number of bytes for port ID
    port_id_byte_order: str = "big"  # big or little for multi-byte channel IDs
    port_id_mask: int = 0xFF  # Mask to extract port ID
    port_id_base: int = 1  # Subtract this from port ID to get 0-based index
    
    # Sequence/Message ID configuration
    use_seq_msg_id: bool = False
    seq_msg_id_offset: int = 2
    seq_msg_id_length: int = 2
    
    # Length field configuration
    use_length_field: bool = False  # Default: no length field (fixed size)
    length_offset: int = 4  # Byte offset for length field
    length_field_size: int = 2  # 1 or 2 bytes
    length_byte_order: str = "big"  # big or little endianness
    length_includes_header: bool = False  # Does length include header?
    length_adjustment: int = 1  # Add this to length value (e.g., +1 for "length-1" format)
    
    # Fixed payload size (when length field disabled)
    fixed_payload_size: int = 1  # Default 1 byte payload
    
    # CRC configuration
    use_crc: bool = False
    crc_length: int = 2  # CRC size in bytes
    
    # Payload start offset from packet start (formerly header size)
    payload_offset: int = 2
    # Backward compatibility field used by existing UI text/presets.
    header_size: int = 2
    
    def get_total_packet_size(self, length_value: int = None) -> int:
        """Calculate total packet size from length field value."""
        if self.use_length_field and length_value is not None:
            payload_size = length_value + self.length_adjustment
        else:
            payload_size = self.fixed_payload_size
        header_bytes = max(self.payload_offset, self.header_size)
        total = header_bytes + payload_size
        if self.use_crc:
            total += self.crc_length
        return total


@dataclass
class PortData:
    """Data container for each slave port."""
    port_id: int
    waveform_buffer: deque = field(default_factory=lambda: deque(maxlen=2000))
    packet_count: int = 0
    last_update_time: float = 0.0
    is_active: bool = False
    
    def __post_init__(self):
        if not isinstance(self.waveform_buffer, deque):
            self.waveform_buffer = deque(maxlen=2000)


# Channel ID to name mapping
CHANNEL_NAMES = {
    0: "USART0",
    1: "USART2",
    2: "UART0",
    3: "UART1",
    4: "UART2",
    5: "UART3",
    6: "UART4",
}


class MasterDataReceiver:
    """Handles data reception from Master device and parsing for each slave port."""
    
    def __init__(self, num_ports: int = 7):  # 7 channels: usart0, usart2, uart0-4
        self.serial_port: Optional[serial.Serial] = None
        self.is_connected = False
        self.rx_thread: Optional[threading.Thread] = None
        self.running = False
        
        # Packet format configuration
        self.packet_config = PacketFormatConfig()
        # Optional explicit raw-channel-ID -> port-index mapping.
        # If empty, parser falls back to mask/base conversion.
        self.channel_id_map: Dict[int, int] = {}
        
        # Per-port data containers (7 channels)
        self.num_ports = num_ports
        self.port_data: Dict[int, PortData] = {
            i: PortData(i) for i in range(num_ports)
        }
        
        # Receive buffer for packet reassembly
        self.rx_buffer = bytearray()
        
        # Queues for thread-safe data transfer
        self.log_queue = queue.Queue()
        self.data_queue = queue.Queue()  # (port_id, data_bytes) tuples
        self.raw_rx_queue = queue.Queue()  # Raw received bytes for logging
        
        self.debug_mode = False
        
        # Statistics
        self.total_bytes_received = 0
        self.total_packets_parsed = 0
        
        # Packet logging for CSV export
        self.packet_log_enabled = False
        self.packet_log = []  # List of (timestamp, port_id, packet_num, header_hex, payload_hex, payload_len)
        
    def connect(self, port: str, baudrate: int) -> bool:
        """Connect to Master device."""
        try:
            self.serial_port = serial.Serial(
                port=port,
                baudrate=baudrate,
                timeout=1.0,
                bytesize=8,
                parity='N',
                stopbits=1
            )
            
            self.is_connected = True
            self.running = True
            
            # Start receive thread
            self.rx_thread = threading.Thread(target=self._rx_worker, daemon=True)
            self.rx_thread.start()
            
            self.log_queue.put((time.time(), f"Master connected to {port} at {baudrate} baud", "info"))
            return True
            
        except Exception as e:
            self.log_queue.put((time.time(), f"Master connection failed: {e}", "error"))
            return False
    
    def disconnect(self):
        """Disconnect from Master device."""
        self.running = False
        self.is_connected = False
        
        if self.rx_thread and self.rx_thread.is_alive():
            self.rx_thread.join(timeout=2.0)
        
        if self.serial_port and self.serial_port.is_open:
            self.serial_port.close()
        
        self.log_queue.put((time.time(), "Master disconnected", "info"))
    
    def _rx_worker(self):
        """Background thread for receiving data from Master."""
        while self.running and self.is_connected and self.serial_port:
            try:
                if self.serial_port.in_waiting > 0:
                    raw_data = self.serial_port.read(self.serial_port.in_waiting)
                    
                    # Log raw received data
                    self.total_bytes_received += len(raw_data)
                    self.raw_rx_queue.put((time.time(), raw_data, "rx_raw"))
                    
                    self.rx_buffer.extend(raw_data)
                    self._process_rx_buffer()
                
                time.sleep(0.005)  # 5ms polling interval
            except Exception as e:
                self.log_queue.put((time.time(), f"RX Error: {e}", "error"))
                break
    
    def send_data(self, data: bytes) -> bool:
        """Send data to Master device."""
        if not self.is_connected or not self.serial_port:
            return False
        
        try:
            self.serial_port.write(data)
            self.serial_port.flush()
            # Log transmitted data
            self.log_queue.put((time.time(), data, "tx_raw"))
            return True
        except Exception as e:
            self.log_queue.put((time.time(), f"TX Error: {e}", "error"))
            return False
    
    def _find_packet_start(self, buffer, start_pos=0) -> int:
        """Find packet start marker in buffer."""
        cfg = self.packet_config
        if not cfg.use_start_marker:
            return start_pos if start_pos < len(buffer) else -1
        
        marker = cfg.start_marker_bytes
        for i in range(start_pos, len(buffer) - len(marker) + 1):
            if buffer[i:i+len(marker)] == marker:
                if cfg.use_port_id:
                    raw_port_id = self._extract_raw_port_id(buffer, i)
                    if raw_port_id is None:
                        return -1
                    port_id = self._map_raw_port_id(raw_port_id)
                    if not (0 <= port_id < self.num_ports): continue
                return i
        return -1

    def _read_uint(self, buffer, offset: int, size: int, byte_order: str) -> Optional[int]:
        """Read an unsigned integer from a byte buffer."""
        if size <= 0:
            return None
        end = offset + size
        if offset < 0 or end > len(buffer):
            return None
        data = bytes(buffer[offset:end])
        if byte_order not in ("big", "little"):
            byte_order = "big"
        return int.from_bytes(data, byteorder=byte_order, signed=False)
    
    def _parse_packet_length(self, buffer, start_idx) -> Optional[int]:
        """Parse packet length from header. Returns total packet size or None."""
        cfg = self.packet_config
        if not cfg.use_length_field:
            header_bytes = max(cfg.payload_offset, cfg.header_size)
            return header_bytes + cfg.fixed_payload_size + (cfg.crc_length if cfg.use_crc else 0)
        
        pos = start_idx + cfg.length_offset
        length_value = self._read_uint(buffer, pos, cfg.length_field_size, cfg.length_byte_order)
        if length_value is None:
            return None
        
        return cfg.get_total_packet_size(length_value)

    def _extract_raw_port_id(self, buffer, start_idx) -> Optional[int]:
        """Extract raw channel ID value from configured field."""
        cfg = self.packet_config
        if not cfg.use_port_id:
            return 0
        pos = start_idx + cfg.port_id_offset
        return self._read_uint(buffer, pos, cfg.port_id_length, cfg.port_id_byte_order)

    def _map_raw_port_id(self, raw_port_id: int) -> int:
        """Map raw channel ID to graph/channel index."""
        cfg = self.packet_config
        if self.channel_id_map:
            return self.channel_id_map.get(raw_port_id, -1)
        return (raw_port_id & cfg.port_id_mask) - cfg.port_id_base
    
    def _extract_port_id(self, buffer, start_idx) -> int:
        """Extract slave port ID from packet header."""
        raw_port_id = self._extract_raw_port_id(buffer, start_idx)
        if raw_port_id is None:
            return -1
        return self._map_raw_port_id(raw_port_id)
    
    def _process_rx_buffer(self):
        """Process RX buffer and extract complete packets."""
        cfg = self.packet_config
        
        while True:
            start_idx = self._find_packet_start(self.rx_buffer)
            
            if start_idx == -1:
                # No valid packet start found
                if len(self.rx_buffer) > 4096:
                    if self.debug_mode:
                        self.log_queue.put((time.time(), 
                            f"[DEBUG] Buffer overflow, clearing {len(self.rx_buffer)} bytes", "warning"))
                    self.rx_buffer.clear()
                break
            
            # Remove garbage before packet start
            if start_idx > 0:
                if self.debug_mode:
                    discarded = self.rx_buffer[:start_idx]
                    hex_str = ' '.join([f'{b:02X}' for b in discarded[:20]])
                    self.log_queue.put((time.time(), 
                        f"[DEBUG] Discarded {start_idx} bytes: {hex_str}...", "warning"))
                self.rx_buffer = self.rx_buffer[start_idx:]
            
            # Parse packet length
            expected_length = self._parse_packet_length(self.rx_buffer, 0)
            
            if expected_length is None:
                break  # Wait for more header bytes
            
            if len(self.rx_buffer) < expected_length:
                break  # Wait for complete packet
            
            # Extract complete packet
            complete_packet = self.rx_buffer[:expected_length]
            self.rx_buffer = self.rx_buffer[expected_length:]
            
            # Parse port ID and data
            raw_port_id = self._extract_raw_port_id(complete_packet, 0)
            port_id = self._extract_port_id(complete_packet, 0)
            
            if 0 <= port_id < self.num_ports:
                # Extract payload data based on config
                # Header is skipped, CRC (if any) is trimmed from end
                payload_start = max(cfg.payload_offset, cfg.header_size)
                crc_trim = cfg.crc_length if cfg.use_crc else 0
                payload_end = expected_length - crc_trim
                if payload_end < payload_start:
                    if self.debug_mode:
                        self.log_queue.put((time.time(),
                            f"[DEBUG] Invalid payload bounds: start={payload_start}, end={payload_end}", "warning"))
                    continue
                payload = complete_packet[payload_start:payload_end]
                
                # Queue data for main thread processing (only actual data bytes)
                self.data_queue.put((port_id, payload))
                
                # Update port statistics
                self.port_data[port_id].packet_count += 1
                self.port_data[port_id].last_update_time = time.time()
                self.port_data[port_id].is_active = True
                self.total_packets_parsed += 1
                
                # Get channel name
                channel_name = CHANNEL_NAMES.get(port_id, f"CH{port_id}")
                
                # Log parsed packet info with clear data extraction info
                header_hex = ' '.join([f'{b:02X}' for b in complete_packet[:payload_start]])
                data_hex = ' '.join([f'{b:02X}' for b in payload[:20]])
                payload_full_hex = ' '.join([f'{b:02X}' for b in payload])
                crc_hex = ' '.join([f'{b:02X}' for b in complete_packet[payload_end:]]) if crc_trim > 0 else ''
                
                # Record packet for CSV export if enabled
                if self.packet_log_enabled:
                    self.packet_log.append((
                        time.time(),                              # timestamp
                        port_id,                                  # port_id
                        channel_name,                             # channel_name
                        self.port_data[port_id].packet_count,     # packet_num
                        header_hex,                               # header_hex
                        payload_full_hex,                         # payload_hex
                        len(payload),                             # payload_len
                        crc_hex                                   # crc_hex
                    ))
                
                self.log_queue.put((time.time(), 
                    f"[{channel_name}] Pkt#{self.port_data[port_id].packet_count}: "
                    f"Hdr[{header_hex}] Data[{len(payload)}B] {'CRC[' + crc_hex + ']' if crc_trim > 0 else ''}", "rx"))
                
                if self.debug_mode:
                    self.log_queue.put((time.time(), 
                        f"[{channel_name}] Data: {data_hex}{'...' if len(payload) > 20 else ''}", "rx"))
            else:
                if self.debug_mode:
                    self.log_queue.put((time.time(), 
                        f"[DEBUG] Invalid port mapping: raw_id={raw_port_id}, mapped={port_id}", "warning"))


class MultiPortVisualMonitor:
    """Main GUI application with 2x3 visual monitoring grid."""
    
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("SAME70-XPLD Multi-Port Visual Monitor")
        self.root.geometry("1400x900")
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)
        
        # Master data receiver (7 channels)
        self.master_receiver = MasterDataReceiver(num_ports=7)
        
        # Color scheme for each channel (7 channels)
        self.port_colors = [
            '#1f77b4',  # CH0 USART0: Blue
            '#ff7f0e',  # CH1 USART2: Orange
            '#2ca02c',  # CH2 UART0: Green
            '#d62728',  # CH3 UART1: Red
            '#9467bd',  # CH4 UART2: Purple
            '#8c564b',  # CH5 UART3: Brown
            '#e377c2',  # CH6 UART4: Pink
        ]
        
        # Plot lines for animation
        self.plot_lines = {}
        
        # Graph to Channel mapping (graph_idx -> channel_id)
        # Default: Graph 0->CH0, Graph 1->CH1, etc.
        self.graph_channel_mapping = {i: i for i in range(6)}
        self.graph_channel_vars = {}  # StringVar for each graph's channel selector
        self.graph_channel_combos = {}  # Combobox widget for each graph selector
        self.graph_xlimit_vars = {}
        self.graph_ylimit_vars = {}
        self.graph_axis_limits = {
            i: {"x": 2000, "y": 256} for i in range(6)
        }
        self.available_channels = ["None"]
        self.channel_label_to_id = {}

        # ASCII mode line buffer (accumulates until \r\n)
        self.ascii_line_buffer = bytearray()

        # Performance optimization variables
        self.last_display_mode = None  # Track display mode changes
        self.last_ylims = {}  # Track y-axis limits per graph
        self.update_counter = 0  # For throttling updates
        self.max_display_points = 2000  # Max points to display (downsampling) - lower = faster
        self.needs_full_redraw = True  # Flag for full canvas redraw
        self.backgrounds = {}  # Cached backgrounds for blitting
        self.last_data_hash = {}  # Track data changes to skip unnecessary updates
        self.status_update_counter = 0  # Throttle status bar updates

        # Multi-threaded data processing
        self.executor = ThreadPoolExecutor(max_workers=4)
        self.precomputed_data = {}  # {graph_idx: (x_data, y_data, y_min, y_max)}
        self.data_lock = threading.Lock()
        self.processing_active = True
        self.data_processor_thread = threading.Thread(target=self._data_processor_worker, daemon=True)
        self.data_processor_thread.start()

        # GUI setup
        self.setup_gui()
        self.start_data_update_timer()
        
        # Setup port auto-detection
        self.refresh_com_ports()
        self.setup_auto_port_detection()
    
    def setup_gui(self):
        """Setup the main GUI interface."""
        # Create main notebook
        main_notebook = ttk.Notebook(self.root, padding="5")
        main_notebook.pack(fill=tk.BOTH, expand=True)
        
        # Visual Monitoring Tab (Main tab with 2x3 graphs)
        self.setup_visual_monitoring_tab(main_notebook)
        
        # Connection Configuration Tab
        self.setup_connection_tab(main_notebook)
        
        # Packet Format Configuration Tab
        self.setup_packet_format_tab(main_notebook)
        
        # Log Tab
        self.setup_log_tab(main_notebook)
    
    def setup_visual_monitoring_tab(self, parent):
        """Setup visual monitoring tab with 2x3 grid of graphs."""
        visual_frame = ttk.Frame(parent, padding="5")
        parent.add(visual_frame, text="📊 Visual Monitoring")
        
        # Top control bar
        control_frame = ttk.Frame(visual_frame)
        control_frame.pack(fill=tk.X, pady=(0, 5))
        
        # Connection status
        self.master_status_label = ttk.Label(control_frame, text="● Master: Disconnected", 
                                              foreground="red", font=("Arial", 10, "bold"))
        self.master_status_label.pack(side=tk.LEFT, padx=10)
        
        # Clear graphs button
        ttk.Button(control_frame, text="🗑️ Clear Graphs", 
                  command=self.clear_all_graphs).pack(side=tk.LEFT, padx=5)
        
        # Pause/Resume button
        self.is_paused = False
        self.pause_btn = ttk.Button(control_frame, text="⏸️ Pause", 
                                    command=self.toggle_pause)
        self.pause_btn.pack(side=tk.LEFT, padx=5)
        
        # Display mode selection
        ttk.Label(control_frame, text="Display Mode:").pack(side=tk.LEFT, padx=(20, 5))
        self.display_mode_var = tk.StringVar(value="waveform")
        display_mode_combo = ttk.Combobox(control_frame, textvariable=self.display_mode_var,
                                          values=["waveform", "bar", "scatter"], width=10, state="readonly")
        display_mode_combo.pack(side=tk.LEFT)
        
        # X-axis scale control (buffer size)
        ttk.Label(control_frame, text="X Scale:").pack(side=tk.LEFT, padx=(20, 5))
        self.buffer_size_var = tk.StringVar(value="2000")
        buffer_combo = ttk.Combobox(control_frame, textvariable=self.buffer_size_var,
                        values=["256", "512", "1024", "2000", "2048", "4096", "8192", "16384", "32768"], width=8)
        buffer_combo.pack(side=tk.LEFT)
        buffer_combo.bind("<<ComboboxSelected>>", self.on_buffer_size_change)
        buffer_combo.bind("<Return>", self.on_buffer_size_change)
        
        # Y-axis scale control
        ttk.Label(control_frame, text="Y Scale:").pack(side=tk.LEFT, padx=(10, 5))
        self.y_scale_var = tk.StringVar(value="256")
        y_scale_combo = ttk.Combobox(control_frame, textvariable=self.y_scale_var,
                                     values=["128", "256", "512", "1024", "4096", "65536"], width=8)
        y_scale_combo.pack(side=tk.LEFT)
        y_scale_combo.bind("<<ComboboxSelected>>", self.on_y_scale_change)
        y_scale_combo.bind("<Return>", self.on_y_scale_change)
        
        # Channel selector bar (2x3 grid matching graphs)
        channel_selector_frame = ttk.Frame(visual_frame)
        channel_selector_frame.pack(fill=tk.X, pady=(0, 2))
        
        # Create 2x3 channel selectors
        for row in range(2):
            row_frame = ttk.Frame(channel_selector_frame)
            row_frame.pack(fill=tk.X)
            for col in range(3):
                graph_idx = row * 3 + col
                cell_frame = ttk.Frame(row_frame)
                cell_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)
                
                ttk.Label(cell_frame, text=f"Graph {graph_idx}:", font=("Arial", 8)).pack(side=tk.LEFT)
                
                ch_var = tk.StringVar(value="None")
                self.graph_channel_vars[graph_idx] = ch_var
                
                ch_combo = ttk.Combobox(cell_frame, textvariable=ch_var,
                            values=self.available_channels, width=28, state="readonly")
                ch_combo.pack(side=tk.LEFT, padx=2)
                self.graph_channel_combos[graph_idx] = ch_combo
                ch_combo.bind("<<ComboboxSelected>>", lambda e, idx=graph_idx: self.on_channel_mapping_change(idx))

                axis_frame = ttk.Frame(cell_frame)
                axis_frame.pack(side=tk.LEFT, padx=(6, 0))

                ttk.Label(axis_frame, text="X", font=("Arial", 7)).pack(side=tk.LEFT)
                x_var = tk.StringVar(value=str(self.graph_axis_limits[graph_idx]["x"]))
                self.graph_xlimit_vars[graph_idx] = x_var
                x_entry = ttk.Entry(axis_frame, textvariable=x_var, width=6)
                x_entry.pack(side=tk.LEFT, padx=(1, 4))
                x_entry.bind("<Return>", lambda e, idx=graph_idx: self.on_graph_axis_limit_change(idx))
                x_entry.bind("<FocusOut>", lambda e, idx=graph_idx: self.on_graph_axis_limit_change(idx))

                ttk.Label(axis_frame, text="Y", font=("Arial", 7)).pack(side=tk.LEFT)
                y_var = tk.StringVar(value=str(self.graph_axis_limits[graph_idx]["y"]))
                self.graph_ylimit_vars[graph_idx] = y_var
                y_entry = ttk.Entry(axis_frame, textvariable=y_var, width=6)
                y_entry.pack(side=tk.LEFT, padx=(1, 0))
                y_entry.bind("<Return>", lambda e, idx=graph_idx: self.on_graph_axis_limit_change(idx))
                y_entry.bind("<FocusOut>", lambda e, idx=graph_idx: self.on_graph_axis_limit_change(idx))

            self.refresh_channel_selectors()
        
        # Create matplotlib figure with 2x3 subplot grid (optimized settings)
        self.fig = Figure(figsize=(12, 6), dpi=72)  # Lower DPI and smaller size for performance
        self.fig.set_facecolor('#f0f0f0')
        
        # Create 6 subplots (2 rows x 3 columns)
        self.axes = []
        for i in range(6):
            row = i // 3
            col = i % 3
            ax = self.fig.add_subplot(2, 3, i + 1)
            ch_id = self.graph_channel_mapping.get(i, i)
            ch_name = CHANNEL_NAMES.get(ch_id, f'CH{ch_id}')
            ax.set_title(f'Graph {i}: {ch_name}', fontsize=10, fontweight='bold', 
                        color=self.port_colors[ch_id % len(self.port_colors)])
            ax.set_xlabel('Sample Index', fontsize=8)
            ax.set_ylabel('Value', fontsize=8)
            ax.set_xlim(0, self.graph_axis_limits[i]["x"])
            ax.set_ylim(0, self.graph_axis_limits[i]["y"])
            ax.grid(True, alpha=0.3)
            ax.set_facecolor('#fafafa')
            
            # Initialize empty plot line with optimized settings
            line, = ax.plot([], [], color=self.port_colors[i % len(self.port_colors)], 
                           linewidth=1.0, alpha=0.9, animated=True)
            self.plot_lines[i] = line
            self.axes.append(ax)
        
        self.fig.tight_layout(pad=2.0)
        self.fig.canvas.mpl_connect('draw_event', self._on_draw)
        
        # Embed matplotlib figure in tkinter
        self.canvas = FigureCanvasTkAgg(self.fig, visual_frame)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        
        # Status bar at bottom showing per-port packet counts
        status_bar = ttk.Frame(visual_frame)
        status_bar.pack(fill=tk.X, pady=(5, 0))
        
        self.port_status_labels = {}
        for i in range(6):
            frame = ttk.Frame(status_bar, relief=tk.SUNKEN, padding=3)
            frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)
            
            label = ttk.Label(frame, text=f"Port {i}: 0 pkts", 
                            font=("Consolas", 9), foreground=self.port_colors[i])
            label.pack()
            self.port_status_labels[i] = label

    def _build_channel_selector_data(self):
        """Build selector labels from current channel names and explicit ID map."""
        labels = ["None"]
        label_to_id = {}

        inverse_id_map = {}
        for raw_id, ch_id in self.master_receiver.channel_id_map.items():
            if ch_id not in inverse_id_map:
                inverse_id_map[ch_id] = raw_id

        for ch_id in range(self.master_receiver.num_ports):
            ch_name = CHANNEL_NAMES.get(ch_id, f"CH{ch_id}")
            raw_id = inverse_id_map.get(ch_id)
            if raw_id is None:
                label = f"{ch_name} [CH{ch_id}]"
            else:
                label = f"{ch_name} [ID=0x{raw_id:02X}]"
            labels.append(label)
            label_to_id[label] = ch_id

        return labels, label_to_id

    def refresh_channel_selectors(self):
        """Refresh channel selector choices and keep current mappings when possible."""
        self.available_channels, self.channel_label_to_id = self._build_channel_selector_data()

        for graph_idx, ch_var in self.graph_channel_vars.items():
            combo = self.graph_channel_combos.get(graph_idx)
            if combo:
                combo.configure(values=self.available_channels)

            mapped_ch = self.graph_channel_mapping.get(graph_idx, -1)
            if mapped_ch < 0 or mapped_ch >= self.master_receiver.num_ports:
                self.graph_channel_mapping[graph_idx] = -1
                ch_var.set("None")
                continue

            mapped_label = None
            for label, ch_id in self.channel_label_to_id.items():
                if ch_id == mapped_ch:
                    mapped_label = label
                    break

            ch_var.set(mapped_label if mapped_label else "None")
    
    def setup_connection_tab(self, parent):
        """Setup connection configuration tab."""
        conn_frame = ttk.Frame(parent, padding="10")
        parent.add(conn_frame, text="🔌 Connection")
        
        # Master Device Configuration
        master_frame = ttk.LabelFrame(conn_frame, text="👑 Master Device Connection", padding="15")
        master_frame.pack(fill=tk.X, pady=10)
        
        # COM Port selection
        port_frame = ttk.Frame(master_frame)
        port_frame.pack(fill=tk.X, pady=5)
        
        ttk.Label(port_frame, text="COM Port:", width=12).pack(side=tk.LEFT)
        self.port_var = tk.StringVar()
        self.port_combo = ttk.Combobox(port_frame, textvariable=self.port_var, width=15)
        self.port_combo.pack(side=tk.LEFT, padx=5)
        
        ttk.Button(port_frame, text="🔄 Refresh", 
                  command=self.refresh_com_ports).pack(side=tk.LEFT, padx=5)
        
        # Baudrate selection
        baud_frame = ttk.Frame(master_frame)
        baud_frame.pack(fill=tk.X, pady=5)
        
        ttk.Label(baud_frame, text="Baudrate:", width=12).pack(side=tk.LEFT)
        self.baudrate_var = tk.StringVar(value="115200")
        baud_combo = ttk.Combobox(baud_frame, textvariable=self.baudrate_var, width=15,
                                  values=["9600", "19200", "38400", "57600", "115200", 
                                         "230400", "460800", "921600"])
        baud_combo.pack(side=tk.LEFT, padx=5)
        
        # Connect button
        btn_frame = ttk.Frame(master_frame)
        btn_frame.pack(fill=tk.X, pady=10)
        
        self.connect_btn = ttk.Button(btn_frame, text="🔌 Connect to Master", 
                                      command=self.toggle_connection)
        self.connect_btn.pack(side=tk.LEFT, padx=5)
        
        self.conn_status_label = ttk.Label(btn_frame, text="● Disconnected", 
                                           foreground="red", font=("Arial", 10))
        self.conn_status_label.pack(side=tk.LEFT, padx=10)
        
        # Debug mode
        debug_frame = ttk.Frame(master_frame)
        debug_frame.pack(fill=tk.X, pady=5)
        
        self.debug_var = tk.BooleanVar()
        debug_cb = ttk.Checkbutton(debug_frame, text="🐛 Debug Mode (Verbose Logging)",
                                   variable=self.debug_var, command=self.toggle_debug_mode)
        debug_cb.pack(side=tk.LEFT)
        
        # Information panel
        info_frame = ttk.LabelFrame(conn_frame, text="ℹ️ Packet Format Information", padding="10")
        info_frame.pack(fill=tk.BOTH, expand=True, pady=10)
        
        info_text = """
Data Flow: Master Device → PC (via UART)

Packet parser is fully configurable in the Packet Format tab:
    • Start marker: on/off, multi-byte value
    • Channel ID field: offset, size (1~4B), endianness, mask, base value
    • Length field: on/off, offset, size (1~4B), endianness, adjustment
    • Payload start: absolute byte offset
    • CRC/Checksum: on/off, trailing size

Use Presets for quick setup, then fine-tune offsets/field sizes
to match your exact binary protocol.
        """
        
        info_label = ttk.Label(info_frame, text=info_text, font=("Consolas", 9), 
                              justify=tk.LEFT)
        info_label.pack(fill=tk.BOTH, expand=True)
    
    def setup_packet_format_tab(self, parent):
        """Setup packet format configuration tab with full customization."""
        format_frame = ttk.Frame(parent, padding="10")
        parent.add(format_frame, text="📦 Packet Format")
        
        # Create scrollable canvas for all options
        canvas = tk.Canvas(format_frame)
        scrollbar = ttk.Scrollbar(format_frame, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas)
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Enable mousewheel scrolling
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
        canvas.bind_all("<MouseWheel>", _on_mousewheel)
        
        # Store format config variables
        self.format_vars = {}
        
        # ========== Channel Configuration ==========
        channel_frame = ttk.LabelFrame(scrollable_frame, text="📡 Channel Configuration", padding="10")
        channel_frame.pack(fill=tk.X, pady=5, padx=5)
        
        # Number of channels
        ttk.Label(channel_frame, text="Number of Channels:").grid(row=0, column=0, sticky="w", pady=2)
        self.format_vars['num_channels'] = tk.StringVar(value="7")
        ch_combo = ttk.Combobox(channel_frame, textvariable=self.format_vars['num_channels'],
                               values=["1", "2", "3", "4", "5", "6", "7", "8"], width=6, state="readonly")
        ch_combo.grid(row=0, column=1, sticky="w", padx=5)
        ToolTip(ch_combo, "Number of channels to monitor (each gets a graph)")
        
        # Channel names (editable)
        ttk.Label(channel_frame, text="Channel Names (comma-separated):").grid(row=1, column=0, sticky="w", pady=2)
        self.format_vars['channel_names'] = tk.StringVar(value="USART0,USART2,UART0,UART1,UART2,UART3,UART4")
        names_entry = ttk.Entry(channel_frame, textvariable=self.format_vars['channel_names'], width=50)
        names_entry.grid(row=1, column=1, sticky="w", padx=5)
        ToolTip(names_entry, "Comma-separated channel names for display")

        # Channel ID mapping (explicit raw ID per channel)
        ttk.Label(channel_frame, text="Channel Raw IDs (hex, comma-separated):").grid(row=2, column=0, sticky="w", pady=2)
        self.format_vars['channel_ids'] = tk.StringVar(value="01,02,03,04,05,06,07")
        ids_entry = ttk.Entry(channel_frame, textvariable=self.format_vars['channel_ids'], width=50)
        ids_entry.grid(row=2, column=1, sticky="w", padx=5)
        ToolTip(ids_entry, "Example: 01,02,03...  CH0->0x01, CH1->0x02. Empty means use mask/base rule.")
        
        # ========== Start Marker Configuration ==========
        marker_frame = ttk.LabelFrame(scrollable_frame, text="🏁 Start Marker", padding="10")
        marker_frame.pack(fill=tk.X, pady=5, padx=5)
        
        # Use start marker checkbox
        self.format_vars['use_start_marker'] = tk.BooleanVar(value=True)
        ttk.Checkbutton(marker_frame, text="Use Start Marker", 
                       variable=self.format_vars['use_start_marker'],
                       command=self.on_format_change).grid(row=0, column=0, sticky="w", pady=2)
        
        # Start marker value
        ttk.Label(marker_frame, text="Marker Bytes (hex):").grid(row=1, column=0, sticky="w", pady=2)
        self.format_vars['start_marker'] = tk.StringVar(value="FF")
        marker_entry = ttk.Entry(marker_frame, textvariable=self.format_vars['start_marker'], width=20)
        marker_entry.grid(row=1, column=1, sticky="w", padx=5)
        ToolTip(marker_entry, "Start marker in hex (e.g., FF or FF AA for multi-byte)")
        
        # ========== Channel/Port ID Configuration ==========
        port_frame = ttk.LabelFrame(scrollable_frame, text="🔢 Channel ID Field", padding="10")
        port_frame.pack(fill=tk.X, pady=5, padx=5)
        
        # Use port ID checkbox
        self.format_vars['use_port_id'] = tk.BooleanVar(value=True)
        ttk.Checkbutton(port_frame, text="Use Channel ID Field", 
                       variable=self.format_vars['use_port_id'],
                       command=self.on_format_change).grid(row=0, column=0, sticky="w", pady=2)
        
        # Port ID offset
        ttk.Label(port_frame, text="Offset (bytes from start):").grid(row=1, column=0, sticky="w", pady=2)
        self.format_vars['port_id_offset'] = tk.StringVar(value="1")
        ttk.Entry(port_frame, textvariable=self.format_vars['port_id_offset'], 
                 width=6).grid(row=1, column=1, sticky="w", padx=5)

        # Port ID length
        ttk.Label(port_frame, text="Field Size (bytes):").grid(row=2, column=0, sticky="w", pady=2)
        self.format_vars['port_id_length'] = tk.StringVar(value="1")
        ttk.Combobox(port_frame, textvariable=self.format_vars['port_id_length'],
                 values=["1", "2", "3", "4"], width=4, state="readonly").grid(row=2, column=1, sticky="w", padx=5)

        # Port ID byte order
        ttk.Label(port_frame, text="Byte Order:").grid(row=3, column=0, sticky="w", pady=2)
        self.format_vars['port_id_byte_order'] = tk.StringVar(value="big")
        ttk.Combobox(port_frame, textvariable=self.format_vars['port_id_byte_order'],
                 values=["big", "little"], width=8, state="readonly").grid(row=3, column=1, sticky="w", padx=5)
        
        # Port ID mask
        ttk.Label(port_frame, text="Mask (hex):").grid(row=4, column=0, sticky="w", pady=2)
        self.format_vars['port_id_mask'] = tk.StringVar(value="FF")
        mask_entry = ttk.Entry(port_frame, textvariable=self.format_vars['port_id_mask'], width=6)
        mask_entry.grid(row=4, column=1, sticky="w", padx=5)
        ToolTip(mask_entry, "Bit mask to extract channel ID (e.g., FF for full byte, 0F for lower 4 bits)")
        
        # Port ID base value (for conversion to 0-based index)
        ttk.Label(port_frame, text="ID Start Value:").grid(row=5, column=0, sticky="w", pady=2)
        self.format_vars['port_id_base'] = tk.StringVar(value="1")
        base_entry = ttk.Entry(port_frame, textvariable=self.format_vars['port_id_base'], width=6)
        base_entry.grid(row=5, column=1, sticky="w", padx=5)
        ToolTip(base_entry, "First channel ID value (e.g., 1 if channels are 1-7, 0 if channels are 0-6)")
        
        # ========== Sequence/Message ID Configuration ==========
        seq_frame = ttk.LabelFrame(scrollable_frame, text="📋 Sequence/Message ID (Optional)", padding="10")
        seq_frame.pack(fill=tk.X, pady=5, padx=5)
        
        # Use seq/msg ID checkbox
        self.format_vars['use_seq_msg_id'] = tk.BooleanVar(value=False)
        ttk.Checkbutton(seq_frame, text="Use Sequence/Message ID Field", 
                       variable=self.format_vars['use_seq_msg_id'],
                       command=self.on_format_change).grid(row=0, column=0, sticky="w", pady=2)
        
        # Seq/Msg ID offset
        ttk.Label(seq_frame, text="Offset (bytes):").grid(row=1, column=0, sticky="w", pady=2)
        self.format_vars['seq_msg_id_offset'] = tk.StringVar(value="2")
        ttk.Entry(seq_frame, textvariable=self.format_vars['seq_msg_id_offset'], 
                 width=6).grid(row=1, column=1, sticky="w", padx=5)
        
        # Length
        ttk.Label(seq_frame, text="Length (bytes):").grid(row=2, column=0, sticky="w", pady=2)
        self.format_vars['seq_msg_id_length'] = tk.StringVar(value="2")
        ttk.Entry(seq_frame, textvariable=self.format_vars['seq_msg_id_length'], 
                 width=6).grid(row=2, column=1, sticky="w", padx=5)
        
        # ========== Length Field Configuration ==========
        length_frame = ttk.LabelFrame(scrollable_frame, text="📏 Payload Length Field", padding="10")
        length_frame.pack(fill=tk.X, pady=5, padx=5)
        
        # Use length field checkbox
        self.format_vars['use_length_field'] = tk.BooleanVar(value=False)
        ttk.Checkbutton(length_frame, text="Use Length Field (uncheck for fixed-size packets)", 
                       variable=self.format_vars['use_length_field'],
                       command=self.on_format_change).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
        
        # Length offset
        ttk.Label(length_frame, text="Length Field Offset (bytes):").grid(row=1, column=0, sticky="w", pady=2)
        self.format_vars['length_offset'] = tk.StringVar(value="4")
        ttk.Entry(length_frame, textvariable=self.format_vars['length_offset'], 
                 width=6).grid(row=1, column=1, sticky="w", padx=5)
        
        # Length field size
        ttk.Label(length_frame, text="Length Field Size:").grid(row=2, column=0, sticky="w", pady=2)
        self.format_vars['length_field_size'] = tk.StringVar(value="2")
        size_combo = ttk.Combobox(length_frame, textvariable=self.format_vars['length_field_size'],
                                  values=["1", "2", "3", "4"], width=4, state="readonly")
        size_combo.grid(row=2, column=1, sticky="w", padx=5)
        
        # Length adjustment
        ttk.Label(length_frame, text="Length Value Adjustment:").grid(row=3, column=0, sticky="w", pady=2)
        self.format_vars['length_adjustment'] = tk.StringVar(value="1")
        adj_entry = ttk.Entry(length_frame, textvariable=self.format_vars['length_adjustment'], width=6)
        adj_entry.grid(row=3, column=1, sticky="w", padx=5)
        ToolTip(adj_entry, "Add to length value (e.g., +1 if packet stores 'length-1', 0 for exact length)")
        
        # Byte order
        ttk.Label(length_frame, text="Byte Order:").grid(row=4, column=0, sticky="w", pady=2)
        self.format_vars['length_byte_order'] = tk.StringVar(value="big")
        ttk.Combobox(length_frame, textvariable=self.format_vars['length_byte_order'],
                    values=["big", "little"], width=8, state="readonly").grid(row=4, column=1, sticky="w", padx=5)
        
        # Fixed payload size (when length field disabled)
        ttk.Label(length_frame, text="Fixed Payload Size (bytes):").grid(row=5, column=0, sticky="w", pady=2)
        self.format_vars['fixed_payload_size'] = tk.StringVar(value="1")
        fixed_entry = ttk.Entry(length_frame, textvariable=self.format_vars['fixed_payload_size'], width=6)
        fixed_entry.grid(row=5, column=1, sticky="w", padx=5)
        ToolTip(fixed_entry, "Used when 'Use Length Field' is unchecked")
        
        # ========== CRC Configuration ==========
        crc_frame = ttk.LabelFrame(scrollable_frame, text="🔐 CRC/Checksum", padding="10")
        crc_frame.pack(fill=tk.X, pady=5, padx=5)
        
        # Use CRC checkbox
        self.format_vars['use_crc'] = tk.BooleanVar(value=False)
        ttk.Checkbutton(crc_frame, text="Packet Has CRC/Checksum at End", 
                       variable=self.format_vars['use_crc'],
                       command=self.on_format_change).grid(row=0, column=0, sticky="w", pady=2)
        
        # CRC length
        ttk.Label(crc_frame, text="CRC Length (bytes):").grid(row=1, column=0, sticky="w", pady=2)
        self.format_vars['crc_length'] = tk.StringVar(value="2")
        ttk.Combobox(crc_frame, textvariable=self.format_vars['crc_length'],
                    values=["1", "2", "4"], width=4, state="readonly").grid(row=1, column=1, sticky="w", padx=5)
        
        # ========== Header Size ==========
        header_frame = ttk.LabelFrame(scrollable_frame, text="📐 Payload Start Offset", padding="10")
        header_frame.pack(fill=tk.X, pady=5, padx=5)
        
        ttk.Label(header_frame, text="Payload Offset (bytes from packet start):").grid(row=0, column=0, sticky="w", pady=2)
        self.format_vars['payload_offset'] = tk.StringVar(value="2")
        header_entry = ttk.Entry(header_frame, textvariable=self.format_vars['payload_offset'], width=6)
        header_entry.grid(row=0, column=1, sticky="w", padx=5)
        ToolTip(header_entry, "Absolute payload start offset from packet start (fully custom header layout)")
        
        # ========== Preset Configurations ==========
        preset_frame = ttk.LabelFrame(scrollable_frame, text="📋 Preset Configurations", padding="10")
        preset_frame.pack(fill=tk.X, pady=5, padx=5)
        
        ttk.Button(preset_frame, text="Simple: FF CH DATA", 
                  command=self.preset_simple).pack(side=tk.LEFT, padx=5)
        ttk.Button(preset_frame, text="CCSDS-like", 
                  command=self.preset_ccsds).pack(side=tk.LEFT, padx=5)
        ttk.Button(preset_frame, text="Fixed 64B Payload", 
                  command=self.preset_fixed64).pack(side=tk.LEFT, padx=5)
        
        # ========== Apply Buttons ==========
        btn_frame = ttk.Frame(scrollable_frame)
        btn_frame.pack(fill=tk.X, pady=10, padx=5)
        
        ttk.Button(btn_frame, text="✅ Apply Configuration", 
                  command=self.apply_packet_format).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text="🔄 Reset to Default", 
                  command=self.reset_packet_format).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text="🔃 Rebuild Graphs", 
                  command=self.rebuild_graphs).pack(side=tk.LEFT, padx=5)
        
        # Status label
        self.format_status_label = ttk.Label(btn_frame, text="", foreground="green")
        self.format_status_label.pack(side=tk.LEFT, padx=20)
        
        # ========== Packet Structure Preview ==========
        preview_frame = ttk.LabelFrame(scrollable_frame, text="👁️ Packet Structure Preview", padding="10")
        preview_frame.pack(fill=tk.X, pady=5, padx=5)
        
        self.packet_preview_text = tk.Text(preview_frame, height=12, font=("Consolas", 9), 
                                           state=tk.DISABLED, bg="#f5f5f5")
        self.packet_preview_text.pack(fill=tk.X)
        
        # ========== Example Packet Tester ==========
        test_frame = ttk.LabelFrame(scrollable_frame, text="🧪 Test Packet Parser", padding="10")
        test_frame.pack(fill=tk.X, pady=5, padx=5)
        
        ttk.Label(test_frame, text="Enter hex bytes:").grid(row=0, column=0, sticky="w", pady=2)
        self.format_vars['test_packet'] = tk.StringVar(value="FF 01 34")
        test_entry = ttk.Entry(test_frame, textvariable=self.format_vars['test_packet'], width=50)
        test_entry.grid(row=0, column=1, sticky="w", padx=5)
        
        ttk.Button(test_frame, text="Parse", command=self.test_parse_packet).grid(row=0, column=2, padx=5)
        
        self.test_result_label = ttk.Label(test_frame, text="", font=("Consolas", 9))
        self.test_result_label.grid(row=1, column=0, columnspan=3, sticky="w", pady=5)
        
        # Initial preview update
        self.update_packet_preview()
        
        # Pack scrollable elements
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
    
    def _apply_preset(self, config, name):
        """Apply a preset configuration."""
        for key, val in config.items():
            if key in self.format_vars:
                self.format_vars[key].set(val)
        self.update_packet_preview()
        self.format_status_label.configure(text=f"✓ Preset: {name}", foreground="blue")
    
    def preset_simple(self):
        self._apply_preset({
            'num_channels': "7", 'channel_names': "USART0,USART2,UART0,UART1,UART2,UART3,UART4",
            'channel_ids': "01,02,03,04,05,06,07",
            'use_start_marker': True, 'start_marker': "FF", 'use_port_id': True,
            'port_id_offset': "1", 'port_id_length': "1", 'port_id_byte_order': "big", 'port_id_mask': "FF", 'port_id_base': "1",
            'use_seq_msg_id': False, 'use_length_field': False, 'fixed_payload_size': "1",
            'use_crc': False, 'payload_offset': "2"
        }, "Simple FF CH DATA")
    
    def preset_ccsds(self):
        self._apply_preset({
            'num_channels': "6", 'channel_names': "Port0,Port1,Port2,Port3,Port4,Port5",
            'channel_ids': "00,01,02,03,04,05",
            'use_start_marker': True, 'start_marker': "30", 'use_port_id': True,
            'port_id_offset': "1", 'port_id_length': "1", 'port_id_byte_order': "big", 'port_id_mask': "0F", 'port_id_base': "0",
            'use_seq_msg_id': True, 'seq_msg_id_offset': "2", 'seq_msg_id_length': "2",
            'use_length_field': True, 'length_offset': "4", 'length_field_size': "2",
            'length_adjustment': "1", 'length_byte_order': "big", 'use_crc': True, 'crc_length': "2", 'payload_offset': "6"
        }, "CCSDS-like")
    
    def preset_fixed64(self):
        self._apply_preset({
            'num_channels': "4", 'channel_names': "CH0,CH1,CH2,CH3",
            'channel_ids': "00,01,02,03",
            'use_start_marker': True, 'start_marker': "AA", 'use_port_id': True,
            'port_id_offset': "1", 'port_id_length': "1", 'port_id_byte_order': "big", 'port_id_mask': "FF", 'port_id_base': "0",
            'use_seq_msg_id': False, 'use_length_field': False, 'fixed_payload_size': "64",
            'use_crc': False, 'payload_offset': "2"
        }, "Fixed 64B")

    def _parse_channel_id_mapping(self, mapping_text: str, num_channels: int) -> Dict[int, int]:
        """Parse channel ID mapping text into {raw_id: channel_index}."""
        mapping_text = mapping_text.strip()
        if not mapping_text:
            return {}

        tokens = [t.strip() for t in mapping_text.split(',') if t.strip()]
        mapping: Dict[int, int] = {}
        for ch_idx, token in enumerate(tokens[:num_channels]):
            raw_id = int(token, 16)
            mapping[raw_id] = ch_idx
        return mapping
    
    def test_parse_packet(self):
        """Test parsing a hex packet with current config."""
        try:
            hex_str = self.format_vars['test_packet'].get().replace(' ', '')
            test_bytes = bytes.fromhex(hex_str)
            
            cfg = self.master_receiver.packet_config

            expected_len = self.master_receiver._parse_packet_length(test_bytes, 0)
            if expected_len is None:
                raise ValueError("incomplete bytes for configured length field")

            total_len = min(expected_len, len(test_bytes))

            # Parse channel ID
            if cfg.use_port_id:
                raw_ch_id = self.master_receiver._extract_raw_port_id(test_bytes, 0)
                ch_id = self.master_receiver._extract_port_id(test_bytes, 0)
                channel_names = self.format_vars['channel_names'].get().split(',')
                ch_name = channel_names[ch_id].strip() if 0 <= ch_id < len(channel_names) else f"CH{ch_id}"
            else:
                raw_ch_id = 0
                ch_id = 0
                ch_name = "CH0"

            # Parse payload
            payload_start = max(cfg.payload_offset, cfg.header_size)
            payload_end = total_len - (cfg.crc_length if cfg.use_crc else 0)
            if payload_end < payload_start:
                raise ValueError(f"invalid payload bounds ({payload_start}>{payload_end})")
            payload = test_bytes[payload_start:payload_end]
            
            trunc_note = " (truncated input)" if len(test_bytes) < expected_len else ""
            raw_str = f"0x{raw_ch_id:X}" if raw_ch_id is not None else "None"
            result = f"✓ Channel: {ch_name} (Mapped={ch_id}, Raw={raw_str}) | Packet={expected_len}B{trunc_note} | Payload: {' '.join(f'{b:02X}' for b in payload)} ({len(payload)} bytes)"
            self.test_result_label.configure(text=result, foreground="green")
            
        except Exception as e:
            self.test_result_label.configure(text=f"✗ Error: {e}", foreground="red")
    
    def rebuild_graphs(self):
        """Rebuild graphs based on current channel configuration."""
        try:
            num_channels = int(self.format_vars['num_channels'].get())
            channel_names = [n.strip() for n in self.format_vars['channel_names'].get().split(',')]
            
            # Extend channel names if needed
            while len(channel_names) < num_channels:
                channel_names.append(f"CH{len(channel_names)}")
            
            # Update master receiver
            self.master_receiver.num_ports = num_channels
            for i in range(num_channels):
                if i not in self.master_receiver.port_data:
                    self.master_receiver.port_data[i] = PortData(i)
            
            # Update global channel names
            global CHANNEL_NAMES
            CHANNEL_NAMES = {i: channel_names[i] for i in range(num_channels)}

            # Ensure graph mapping indices remain valid after channel count change
            for graph_idx in list(self.graph_channel_mapping.keys()):
                mapped = self.graph_channel_mapping.get(graph_idx, -1)
                if mapped >= num_channels:
                    self.graph_channel_mapping[graph_idx] = -1
            
            # Clear and rebuild figure
            self.fig.clear()
            self.axes = []
            self.plot_lines = {}
            
            # Calculate grid layout
            if num_channels <= 3:
                rows, cols = 1, num_channels
            elif num_channels <= 6:
                rows, cols = 2, 3
            elif num_channels <= 8:
                rows, cols = 2, 4
            else:
                rows, cols = 3, 3
            
            # Extend colors if needed
            while len(self.port_colors) < num_channels:
                self.port_colors.append(f'#{hash(len(self.port_colors)) % 0xFFFFFF:06X}')
            
            # Create subplots
            for i in range(num_channels):
                ax = self.fig.add_subplot(rows, cols, i + 1)
                ch_name = channel_names[i] if i < len(channel_names) else f"CH{i}"
                ax.set_title(ch_name, fontsize=10, fontweight='bold', 
                            color=self.port_colors[i])
                ax.set_xlabel('Sample', fontsize=8)
                ax.set_ylabel('Value', fontsize=8)
                ax.set_xlim(0, int(self.buffer_size_var.get()))
                try:
                    ax.set_ylim(0, int(self.y_scale_var.get()))
                except:
                    ax.set_ylim(0, 256)
                ax.grid(True, alpha=0.3)
                ax.set_facecolor('#fafafa')
                
                line, = ax.plot([], [], color=self.port_colors[i], linewidth=1.0, alpha=0.9)
                self.plot_lines[i] = line
                self.axes.append(ax)
            
            self.fig.tight_layout(pad=2.0)
            self.canvas.draw()
            
            # Rebuild status bar
            for widget in list(self.port_status_labels.values()):
                widget.master.destroy()
            self.port_status_labels = {}
            
            # Find status bar frame (parent of old labels)
            status_bar = None
            for child in self.canvas.get_tk_widget().master.winfo_children():
                if isinstance(child, ttk.Frame):
                    status_bar = child
                    break
            
            if status_bar:
                for widget in status_bar.winfo_children():
                    widget.destroy()
                    
                for i in range(num_channels):
                    frame = ttk.Frame(status_bar, relief=tk.SUNKEN, padding=3)
                    frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)
                    ch_name = channel_names[i] if i < len(channel_names) else f"CH{i}"
                    label = ttk.Label(frame, text=f"{ch_name}: 0 pkts", 
                                    font=("Consolas", 9), foreground=self.port_colors[i])
                    label.pack()
                    self.port_status_labels[i] = label

            self.refresh_channel_selectors()
            
            self.format_status_label.configure(text=f"✓ Rebuilt {num_channels} graphs", foreground="green")
            self.log_message(f"Rebuilt graphs for {num_channels} channels", "info")
            
        except Exception as e:
            self.format_status_label.configure(text=f"✗ Error: {e}", foreground="red")
            self.log_message(f"Graph rebuild error: {e}", "error")
    
    def on_format_change(self):
        """Handle format configuration change."""
        self.update_packet_preview()
    
    def update_packet_preview(self):
        """Update the packet structure preview text."""
        try:
            fv = self.format_vars
            use_marker, use_port = fv['use_start_marker'].get(), fv['use_port_id'].get()
            use_seq, use_len, use_crc = fv['use_seq_msg_id'].get(), fv['use_length_field'].get(), fv['use_crc'].get()
            num_ch = int(fv['num_channels'].get())
            ch_names = fv['channel_names'].get().split(',')
            port_base = int(fv['port_id_base'].get())
            
            # Build field list
            fields = []
            if use_marker: fields.append(f"0x{fv['start_marker'].get()}")
            if use_port: fields.append("CH_ID")
            if use_seq: fields.append("SEQ/MSG")
            if use_len: fields.append("LENGTH")
            fields.append("PAYLOAD")
            if use_crc: fields.append("CRC")
            
            # Build box drawing
            def box_line(chars): return ''.join(f"{chars[0]}{'─' * (len(f) + 2)}" for f in fields[:-1]) + f"{chars[0]}{'─' * (len(fields[-1]) + 2)}{chars[1]}"
            preview = "═" * 60 + "\n                    PACKET STRUCTURE\n" + "═" * 60 + "\n\n"
            preview += "┌" + "┬".join("─" * (len(f) + 2) for f in fields) + "┐\n"
            preview += "│" + "│".join(f" {f} " for f in fields) + "│\n"
            preview += "└" + "┴".join("─" * (len(f) + 2) for f in fields) + "┘\n\n"
            
            # Summary
            preview += f"Channels: {num_ch} ({', '.join(n.strip() for n in ch_names[:num_ch])})\n"
            preview += f"Payload Offset: {fv['payload_offset'].get()}B, Payload: {'Variable' if use_len else fv['fixed_payload_size'].get() + 'B'}\n"
            if use_port:
                preview += (
                    f"CH_ID @ Byte[{fv['port_id_offset'].get()}..+{fv['port_id_length'].get()}] "
                    f"({fv['port_id_byte_order'].get()}): {port_base}~{port_base+num_ch-1} → CH0~CH{num_ch-1}\n"
                )
            channel_ids = fv['channel_ids'].get().strip()
            if channel_ids:
                preview += f"Explicit ID Map: {channel_ids} (CH0,CH1,...)\n"
            
            # Example
            ex = []
            if use_marker: ex.append(fv['start_marker'].get())
            if use_port: ex.append(f"{port_base:02X}")
            if use_seq: ex.extend(["00", "01"])
            if use_len: ex.extend(["00", "03"])
            ex.extend(["AA", "BB", "CC"])
            if use_crc: ex.extend(["XX"] * int(fv['crc_length'].get()))
            preview += f"\nExample: {' '.join(ex)}\n"
            
            self.packet_preview_text.configure(state=tk.NORMAL)
            self.packet_preview_text.delete('1.0', tk.END)
            self.packet_preview_text.insert('1.0', preview)
            self.packet_preview_text.configure(state=tk.DISABLED)
        except: pass
    
    def apply_packet_format(self):
        """Apply the packet format configuration."""
        try:
            cfg, fv = self.master_receiver.packet_config, self.format_vars

            cfg.use_start_marker = fv['use_start_marker'].get()
            marker_hex = fv['start_marker'].get().replace(' ', '')
            if cfg.use_start_marker and not marker_hex:
                raise ValueError("start marker is enabled but empty")
            cfg.start_marker_bytes = bytes.fromhex(marker_hex) if marker_hex else b''
            cfg.start_marker_length = len(cfg.start_marker_bytes)
            cfg.use_port_id = fv['use_port_id'].get()
            cfg.port_id_offset = int(fv['port_id_offset'].get())
            cfg.port_id_length = int(fv['port_id_length'].get())
            cfg.port_id_byte_order = fv['port_id_byte_order'].get()
            cfg.port_id_mask = int(fv['port_id_mask'].get(), 16)
            cfg.port_id_base = int(fv['port_id_base'].get())
            cfg.use_seq_msg_id = fv['use_seq_msg_id'].get()
            cfg.seq_msg_id_offset = int(fv['seq_msg_id_offset'].get())
            cfg.seq_msg_id_length = int(fv['seq_msg_id_length'].get())
            cfg.use_length_field = fv['use_length_field'].get()
            cfg.length_offset = int(fv['length_offset'].get())
            cfg.length_field_size = int(fv['length_field_size'].get())
            cfg.length_byte_order = fv['length_byte_order'].get()
            cfg.length_adjustment = int(fv['length_adjustment'].get())
            cfg.fixed_payload_size = int(fv['fixed_payload_size'].get())
            cfg.use_crc = fv['use_crc'].get()
            cfg.crc_length = int(fv['crc_length'].get())
            cfg.payload_offset = int(fv['payload_offset'].get())
            cfg.header_size = cfg.payload_offset

            if cfg.port_id_length < 1 or cfg.length_field_size < 1:
                raise ValueError("field size must be >= 1")

            num_channels = int(fv['num_channels'].get())
            self.master_receiver.num_ports = num_channels

            channel_names = [n.strip() for n in fv['channel_names'].get().split(',')]
            while len(channel_names) < num_channels:
                channel_names.append(f"CH{len(channel_names)}")
            global CHANNEL_NAMES
            CHANNEL_NAMES = {i: channel_names[i] for i in range(num_channels)}

            self.master_receiver.channel_id_map = self._parse_channel_id_mapping(
                fv['channel_ids'].get(),
                num_channels,
            )

            # Immediately reflect Packet Format channel settings in Visual Monitor.
            self.rebuild_graphs()
            
            self.format_status_label.configure(text="✓ Configuration applied!", foreground="green")
            map_mode = "explicit ID map" if self.master_receiver.channel_id_map else "mask/base"
            self.log_message(f"Packet format configuration updated ({map_mode}, visual sync complete)", "info")
            self.root.after(3000, lambda: self.format_status_label.configure(text=""))
        except Exception as e:
            self.format_status_label.configure(text=f"✗ Error: {e}", foreground="red")
            self.log_message(f"Packet format error: {e}", "error")
    
    def reset_packet_format(self):
        """Reset packet format to default (simple FF CH DATA)."""
        self.preset_simple()
        self.apply_packet_format()
        self.format_status_label.configure(text="✓ Reset to default!", foreground="blue")
        self.root.after(3000, lambda: self.format_status_label.configure(text=""))
    
    def setup_log_tab(self, parent):
        """Setup communication log tab."""
        log_frame = ttk.Frame(parent, padding="10")
        parent.add(log_frame, text="📝 Log")
        
        # Control bar
        control_frame = ttk.Frame(log_frame)
        control_frame.pack(fill=tk.X, pady=(0, 5))
        
        ttk.Button(control_frame, text="🗑️ Clear Log", 
                  command=self.clear_log).pack(side=tk.LEFT, padx=5)
        ttk.Button(control_frame, text="💾 Save Log", 
                  command=self.save_log).pack(side=tk.LEFT, padx=5)
        
        # CSV logging controls
        ttk.Separator(control_frame, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=10)
        
        self.csv_log_var = tk.BooleanVar(value=False)
        self.csv_log_cb = ttk.Checkbutton(control_frame, text="📊 Record Packets", 
                                          variable=self.csv_log_var, 
                                          command=self.toggle_packet_logging)
        self.csv_log_cb.pack(side=tk.LEFT, padx=5)
        
        self.csv_count_label = ttk.Label(control_frame, text="(0 pkts)", foreground="gray")
        self.csv_count_label.pack(side=tk.LEFT)
        
        ttk.Button(control_frame, text="📥 Save CSV", 
                  command=self.save_packet_csv).pack(side=tk.LEFT, padx=5)
        ttk.Button(control_frame, text="🗑️ Clear CSV", 
                  command=self.clear_packet_log).pack(side=tk.LEFT, padx=5)
        
        # Separator
        ttk.Separator(control_frame, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=10)
        
        # Show raw data option
        self.show_raw_data_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(control_frame, text="Show Raw Data", 
                       variable=self.show_raw_data_var).pack(side=tk.LEFT, padx=5)
        
        # Show parsed packets option
        self.show_parsed_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(control_frame, text="Show Parsed Packets", 
                       variable=self.show_parsed_var).pack(side=tk.LEFT, padx=5)
        
        # Log auto-scroll option
        self.auto_scroll_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(control_frame, text="Auto-scroll", 
                       variable=self.auto_scroll_var).pack(side=tk.LEFT, padx=10)
        
        # Hex display format
        ttk.Label(control_frame, text="Hex Format:").pack(side=tk.LEFT, padx=(10, 5))
        self.hex_format_var = tk.StringVar(value="grouped")
        hex_combo = ttk.Combobox(control_frame, textvariable=self.hex_format_var,
                                 values=["grouped", "continuous", "ascii"], width=10, state="readonly")
        hex_combo.pack(side=tk.LEFT)
        
        # Statistics frame
        stats_frame = ttk.Frame(log_frame)
        stats_frame.pack(fill=tk.X, pady=(0, 5))
        
        self.rx_stats_label = ttk.Label(stats_frame, text="RX: 0 bytes | 0 packets", 
                                        font=("Consolas", 9), foreground="green")
        self.rx_stats_label.pack(side=tk.LEFT, padx=10)
        
        self.tx_stats_label = ttk.Label(stats_frame, text="TX: 0 bytes", 
                                        font=("Consolas", 9), foreground="blue")
        self.tx_stats_label.pack(side=tk.LEFT, padx=10)
        
        # Log text display
        self.log_text = scrolledtext.ScrolledText(log_frame, height=30, 
                                                  font=("Consolas", 9))
        self.log_text.pack(fill=tk.BOTH, expand=True)
        
        # Configure text tags for colored output
        self.log_text.tag_configure("tx", foreground="blue")
        self.log_text.tag_configure("tx_raw", foreground="#0066cc", background="#f0f8ff")
        self.log_text.tag_configure("rx", foreground="green")
        self.log_text.tag_configure("rx_raw", foreground="#006600", background="#f0fff0")
        self.log_text.tag_configure("error", foreground="red")
        self.log_text.tag_configure("warning", foreground="orange")
        self.log_text.tag_configure("info", foreground="gray")
    
    def setup_auto_port_detection(self):
        """Setup automatic port detection."""
        self.last_known_ports = set()
        self.monitor_ports()
    
    def monitor_ports(self):
        """Monitor for USB device changes."""
        try:
            current_ports = set(port.device for port in serial.tools.list_ports.comports())
            
            if current_ports != self.last_known_ports:
                added = current_ports - self.last_known_ports
                removed = self.last_known_ports - current_ports
                
                if added or removed:
                    for port in added:
                        self.log_message(f"➕ USB device detected: {port}", "info")
                    for port in removed:
                        self.log_message(f"➖ USB device removed: {port}", "info")
                    
                    self.refresh_com_ports()
                
                self.last_known_ports = current_ports
                
        except Exception:
            pass
        
        self.root.after(2000, self.monitor_ports)
    
    def refresh_com_ports(self):
        """Refresh available COM ports."""
        try:
            ports = [port.device for port in serial.tools.list_ports.comports()]
            self.port_combo['values'] = ports
            
            if ports and not self.port_var.get():
                self.port_var.set(ports[0])
                
        except Exception as e:
            self.log_message(f"Error refreshing ports: {e}", "error")
    
    def toggle_connection(self):
        """Toggle Master device connection."""
        if not self.master_receiver.is_connected:
            port = self.port_var.get()
            baudrate = int(self.baudrate_var.get())
            
            if not port:
                messagebox.showwarning("No Port", "Please select a COM port.")
                return
            
            if self.master_receiver.connect(port, baudrate):
                self.connect_btn.configure(text="🔌 Disconnect")
                self.conn_status_label.configure(text="● Connected", foreground="green")
                self.master_status_label.configure(text="● Master: Connected", foreground="green")
            else:
                messagebox.showerror("Connection Error", "Failed to connect to Master device.")
        else:
            self.master_receiver.disconnect()
            self.connect_btn.configure(text="🔌 Connect to Master")
            self.conn_status_label.configure(text="● Disconnected", foreground="red")
            self.master_status_label.configure(text="● Master: Disconnected", foreground="red")
    
    def toggle_debug_mode(self):
        """Toggle debug mode."""
        self.master_receiver.debug_mode = self.debug_var.get()
        status = "enabled" if self.debug_var.get() else "disabled"
        self.log_message(f"🐛 Debug mode {status}", "info")
    
    def toggle_pause(self):
        """Toggle graph update pause."""
        self.is_paused = not self.is_paused
        if self.is_paused:
            self.pause_btn.configure(text="▶️ Resume")
        else:
            self.pause_btn.configure(text="⏸️ Pause")
    
    def clear_all_graphs(self):
        """Clear all graph data."""
        for port_id in self.master_receiver.port_data:
            self.master_receiver.port_data[port_id].waveform_buffer.clear()
            self.master_receiver.port_data[port_id].packet_count = 0
            if port_id in self.plot_lines:
                self.plot_lines[port_id].set_data([], [])
        
        self.last_ylims.clear()
        self.needs_full_redraw = True
        self.canvas.draw()
        self.log_message("All graphs cleared", "info")
    
    def on_buffer_size_change(self, event=None):
        """Handle buffer size (X-axis scale) change."""
        try:
            new_size = int(self.buffer_size_var.get())
            if new_size < 16:
                new_size = 16
            elif new_size > 100000:
                new_size = 100000
            
            for graph_idx in self.graph_axis_limits:
                self.graph_axis_limits[graph_idx]["x"] = new_size
                if graph_idx in self.graph_xlimit_vars:
                    self.graph_xlimit_vars[graph_idx].set(str(new_size))

            for port_id in self.master_receiver.port_data:
                old_data = list(self.master_receiver.port_data[port_id].waveform_buffer)
                self.master_receiver.port_data[port_id].waveform_buffer = deque(old_data, maxlen=new_size)
            
            # Update x-axis limits
            for graph_idx, ax in enumerate(self.axes):
                ax.set_xlim(0, new_size)
                if graph_idx in self.graph_xlimit_vars:
                    self.graph_xlimit_vars[graph_idx].set(str(new_size))
            
            self.needs_full_redraw = True
            self.canvas.draw()
            self.log_message(f"X-axis scale changed to {new_size} for all graphs", "info")
        except ValueError:
            self.log_message("Invalid X scale value", "error")
    
    def on_y_scale_change(self, event=None):
        """Handle Y-axis scale change."""
        try:
            new_y_max = max(1, min(1000000, int(self.y_scale_var.get())))
            for graph_idx in self.graph_axis_limits:
                self.graph_axis_limits[graph_idx]["y"] = new_y_max
                if graph_idx in self.graph_ylimit_vars:
                    self.graph_ylimit_vars[graph_idx].set(str(new_y_max))
                if graph_idx < len(self.axes):
                    self.axes[graph_idx].set_ylim(0, new_y_max)
            self.last_ylims.clear()
            self.needs_full_redraw = True
            self.canvas.draw()
            self.log_message(f"Y-axis scale changed to {new_y_max} for all graphs", "info")
        except ValueError:
            self.log_message("Invalid Y scale value", "error")

    def on_graph_axis_limit_change(self, graph_idx):
        """Update X/Y limits for a single graph."""
        try:
            x_limit = max(16, min(100000, int(self.graph_xlimit_vars[graph_idx].get())))
            y_limit = max(1, min(1000000, int(self.graph_ylimit_vars[graph_idx].get())))

            self.graph_axis_limits[graph_idx]["x"] = x_limit
            self.graph_axis_limits[graph_idx]["y"] = y_limit

            if graph_idx < len(self.axes):
                self.axes[graph_idx].set_xlim(0, x_limit)
                self.axes[graph_idx].set_ylim(0, y_limit)

            # Keep enough history so every graph can display its requested window.
            required_window = max(limit["x"] for limit in self.graph_axis_limits.values())
            for port_id in self.master_receiver.port_data:
                current = list(self.master_receiver.port_data[port_id].waveform_buffer)
                self.master_receiver.port_data[port_id].waveform_buffer = deque(current, maxlen=required_window)

            self.needs_full_redraw = True
            self.canvas.draw_idle()
            self.log_message(f"Graph {graph_idx} axis changed to X={x_limit}, Y={y_limit}", "info")
        except ValueError:
            self.log_message(f"Invalid axis value for graph {graph_idx}", "error")
    
    def start_data_update_timer(self):
        """Start periodic data update timer."""
        def update_loop():
            self._process_queues()
            if not self.is_paused:
                self.update_graphs()
            # Update status bar every 5th cycle (1.25 sec)
            self.status_update_counter += 1
            if self.status_update_counter >= 5:
                self.update_status_bar()
                self.update_log_stats()
                self.status_update_counter = 0
            self.root.after(250, update_loop)  # 250ms = 4 FPS (much lighter)
        self.root.after(250, update_loop)
    
    def _process_queues(self):
        """Process all data queues (limited per cycle to prevent lag)."""
        # Raw RX data - limit to 20 per cycle
        count = 0
        while count < 20:
            try:
                ts, data, tag = self.master_receiver.raw_rx_queue.get_nowait()
                if self.show_raw_data_var.get(): self.log_raw_data(ts, data, tag)
                count += 1
            except queue.Empty: break
        
        # Log messages - limit to 10 per cycle
        count = 0
        while count < 10:
            try:
                ts, msg, tag = self.master_receiver.log_queue.get_nowait()
                if tag in ("rx", "tx") and not self.show_parsed_var.get(): continue
                if tag == "tx_raw":
                    if self.show_raw_data_var.get(): self.log_raw_data(ts, msg, tag)
                    count += 1
                    continue
                self.log_message(msg, tag)
                count += 1
            except queue.Empty: break
        
        # Visualization data - process all
        while True:
            try:
                port_id, payload = self.master_receiver.data_queue.get_nowait()
                self.master_receiver.port_data[port_id].waveform_buffer.extend(payload)
            except queue.Empty: break
    
    def log_raw_data(self, timestamp, raw_data: bytes, tag: str):
        """Log raw data in the selected format."""
        if not isinstance(raw_data, (bytes, bytearray)): return
        
        hex_format = self.hex_format_var.get()
        
        if hex_format == "ascii":
            self.ascii_line_buffer.extend(raw_data)
            lines_added = 0
            while 0x0A in self.ascii_line_buffer and lines_added < 5:
                try:
                    pos = self.ascii_line_buffer.index(0x0A)
                    # Output line (exclude 0x0A, also strip trailing 0x0D if present)
                    line_data = self.ascii_line_buffer[:pos]
                    if line_data and line_data[-1] == 0x0D:
                        line_data = line_data[:-1]
                    line = ''.join(chr(b) if 32 <= b <= 126 else f'[{b:02X}]' for b in line_data)
                    self.ascii_line_buffer = self.ascii_line_buffer[pos + 1:]
                    self.log_text.insert(tk.END, line + "\n", tag)
                    lines_added += 1
                except ValueError: break
            if lines_added > 0 and self.auto_scroll_var.get(): self.log_text.see(tk.END)
            if len(self.ascii_line_buffer) > 5000: self.ascii_line_buffer = self.ascii_line_buffer[-2000:]
        else:
            hex_str = ' '.join(f'{b:02X}' for b in raw_data) if hex_format == "grouped" else raw_data.hex().upper()
            time_str = datetime.fromtimestamp(timestamp).strftime("%H:%M:%S.%f")[:-3]
            self.log_text.insert(tk.END, f"[{time_str}] {'RX' if 'rx' in tag else 'TX'} ({len(raw_data)} bytes): {hex_str}\n", tag)
            if self.auto_scroll_var.get(): self.log_text.see(tk.END)
        
        # Clean up old logs less frequently
        line_count = int(self.log_text.index(tk.END).split('.')[0])
        if line_count > 2000: self.log_text.delete('1.0', f'{line_count - 1500}.0')
    
    def update_log_stats(self):
        """Update the log statistics labels."""
        self.rx_stats_label.configure(
            text=f"RX: {self.master_receiver.total_bytes_received:,} bytes | {self.master_receiver.total_packets_parsed:,} packets"
        )
        # Update CSV packet count
        csv_count = len(self.master_receiver.packet_log)
        self.csv_count_label.configure(text=f"({csv_count:,} pkts)")
    
    def on_channel_mapping_change(self, graph_idx):
        """Handle channel mapping change for a graph."""
        ch_str = self.graph_channel_vars[graph_idx].get()
        
        if ch_str == "None":
            self.graph_channel_mapping[graph_idx] = -1
            if graph_idx in self.plot_lines: self.plot_lines[graph_idx].set_data([], [])
            if graph_idx < len(self.axes):
                self.axes[graph_idx].set_title(f'Graph {graph_idx}: None', fontsize=10, fontweight='bold', color='gray')
        else:
            ch_id = self.channel_label_to_id.get(ch_str)
            if ch_id is None:
                # Backward compatibility for legacy values like CH0
                if ch_str.startswith("CH") and ch_str[2:].isdigit():
                    ch_id = int(ch_str[2:])
                else:
                    self.graph_channel_mapping[graph_idx] = -1
                    self.graph_channel_vars[graph_idx].set("None")
                    self.log_message(f"Invalid channel selection: {ch_str}", "warning")
                    return
            self.graph_channel_mapping[graph_idx] = ch_id
            if graph_idx < len(self.axes):
                ch_name, color = CHANNEL_NAMES.get(ch_id, f'CH{ch_id}'), self.port_colors[ch_id % len(self.port_colors)]
                self.axes[graph_idx].set_title(f'Graph {graph_idx}: {ch_name}', fontsize=10, fontweight='bold', color=color)
                if graph_idx in self.plot_lines: self.plot_lines[graph_idx].set_color(color)
        
        self.needs_full_redraw = True
        self.canvas.draw_idle()
        self.log_message(f"Graph {graph_idx} now monitoring {ch_str}", "info")
    
    def _on_draw(self, event):
        """Cache backgrounds on draw events for blitting."""
        if self.canvas and hasattr(self.canvas, 'copy_from_bbox'):
            self.backgrounds = {i: self.canvas.copy_from_bbox(ax.bbox) for i, ax in enumerate(self.axes)}
        self.needs_full_redraw = False
    
    def _downsample(self, data, max_points):
        """Downsample data using numpy for performance."""
        n = len(data)
        if n <= max_points: return np.arange(n), np.array(data)
        step = n // max_points
        indices = np.arange(0, n, step)
        return indices, np.array(data)[indices]
    
    def _process_single_channel(self, graph_idx, channel_id, display_mode):
        """Process a single channel's data (runs in thread pool)."""
        try:
            if channel_id < 0 or channel_id not in self.master_receiver.port_data:
                return None
            
            port_data = self.master_receiver.port_data[channel_id]
            buffer = port_data.waveform_buffer
            
            if len(buffer) == 0:
                return None
            
            # Pre-compute numpy arrays
            x_data, y_data = self._downsample(buffer, self.max_display_points)
            
            if display_mode == "bar":
                x_data = x_data[-50:]
                y_data = y_data[-50:]
            
            # Pre-compute y-axis limits
            y_min = float(y_data.min()) if len(y_data) > 0 else 0
            y_max = float(y_data.max()) if len(y_data) > 0 else 256
            
            return (graph_idx, x_data, y_data, y_min, y_max)
        except:
            return None
    
    def _data_processor_worker(self):
        """Background thread that continuously pre-processes graph data."""
        while self.processing_active:
            try:
                display_mode = self.display_mode_var.get() if hasattr(self, 'display_mode_var') else "waveform"
                
                # Submit all channels for parallel processing
                futures = []
                for graph_idx in range(6):
                    channel_id = self.graph_channel_mapping.get(graph_idx, graph_idx)
                    future = self.executor.submit(self._process_single_channel, graph_idx, channel_id, display_mode)
                    futures.append(future)
                
                # Collect results
                results = {}
                for future in futures:
                    result = future.result(timeout=0.2)
                    if result:
                        graph_idx, x_data, y_data, y_min, y_max = result
                        results[graph_idx] = (x_data, y_data, y_min, y_max)
                
                # Update pre-computed data atomically
                with self.data_lock:
                    self.precomputed_data = results
                
                time.sleep(0.2)  # Match UI refresh rate (250ms)
            except:
                time.sleep(0.2)
    
    def update_graphs(self):
        """Update all graphs with pre-computed data (fast main-thread operation)."""
        display_mode = self.display_mode_var.get()
        
        # Check if display mode changed
        if display_mode != self.last_display_mode:
            self.last_display_mode = display_mode
            self.needs_full_redraw = True
        
        # Full redraw if needed
        if self.needs_full_redraw or not self.backgrounds:
            self._update_styles(display_mode)
            self.canvas.draw()
            return
        
        # Get pre-computed data
        with self.data_lock:
            precomputed = dict(self.precomputed_data)
        
        if not precomputed:
            return
        
        graphs_to_update = []
        for graph_idx, data in precomputed.items():
            if graph_idx not in self.plot_lines:
                continue
            x_data, y_data, y_min, y_max = data

            x_limit = self.graph_axis_limits.get(graph_idx, {}).get("x", 2048)
            y_limit = self.graph_axis_limits.get(graph_idx, {}).get("y", 256)

            if len(y_data) > x_limit:
                y_data = y_data[-x_limit:]
                x_data = np.arange(len(y_data))
            else:
                x_data = np.arange(len(y_data))
            
            # Skip if no data change (check last point only - fast)
            data_hash = (len(y_data), y_data[-1] if len(y_data) > 0 else 0)
            if self.last_data_hash.get(graph_idx) == data_hash:
                continue
            self.last_data_hash[graph_idx] = data_hash
            
            self.plot_lines[graph_idx].set_data(x_data, y_data)
            if graph_idx < len(self.axes):
                self.axes[graph_idx].set_xlim(0, x_limit)
                self.axes[graph_idx].set_ylim(0, y_limit)
            
            graphs_to_update.append(graph_idx)
        
        if not graphs_to_update:
            return
        
        # Use blitting for fast updates (only changed graphs)
        if self.needs_full_redraw:
            self.canvas.draw()
        else:
            try:
                for graph_idx in graphs_to_update:
                    if graph_idx in self.backgrounds:
                        self.canvas.restore_region(self.backgrounds[graph_idx])
                        self.axes[graph_idx].draw_artist(self.plot_lines[graph_idx])
                        self.canvas.blit(self.axes[graph_idx].bbox)
            except:
                pass  # Skip failed blits silently
    
    def _update_styles(self, display_mode):
        """Update line styles based on display mode."""
        for line in self.plot_lines.values():
            if display_mode == "scatter":
                line.set_linestyle(''); line.set_marker('.'); line.set_markersize(2)
            else:
                line.set_linestyle('-'); line.set_marker('')
    
    def update_status_bar(self):
        """Update the status bar with packet counts."""
        for graph_idx in self.port_status_labels:
            ch_id = self.graph_channel_mapping.get(graph_idx, graph_idx)
            if ch_id < 0:
                self.port_status_labels[graph_idx].configure(text=f"Graph {graph_idx}: None", foreground="gray")
                continue
            if ch_id not in self.master_receiver.port_data: continue
            
            pd = self.master_receiver.port_data[ch_id]
            is_active = time.time() - pd.last_update_time < 2.0
            color = self.port_colors[ch_id % len(self.port_colors)] if is_active else "gray"
            self.port_status_labels[graph_idx].configure(
                text=f"{CHANNEL_NAMES.get(ch_id, f'CH{ch_id}')}: {pd.packet_count} pkts | {len(pd.waveform_buffer)}", foreground=color)
    
    def log_message(self, message: str, tag: str = "info"):
        """Add message to log."""
        self.log_text.insert(tk.END, f"[{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] {message}\n", tag)
        if self.auto_scroll_var.get(): self.log_text.see(tk.END)
        if int(self.log_text.index(tk.END).split('.')[0]) > 1000: self.log_text.delete('1.0', '100.0')
    
    def clear_log(self):
        self.log_text.delete('1.0', tk.END)
        self.ascii_line_buffer.clear()
    
    def save_log(self):
        """Save log to file."""
        filename = filedialog.asksaveasfilename(defaultextension=".txt",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")], title="Save Log")
        if not filename: return
        try:
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(f"SAME70-XPLD Monitor Log\n{'=' * 40}\nGenerated: {datetime.now()}\n\n")
                f.write("Port Statistics:\n" + "\n".join(
                    f"Port {i}: {self.master_receiver.port_data[i].packet_count} pkts" for i in range(6)) + "\n\nLog:\n")
                f.write(self.log_text.get('1.0', tk.END))
            messagebox.showinfo("Save Complete", f"Log saved to {filename}")
        except Exception as e:
            messagebox.showerror("Save Error", f"Failed to save: {e}")
    
    def toggle_packet_logging(self):
        """Toggle packet logging for CSV export."""
        self.master_receiver.packet_log_enabled = self.csv_log_var.get()
        if self.csv_log_var.get():
            self.csv_log_cb.configure(text="🔴 Recording...")
            self.log_message("Packet recording started", "info")
        else:
            self.csv_log_cb.configure(text="📊 Record Packets")
            self.log_message(f"Packet recording stopped ({len(self.master_receiver.packet_log)} packets)", "info")
    
    def clear_packet_log(self):
        """Clear recorded packets."""
        count = len(self.master_receiver.packet_log)
        self.master_receiver.packet_log.clear()
        self.csv_count_label.configure(text="(0 pkts)")
        self.log_message(f"Cleared {count} recorded packets", "info")
    
    def save_packet_csv(self):
        """Save recorded packets to CSV file."""
        if not self.master_receiver.packet_log:
            messagebox.showwarning("No Data", "No packets recorded. Enable 'Record Packets' first.")
            return
        
        filename = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
            title="Save Packet Log as CSV",
            initialfile=f"packet_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        )
        if not filename:
            return
        
        try:
            import csv
            with open(filename, 'w', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                
                # Write header
                writer.writerow([
                    "Timestamp",
                    "Time_Relative_ms",
                    "Port_ID",
                    "Channel",
                    "Packet_Num",
                    "Header_Hex",
                    "Payload_Hex",
                    "Payload_Length",
                    "CRC_Hex"
                ])
                
                # Get first timestamp for relative time calculation
                first_timestamp = self.master_receiver.packet_log[0][0] if self.master_receiver.packet_log else 0
                
                # Write data rows
                for entry in self.master_receiver.packet_log:
                    timestamp, port_id, channel_name, packet_num, header_hex, payload_hex, payload_len, crc_hex = entry
                    
                    # Format timestamp
                    time_str = datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
                    relative_time_ms = (timestamp - first_timestamp) * 1000
                    
                    writer.writerow([
                        time_str,
                        f"{relative_time_ms:.3f}",
                        port_id,
                        channel_name,
                        packet_num,
                        header_hex,
                        payload_hex,
                        payload_len,
                        crc_hex
                    ])
            
            self.log_message(f"Saved {len(self.master_receiver.packet_log)} packets to {filename}", "info")
            messagebox.showinfo("Save Complete", f"Saved {len(self.master_receiver.packet_log)} packets to:\n{filename}")
        
        except Exception as e:
            self.log_message(f"CSV save error: {e}", "error")
            messagebox.showerror("Save Error", f"Failed to save CSV: {e}")
    
    def on_closing(self):
        self.processing_active = False
        if hasattr(self, 'executor'): self.executor.shutdown(wait=False)
        if self.master_receiver.is_connected: self.master_receiver.disconnect()
        self.root.destroy()
    
    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    MultiPortVisualMonitor().run()
