#!/usr/bin/env python3
"""
SAME70-XPLD Multi-Port Real-time Communication Monitor
====================================================

GUI-based tool for monitoring UART communication with multiple SAME70-XPLD boards simultaneously.

Features:
- 6 independent COM port connections
- Individual real-time status monitoring for each port
- End-to-end latency measurement per port
- Packet loss rate calculation per port
- Visual indicators and charts for all ports
- Centralized logging capabilities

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
from datetime import datetime, timedelta
from typing import Optional, Dict, List
import json
from dataclasses import dataclass, asdict
from collections import deque
import matplotlib.pyplot as plt
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure

# cmd_gen 모듈에서 필요한 클래스들을 import
from cmd_gen import CommandGenerator, DataSegment, WaveformType

class ToolTip:
    """Simple tooltip widget for providing helpful hints."""
    
    def __init__(self, widget, text='widget info'):
        self.widget = widget
        self.text = text
        self.widget.bind("<Enter>", self.enter)
        self.widget.bind("<Leave>", self.leave)
        self.tipwindow = None
        
    def enter(self, event=None):
        self.show_tip()
        
    def leave(self, event=None):
        self.hide_tip()
        
    def show_tip(self):
        if self.tipwindow or not self.text:
            return
        x, y, cx, cy = self.widget.bbox("insert")
        x = x + self.widget.winfo_rootx() + 25
        y = y + cy + self.widget.winfo_rooty() + 25
        self.tipwindow = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry("+%d+%d" % (x, y))
        label = tk.Label(tw, text=self.text, justify=tk.LEFT,
                        background="#ffffe0", relief=tk.SOLID, borderwidth=1,
                        font=("tahoma", 8, "normal"))
        label.pack(ipadx=1)
        
    def hide_tip(self):
        tw = self.tipwindow
        self.tipwindow = None
        if tw:
            tw.destroy()

@dataclass
class CommunicationStats:
    """Communication statistics data structure."""
    packets_sent: int = 0
    packets_received: int = 0
    packets_lost: int = 0
    total_latency: float = 0.0
    min_latency: float = float('inf')
    max_latency: float = 0.0
    avg_latency: float = 0.0
    packet_loss_rate: float = 0.0
    
    def update_latency(self, latency: float):
        """Update latency statistics."""
        self.total_latency += latency
        self.min_latency = min(self.min_latency, latency)
        self.max_latency = max(self.max_latency, latency)
        if self.packets_received > 0:
            self.avg_latency = self.total_latency / self.packets_received
    
    def calculate_packet_loss(self):
        """Calculate packet loss rate."""
        if self.packets_sent > 0:
            self.packets_lost = self.packets_sent - self.packets_received
            self.packet_loss_rate = (self.packets_lost / self.packets_sent) * 100


@dataclass
class TxPacketFormatConfig:
    """TX Packet format configuration for custom packet transmission."""
    # Preset name
    preset_name: str = "CCSDS"
    
    # Marker bytes (e.g., "FF" or "FF AA")
    use_marker: bool = False
    marker_bytes: str = "FF"
    
    # Channel ID
    use_channel_id: bool = False
    channel_id_size: int = 1  # bytes
    channel_id_base: int = 1  # starting channel ID value for port 0
    
    # Length field
    use_length_field: bool = False
    length_field_size: int = 2  # bytes
    length_includes_header: bool = False  # length includes header itself
    
    # CRC
    use_crc: bool = True
    crc_type: str = "CRC16_CCITT"  # CRC16_CCITT, CRC8, CRC32, CHECKSUM
    
    # Use CCSDS header (when enabled, uses CommandGenerator)
    use_ccsds_header: bool = True
    
    # Payload options
    waveform_type: str = "SINE"
    num_samples: int = 512
    max_packet_size: int = 256
    
    def get_marker_bytes(self) -> bytes:
        """Convert marker string to bytes."""
        if not self.use_marker:
            return b''
        try:
            return bytes.fromhex(self.marker_bytes.replace(' ', ''))
        except ValueError:
            return b'\xFF'
    
    def calculate_crc(self, data: bytes) -> bytes:
        """Calculate CRC/checksum for the data."""
        if self.crc_type == "CRC16_CCITT":
            crc = 0xFFFF
            for byte in data:
                crc ^= (byte << 8)
                for _ in range(8):
                    if crc & 0x8000:
                        crc = (crc << 1) ^ 0x1021
                    else:
                        crc <<= 1
                    crc &= 0xFFFF
            return crc.to_bytes(2, 'big')
        elif self.crc_type == "CRC8":
            crc = 0x00
            for byte in data:
                crc ^= byte
                for _ in range(8):
                    if crc & 0x80:
                        crc = (crc << 1) ^ 0x07
                    else:
                        crc <<= 1
                    crc &= 0xFF
            return bytes([crc])
        elif self.crc_type == "CRC32":
            import binascii
            crc = binascii.crc32(data) & 0xFFFFFFFF
            return crc.to_bytes(4, 'big')
        elif self.crc_type == "CHECKSUM":
            checksum = sum(data) & 0xFF
            return bytes([checksum])
        return b''

@dataclass
class PendingPacket:
    """Pending packet for latency measurement."""
    sequence: int
    timestamp: float
    data: str

class PortManager:
    """Manages individual COM port communication."""
    
    def __init__(self, port_id: int):
        self.port_id = port_id
        self.serial_port: Optional[serial.Serial] = None
        self.is_connected = False
        self.rx_thread: Optional[threading.Thread] = None
        self.tx_thread: Optional[threading.Thread] = None
        self.running = False
        
        # Data queues
        self.rx_queue = queue.Queue()
        self.tx_queue = queue.Queue()
        self.log_queue = queue.Queue()
        
        # Statistics
        self.stats = CommunicationStats()
        self.pending_packets: Dict[int, PendingPacket] = {}
        self.sequence_counter = 0
        
        # Real-time data for charts
        self.latency_history = deque(maxlen=100)
        self.packet_loss_history = deque(maxlen=100)
        
        # Timeout management
        self.packet_timeout = 5.0  # 5 seconds timeout
        self.last_cleanup_time = time.time()
        
        # Command Generator for sample packets
        self.cmd_generator = CommandGenerator(version=1, app_process_id=port_id)
        self.sample_packet_running = False
        self.debug_mode = False  # Debug mode flag
        
        # Packet reassembly buffer
        self.rx_buffer = bytearray()
        # 패킷 시작 헤더는 30 0X (X = 0~5)
        
        # Store current baudrate for timing calculations
        self.current_baudrate = 115200
        
    @staticmethod
    def calculate_transmission_time(total_bytes: int, baudrate: int) -> float:
        """Calculate packet transmission time in seconds.
        
        Assumes 8N1 format: 10 bits per byte (1 start + 8 data + 1 stop).
        
        Args:
            total_bytes: Total number of bytes to transmit
            baudrate: Serial port baud rate
            
        Returns:
            Transmission time in seconds
        """
        bits_per_byte = 10  # 8N1 format: 1 start + 8 data + 1 stop
        total_bits = total_bytes * bits_per_byte
        return total_bits / baudrate
    
    @staticmethod
    def calculate_required_delay(user_interval: float, transmission_time: float) -> tuple:
        """Calculate the required delay to achieve desired packet interval.
        
        Args:
            user_interval: User-specified interval between packet starts (seconds)
            transmission_time: Time needed to transmit the packet (seconds)
            
        Returns:
            Tuple of (actual_delay, is_achievable, effective_interval)
            - actual_delay: The delay to use after transmission
            - is_achievable: Whether the desired interval is achievable
            - effective_interval: The actual interval that will be achieved
        """
        if user_interval <= transmission_time:
            # Cannot achieve desired interval - send as fast as possible
            return (0.001, False, transmission_time + 0.001)  # Minimal delay for thread safety
        else:
            actual_delay = user_interval - transmission_time
            return (actual_delay, True, user_interval)
        
    def _parse_packet_length(self, buffer, start_idx) -> Optional[int]:
        """Parse packet length from header.
        Header structure (6 bytes):
        Byte 0-1: Version/Type/SecHdr/APID
        Byte 2-3: SegFlags/SeqCount/MsgID
        Byte 4-5: Packet Length (data length - 1)
        Total packet size = 6 (header) + packet_length + 1 (data) + 2 (CRC)
        """
        if len(buffer) < start_idx + 6:
            return None  # Not enough data for header
        
        # Read packet length from bytes 4-5 (big-endian)
        packet_length = (buffer[start_idx + 4] << 8) | buffer[start_idx + 5]
        
        # Total packet size = header(6) + data(packet_length+1) + CRC(2)
        total_size = 6 + packet_length + 1 + 2
        
        return total_size
    
    def connect(self, port: str, baudrate: int) -> bool:
        """Connect to specified port."""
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
            self.current_baudrate = baudrate  # Store for timing calculations
            
            # Start communication threads
            self.rx_thread = threading.Thread(target=self._rx_worker, daemon=True)
            self.tx_thread = threading.Thread(target=self._tx_worker, daemon=True)
            self.rx_thread.start()
            self.tx_thread.start()
            
            return True
        except Exception as e:
            self.log_queue.put((time.time(), f"Port {self.port_id} connection failed: {e}", "error"))
            return False
    
    def disconnect(self):
        """Disconnect from port."""
        self.running = False
        self.is_connected = False
        
        if self.rx_thread and self.rx_thread.is_alive():
            self.rx_thread.join(timeout=2.0)
        if self.tx_thread and self.tx_thread.is_alive():
            self.tx_thread.join(timeout=2.0)
        
        if self.serial_port and self.serial_port.is_open:
            self.serial_port.close()
    
    def send_packet(self, data: str):
        """Send packet with sequence number."""
        if not self.is_connected:
            return
        
        packet = {
            'sequence': self.sequence_counter,
            'timestamp': time.time(),
            'data': f"{data}#{self.sequence_counter}"
        }
        
        self.tx_queue.put(packet)
        self.sequence_counter += 1
    
    def _rx_worker(self):
        """Background thread for receiving data."""
        while self.running and self.is_connected and self.serial_port:
            try:
                if self.serial_port.in_waiting > 0:
                    # Read available bytes (not readline to avoid 0A issue)
                    raw_data = self.serial_port.read(self.serial_port.in_waiting)
  
                    # Add received data to buffer
                    self.rx_buffer.extend(raw_data)
                    
                    # Try to extract complete packets from buffer
                    self._process_rx_buffer()
                    
                time.sleep(0.01)
            except Exception as e:
                self.log_queue.put((time.time(), f"RX Error: {e}", "error"))
                break
    
    def _find_packet_start(self, buffer, start_pos=0):
        """Find packet start marker (30 0X where X = 0~5) in buffer."""
        for i in range(start_pos, len(buffer) - 1):
            if buffer[i] == 0x30 and 0x00 <= buffer[i + 1] <= 0x05:
                return i
        return -1
    
    def _process_rx_buffer(self):
        """Process RX buffer and extract complete packets using length from header."""
        while True:
            # Find packet start marker (30 0X where X = 0~5)
            start_idx = self._find_packet_start(self.rx_buffer)
            
            if start_idx == -1:
                # No packet start found, check if buffer is getting too large
                if len(self.rx_buffer) > 4096:
                    if self.debug_mode:
                        self.log_queue.put((time.time(), 
                            f"[DEBUG] Port {self.port_id} buffer overflow, clearing {len(self.rx_buffer)} bytes", "warning"))
                    self.rx_buffer.clear()
                break
            
            # Remove any data before packet start
            if start_idx > 0:
                if self.debug_mode:
                    discarded = self.rx_buffer[:start_idx]
                    hex_str = discarded.hex().upper()
                    formatted_hex = ' '.join([hex_str[i:i+2] for i in range(0, min(len(hex_str), 40), 2)])
                    if len(hex_str) > 40:
                        formatted_hex += "..."
                    self.log_queue.put((time.time(), 
                        f"[DEBUG] Port {self.port_id} discarded {start_idx} bytes: {formatted_hex}", "warning"))
                self.rx_buffer = self.rx_buffer[start_idx:]
            
            # Parse packet length from header
            expected_length = self._parse_packet_length(self.rx_buffer, 0)
            
            if expected_length is None:
                # Not enough data for header yet
                if self.debug_mode:
                    self.log_queue.put((time.time(), 
                        f"[DEBUG] Port {self.port_id} waiting for complete header (have {len(self.rx_buffer)} bytes)", "info"))
                break
            
            # Check if we have the complete packet
            if len(self.rx_buffer) < expected_length:
                # Wait for more data
                if self.debug_mode:
                    self.log_queue.put((time.time(), 
                        f"[DEBUG] Port {self.port_id} waiting for complete packet: have {len(self.rx_buffer)}/{expected_length} bytes", "info"))
                break
            
            # Extract complete packet
            complete_packet = self.rx_buffer[:expected_length]
            self.rx_buffer = self.rx_buffer[expected_length:]
            
            # Format and log the complete packet
            hex_str = complete_packet.hex().upper()
            formatted_hex = ' '.join([hex_str[i:i+2] for i in range(0, len(hex_str), 2)])
            
            self.rx_queue.put((time.time(), formatted_hex))
            
            if self.debug_mode:
                self.log_queue.put((time.time(), 
                    f"[DEBUG] Port {self.port_id} complete packet extracted: {len(complete_packet)} bytes (expected: {expected_length})", "info"))
    
    def _tx_worker(self):
        """Background thread for sending data."""
        while self.running:
            try:
                try:
                    packet = self.tx_queue.get(timeout=0.1)
                    if self.serial_port and self.serial_port.is_open:
                        self.serial_port.write((packet['data'] + '\n').encode('utf-8'))
                        self.serial_port.flush()
                        
                        self.pending_packets[packet['sequence']] = PendingPacket(
                            packet['sequence'], packet['timestamp'], packet['data']
                        )
                        
                        self.log_queue.put((time.time(), f"TX: {packet['data']}", "tx"))
                        self.stats.packets_sent += 1
                        
                except queue.Empty:
                    continue
                    
            except Exception as e:
                self.log_queue.put((time.time(), f"TX Error: {e}", "error"))
    
    def process_received_data(self, timestamp: float, data: str):
        """Process received data and update statistics."""
        self.log_queue.put((timestamp, f"RX: {data}", "rx"))
        
        if '#' in data:
            try:
                parts = data.split('#')
                if len(parts) >= 2:
                    sequence = int(parts[-1])
                    
                    if sequence in self.pending_packets:
                        pending = self.pending_packets[sequence]
                        latency = (timestamp - pending.timestamp) * 1000
                        
                        self.stats.packets_received += 1
                        self.stats.update_latency(latency)
                        self.stats.calculate_packet_loss()
                        
                        self.latency_history.append(latency)
                        self.packet_loss_history.append(self.stats.packet_loss_rate)
                        
                        del self.pending_packets[sequence]
                        
            except (ValueError, IndexError):
                pass
        else:
            self.stats.packets_received += 1
    
    def cleanup_timed_out_packets(self):
        """Clean up packets that have timed out."""
        current_time = time.time()
        
        # Only cleanup every 2 seconds to reduce overhead
        if current_time - self.last_cleanup_time < 2.0:
            return
            
        timed_out_sequences = []
        
        for sequence, packet in self.pending_packets.items():
            if current_time - packet.timestamp > self.packet_timeout:
                timed_out_sequences.append(sequence)
        
        # Remove timed-out packets and count as lost
        for sequence in timed_out_sequences:
            del self.pending_packets[sequence]
            self.stats.packets_lost += 1
            self.stats.calculate_packet_loss()
            
        self.last_cleanup_time = current_time
    
    def send_sample_packets(self, waveform_type: WaveformType, num_samples: int, max_packet_size: int,
                            tx_config: Optional[TxPacketFormatConfig] = None, packet_limit: Optional[int] = None):
        """Send sample packets using CommandGenerator or custom format.
        
        Returns:
            Tuple of (num_packets_sent, total_bytes_sent)
        """
        if not self.is_connected:
            return (0, 0)
        
        try:
            # Create data segment
            data_segment = DataSegment(waveform_type=waveform_type, num_samples=num_samples)
            data_bytes = data_segment.to_bytes()
            
            # DEBUG: Log waveform generation
            if self.debug_mode:
                waveform_names = {0: "SINE", 1: "TRIANGLE", 2: "SAWTOOTH", 3: "SQUARE", 4: "CUSTOM"}
                self.log_queue.put((
                    time.time(), 
                    f"[DEBUG] Generating {waveform_names.get(waveform_type, 'UNKNOWN')} waveform with {num_samples} samples",
                    "info"
                ))
            
            # Use CCSDS format (default) or custom format
            if tx_config is None or tx_config.use_ccsds_header:
                # Generate packets using CommandGenerator (CCSDS format)
                packets = self.cmd_generator.generate_packet(data_segment, max_packet_size=max_packet_size)
            else:
                # Generate custom format packets
                packets = self._generate_custom_packets(data_bytes, max_packet_size, tx_config)

            # Optional packet cap for one-shot single packet send
            if packet_limit is not None:
                packets = packets[:max(0, packet_limit)]
            
            # DEBUG: Log packet generation info
            if self.debug_mode:
                total_data_size = len(data_bytes)
                format_type = "CCSDS" if (tx_config is None or tx_config.use_ccsds_header) else "Custom"
                self.log_queue.put((
                    time.time(),
                    f"[DEBUG] Generated {len(packets)} packet(s) [{format_type}], Total data: {total_data_size} bytes, Max packet size: {max_packet_size} bytes",
                    "info"
                ))
            
            # Send all packets and track total bytes
            total_bytes_sent = 0
            for idx, packet in enumerate(packets, 1):
                if self.serial_port and self.serial_port.is_open:
                    self.serial_port.write(packet)
                    self.serial_port.flush()
                    self.stats.packets_sent += 1
                    total_bytes_sent += len(packet)
                    
                    # Log packet transmission
                    if self.debug_mode:
                        # Full packet hex dump in debug mode
                        hex_full = packet.hex().upper()
                        # Format: XX XX XX XX ... (전체)
                        hex_formatted = ' '.join([hex_full[i:i+2] for i in range(0, len(hex_full), 2)])
                        self.log_queue.put((
                            time.time(),
                            f"[TX] Sample Packet #{idx}/{len(packets)}: {len(packet)} bytes\n      Full Hex: {hex_formatted}",
                            "tx"
                        ))
                    else:
                        # Compact format in normal mode
                        hex_preview = packet.hex().upper()[:40] + "..." if len(packet) > 20 else packet.hex().upper()
                        self.log_queue.put((
                            time.time(),
                            f"[TX] Sample Packet #{idx}/{len(packets)}: {len(packet)} bytes [{hex_preview}]",
                            "tx"
                        ))
            
            # Summary log
            self.log_queue.put((
                time.time(),
                f"✓ Sent {len(packets)} sample packet(s), {total_bytes_sent} bytes total",
                "info"
            ))
            
            return (len(packets), total_bytes_sent)
            
        except Exception as e:
            self.log_queue.put((time.time(), f"✗ Sample packet error: {e}", "error"))
            return (0, 0)
    
    def _generate_custom_packets(self, data_bytes: bytes, max_packet_size: int, config: TxPacketFormatConfig) -> List[bytes]:
        """Generate custom format packets from data."""
        packets = []
        
        # Calculate header overhead
        header_size = 0
        if config.use_marker:
            header_size += len(config.get_marker_bytes())
        if config.use_channel_id:
            header_size += config.channel_id_size
        if config.use_length_field:
            header_size += config.length_field_size
        
        crc_size = 0
        if config.use_crc:
            crc_sizes = {"CRC16_CCITT": 2, "CRC8": 1, "CRC32": 4, "CHECKSUM": 1}
            crc_size = crc_sizes.get(config.crc_type, 0)
        
        # Calculate max data per packet
        max_data_per_packet = max_packet_size - header_size - crc_size
        if max_data_per_packet <= 0:
            max_data_per_packet = max_packet_size  # Fallback
        
        # Split data into chunks
        offset = 0
        while offset < len(data_bytes):
            chunk = data_bytes[offset:offset + max_data_per_packet]
            
            # Build packet
            packet = b''
            
            # Add marker
            if config.use_marker:
                packet += config.get_marker_bytes()
            
            # Add channel ID
            if config.use_channel_id:
                ch_id = config.channel_id_base + self.port_id
                packet += ch_id.to_bytes(config.channel_id_size, 'big')
            
            # Add length field (placeholder, will be updated)
            len_pos = len(packet)
            if config.use_length_field:
                packet += b'\x00' * config.length_field_size
            
            # Add data
            packet += chunk
            
            # Calculate and set length field
            if config.use_length_field:
                if config.length_includes_header:
                    length_value = len(packet) + crc_size
                else:
                    length_value = len(chunk) + crc_size
                length_bytes = length_value.to_bytes(config.length_field_size, 'big')
                packet = packet[:len_pos] + length_bytes + packet[len_pos + config.length_field_size:]
            
            # Add CRC
            if config.use_crc:
                packet += config.calculate_crc(packet)
            
            packets.append(packet)
            offset += max_data_per_packet
        
        return packets

class MultiPortCommMonitor:
    """Main GUI application for multi-port SAME70-XPLD communication monitoring."""
    
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("SAME70-XPLD Multi-Port Communication Monitor")
        self.root.geometry("1400x1000")
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)
        
        # Port managers (6 slave devices + 1 master device)
        self.port_managers = [PortManager(i) for i in range(7)]
        self.auto_test_threads = {}
        self.sample_packet_threads = {}  # Sample packet sending threads
        self.command_lists = {}  # Store command lists for each port
        
        # TX Packet format configuration (per port)
        self.tx_packet_configs = {i: TxPacketFormatConfig() for i in range(6)}
        
        # GUI setup
        self.setup_gui()
        self.start_gui_update_timer()
        
        # Auto-refresh COM ports and setup periodic refresh
        self.refresh_com_ports()
        self.setup_auto_port_detection()
        
    def setup_gui(self):
        """Setup the main GUI interface."""
        # Create main notebook for different tabs
        main_notebook = ttk.Notebook(self.root, padding="5")
        main_notebook.pack(fill=tk.BOTH, expand=True)
        
        # Port Configuration Tab
        self.setup_port_config_tab(main_notebook)
        
        # TX Packet Format Tab
        self.setup_tx_packet_format_tab(main_notebook)
        
        # Status Monitoring Tab
        self.setup_status_tab(main_notebook)
        
        # Communication Log Tab
        self.setup_log_tab(main_notebook)
        
        # Statistics Charts Tab
        self.setup_charts_tab(main_notebook)
    
    def setup_port_config_tab(self, parent):
        """Setup port configuration tab with 6 COM port settings."""
        config_frame = ttk.Frame(parent, padding="10")
        parent.add(config_frame, text="🔌 Port Configuration")
        
        # Create scrollable frame for ports
        canvas = tk.Canvas(config_frame)
        scrollbar = ttk.Scrollbar(config_frame, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas)
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Store GUI elements for each port
        self.port_widgets = {}
        
        # Create configuration widgets for each port (6 slaves + 1 master)
        for i in range(7):
            self.create_port_config_group(scrollable_frame, i)
        
        # Pack scrollable elements
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
    
    def create_port_config_group(self, parent, port_id):
        """Create configuration group for a single port."""
        # Port frame
        is_master = (port_id == 6)
        port_label = f"👑 Master Device (Port {port_id + 1})" if is_master else f"📡 Port {port_id + 1}"
        port_frame = ttk.LabelFrame(parent, text=port_label, padding="10")
        port_frame.pack(fill="x", padx=5, pady=5)
        
        # Configure grid
        port_frame.columnconfigure(1, weight=1)
        
        # Port selection widgets
        widgets = {}
        
        # COM Port with Reload button
        ttk.Label(port_frame, text="COM Port:").grid(row=0, column=0, sticky="w", padx=(0, 5))
        widgets['port_var'] = tk.StringVar()
        widgets['port_combo'] = ttk.Combobox(port_frame, textvariable=widgets['port_var'], width=12)
        widgets['port_combo'].grid(row=0, column=1, sticky="w", padx=(0, 5))
        
        # Reload button for COM ports
        widgets['reload_btn'] = ttk.Button(
            port_frame, 
            text="🔄", 
            width=3,
            command=self.refresh_com_ports
        )
        widgets['reload_btn'].grid(row=0, column=2, sticky="w", padx=(0, 10))
        
        # Add tooltip for reload button
        self.create_tooltip(widgets['reload_btn'], 
                           "Refresh COM port list\n• Detects newly connected USB devices\n• Updates all port dropdown lists\n• Auto-assigns available ports")
        
        # Baudrate
        ttk.Label(port_frame, text="Baudrate:").grid(row=0, column=3, sticky="w", padx=(0, 5))
        widgets['baudrate_var'] = tk.StringVar(value="115200")
        widgets['baudrate_combo'] = ttk.Combobox(
            port_frame, 
            textvariable=widgets['baudrate_var'], 
            width=10,
            values=["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"]
        )
        widgets['baudrate_combo'].grid(row=0, column=4, sticky="w", padx=(0, 10))
        
        # Connection button
        widgets['connect_btn'] = ttk.Button(
            port_frame, 
            text="🔌 Connect", 
            command=lambda p=port_id: self.toggle_port_connection(p)
        )
        widgets['connect_btn'].grid(row=0, column=5, padx=(0, 10))
        
        # Status indicator
        widgets['status_label'] = ttk.Label(port_frame, text="❌ Disconnected", foreground="red")
        widgets['status_label'].grid(row=0, column=6, sticky="w")
        
        # Test controls
        ttk.Label(port_frame, text="Test Command:").grid(row=1, column=0, sticky="w", padx=(0, 5), pady=(5, 0))
        widgets['cmd_var'] = tk.StringVar(value=f"TEST_P{port_id + 1}")
        widgets['cmd_entry'] = ttk.Entry(port_frame, textvariable=widgets['cmd_var'], width=15)
        widgets['cmd_entry'].grid(row=1, column=1, columnspan=2, sticky="ew", padx=(0, 5), pady=(5, 0))
        widgets['cmd_entry'].bind('<Return>', lambda e, p=port_id: self.send_test_packet(p))
        
        # Load Commands button
        widgets['load_btn'] = ttk.Button(
            port_frame,
            text="📁 Load",
            width=6,
            command=lambda p=port_id: self.load_commands_from_file(p)
        )
        widgets['load_btn'].grid(row=1, column=2, sticky="e", padx=(0, 5), pady=(5, 0))
        
        # Send button
        widgets['send_btn'] = ttk.Button(
            port_frame, 
            text="📤 Send", 
            command=lambda p=port_id: self.send_test_packet(p)
        )
        widgets['send_btn'].grid(row=1, column=3, padx=(0, 10), pady=(5, 0))
       
        
        # Auto test checkbox
        widgets['auto_test_var'] = tk.BooleanVar()
        widgets['auto_test_cb'] = ttk.Checkbutton(
            port_frame, 
            text="Auto Test", 
            variable=widgets['auto_test_var'],
            command=lambda p=port_id: self.toggle_auto_test(p)
        )
        widgets['auto_test_cb'].grid(row=1, column=4, pady=(5, 0))
        
        # Auto test interval with tooltip
        interval_label = ttk.Label(port_frame, text="Period(s):")
        interval_label.grid(row=1, column=5, sticky="w", padx=(5, 5), pady=(5, 0))
        self.create_tooltip(interval_label,
            "Packet transmission period (seconds)\n"
            "• System auto-calculates delay based on baudrate\n"
            "• Actual delay = Period - TX Time\n"
            "• If Period < TX Time, sends at max rate")
        
        widgets['interval_var'] = tk.StringVar(value="1.0")
        widgets['interval_entry'] = ttk.Entry(port_frame, textvariable=widgets['interval_var'], width=6)
        widgets['interval_entry'].grid(row=1, column=6, sticky="w", pady=(5, 0))
        
        # Sample packet controls (Row 2)
        ttk.Label(port_frame, text="Sample Packets:").grid(row=2, column=0, sticky="w", padx=(0, 5), pady=(5, 0))
        
        # Waveform type selection
        widgets['waveform_var'] = tk.StringVar(value="SINE")
        widgets['waveform_combo'] = ttk.Combobox(
            port_frame, 
            textvariable=widgets['waveform_var'], 
            width=10,
            values=["SINE", "TRIANGLE", "SAWTOOTH", "SQUARE"],
            state="readonly"
        )
        widgets['waveform_combo'].grid(row=2, column=1, sticky="w", padx=(0, 5), pady=(5, 0))
        
        # Sample count
        ttk.Label(port_frame, text="Samples:").grid(row=2, column=2, sticky="e", padx=(5, 5), pady=(5, 0))
        widgets['samples_var'] = tk.StringVar(value="512")
        widgets['samples_combo'] = ttk.Combobox(
            port_frame,
            textvariable=widgets['samples_var'],
            width=8,
            values=["64", "128", "255", "256", "512"],
            state="readonly"
        )
        widgets['samples_combo'].grid(row=2, column=3, sticky="w", padx=(0, 5), pady=(5, 0))
        
        # Packet size
        ttk.Label(port_frame, text="Pkt Size:").grid(row=2, column=4, sticky="e", padx=(5, 5), pady=(5, 0))
        widgets['pkt_size_var'] = tk.StringVar(value="256")
        widgets['pkt_size_combo'] = ttk.Combobox(
            port_frame,
            textvariable=widgets['pkt_size_var'],
            width=8,
            values=["64", "128", "255", "256", "512"],
            state="readonly"
        )
        widgets['pkt_size_combo'].grid(row=2, column=5, sticky="w", padx=(0, 5), pady=(5, 0))
        
        # Sample packet send button
        widgets['sample_btn'] = ttk.Button(
            port_frame,
            text="▶ Start Sample",
            command=lambda p=port_id: self.toggle_sample_packets(p)
        )
        widgets['sample_btn'].grid(row=2, column=6, sticky="ew", pady=(5, 0))

        # Single sample packet send button
        widgets['sample_once_btn'] = ttk.Button(
            port_frame,
            text="⏭ 1 Packet",
            command=lambda p=port_id: self.send_single_sample_packet(p)
        )
        widgets['sample_once_btn'].grid(row=2, column=7, sticky="ew", padx=(5, 0), pady=(5, 0))
        
        # Row 3: Sample Packet Timing Controls
        timing_label = ttk.Label(port_frame, text="TX Timing:")
        timing_label.grid(row=3, column=0, sticky="w", padx=(0, 5), pady=(5, 0))
        
        # Data Rate input (bps) for sample packets
        rate_input_label = ttk.Label(port_frame, text="Rate(bps):")
        rate_input_label.grid(row=3, column=1, sticky="e", padx=(0, 5), pady=(5, 0))
        widgets['data_rate_var'] = tk.StringVar(value="100000")
        widgets['data_rate_entry'] = ttk.Entry(port_frame, textvariable=widgets['data_rate_var'], width=10)
        widgets['data_rate_entry'].grid(row=3, column=2, sticky="w", padx=(0, 5), pady=(5, 0))
        self.create_tooltip(rate_input_label,
            "Desired data transmission rate (bits per second)\n"
            "• System calculates required period based on packet size\n"
            "• Example: 100000 = 100 kbps")
        
        # Calculate/Preview button
        widgets['calc_timing_btn'] = ttk.Button(
            port_frame,
            text="🔄 Calc",
            width=6,
            command=lambda p=port_id: self.calculate_timing_preview(p)
        )
        widgets['calc_timing_btn'].grid(row=3, column=3, sticky="w", padx=(0, 5), pady=(5, 0))
        
        # Packet size display label
        widgets['pkt_bytes_label'] = ttk.Label(port_frame, text="Pkt: -- B", foreground="blue")
        widgets['pkt_bytes_label'].grid(row=3, column=4, sticky="w", padx=(5, 5), pady=(5, 0))
        
        # Period display label  
        widgets['period_label'] = ttk.Label(port_frame, text="Period: --ms", foreground="green")
        widgets['period_label'].grid(row=3, column=5, sticky="w", padx=(5, 5), pady=(5, 0))
        
        # Rate display label (Hz)
        widgets['rate_label'] = ttk.Label(port_frame, text="Freq: -- Hz", foreground="purple")
        widgets['rate_label'].grid(row=3, column=6, sticky="w", padx=(5, 5), pady=(5, 0))
        
        self.port_widgets[port_id] = widgets
    
    def setup_tx_packet_format_tab(self, parent):
        """Setup TX packet format configuration tab for custom packet transmission."""
        format_frame = ttk.Frame(parent, padding="10")
        parent.add(format_frame, text="📦 TX Packet Format")
        
        # Store TX format widgets
        self.tx_format_widgets = {}
        
        # Port selection
        port_select_frame = ttk.LabelFrame(format_frame, text="Port Selection", padding="10")
        port_select_frame.pack(fill="x", padx=5, pady=5)
        
        ttk.Label(port_select_frame, text="Select Port:").pack(side="left", padx=(0, 10))
        self.tx_port_var = tk.StringVar(value="0")
        port_combo = ttk.Combobox(
            port_select_frame,
            textvariable=self.tx_port_var,
            values=["0 - Port 1", "1 - Port 2", "2 - Port 3", "3 - Port 4", "4 - Port 5", "5 - Port 6"],
            state="readonly",
            width=15
        )
        port_combo.pack(side="left", padx=(0, 10))
        port_combo.bind("<<ComboboxSelected>>", self.on_tx_port_changed)
        
        # Apply to all ports checkbox
        self.apply_all_ports_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            port_select_frame,
            text="Apply to All Ports",
            variable=self.apply_all_ports_var
        ).pack(side="left", padx=(20, 0))
        
        # Preset Frame
        preset_frame = ttk.LabelFrame(format_frame, text="Presets", padding="10")
        preset_frame.pack(fill="x", padx=5, pady=5)
        
        ttk.Label(preset_frame, text="Quick Preset:").grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.tx_preset_var = tk.StringVar(value="CCSDS")
        preset_combo = ttk.Combobox(
            preset_frame,
            textvariable=self.tx_preset_var,
            values=["CCSDS", "Simple (FF CH DATA)", "Raw Data Only", "Custom"],
            state="readonly",
            width=20
        )
        preset_combo.grid(row=0, column=1, padx=(0, 10))
        
        ttk.Button(
            preset_frame,
            text="Apply Preset",
            command=self.apply_tx_preset
        ).grid(row=0, column=2, padx=(0, 10))
        
        # Packet Structure Frame
        struct_frame = ttk.LabelFrame(format_frame, text="Packet Structure", padding="10")
        struct_frame.pack(fill="x", padx=5, pady=5)
        
        # Row 0: Use CCSDS Header
        self.tx_use_ccsds_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            struct_frame,
            text="Use CCSDS Primary Header (6 bytes)",
            variable=self.tx_use_ccsds_var,
            command=self.on_tx_ccsds_toggle
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=5)
        
        # Row 1: Marker bytes
        self.tx_use_marker_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            struct_frame,
            text="Use Marker",
            variable=self.tx_use_marker_var
        ).grid(row=1, column=0, sticky="w", pady=2)
        
        ttk.Label(struct_frame, text="Marker (hex):").grid(row=1, column=1, sticky="e", padx=5)
        self.tx_marker_var = tk.StringVar(value="FF")
        ttk.Entry(struct_frame, textvariable=self.tx_marker_var, width=15).grid(row=1, column=2, sticky="w")
        
        # Row 2: Channel ID
        self.tx_use_ch_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            struct_frame,
            text="Include Channel ID",
            variable=self.tx_use_ch_var
        ).grid(row=2, column=0, sticky="w", pady=2)
        
        ttk.Label(struct_frame, text="CH Size:").grid(row=2, column=1, sticky="e", padx=5)
        self.tx_ch_size_var = tk.StringVar(value="1")
        ttk.Combobox(
            struct_frame,
            textvariable=self.tx_ch_size_var,
            values=["1", "2"],
            state="readonly",
            width=5
        ).grid(row=2, column=2, sticky="w")
        
        ttk.Label(struct_frame, text="CH Base:").grid(row=2, column=3, sticky="e", padx=5)
        self.tx_ch_base_var = tk.StringVar(value="1")
        ttk.Entry(struct_frame, textvariable=self.tx_ch_base_var, width=5).grid(row=2, column=4, sticky="w")
        
        # Row 3: Length field
        self.tx_use_len_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            struct_frame,
            text="Include Length Field",
            variable=self.tx_use_len_var
        ).grid(row=3, column=0, sticky="w", pady=2)
        
        ttk.Label(struct_frame, text="Len Size:").grid(row=3, column=1, sticky="e", padx=5)
        self.tx_len_size_var = tk.StringVar(value="2")
        ttk.Combobox(
            struct_frame,
            textvariable=self.tx_len_size_var,
            values=["1", "2", "4"],
            state="readonly",
            width=5
        ).grid(row=3, column=2, sticky="w")
        
        self.tx_len_inc_hdr_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            struct_frame,
            text="Length includes header",
            variable=self.tx_len_inc_hdr_var
        ).grid(row=3, column=3, columnspan=2, sticky="w")
        
        # Row 4: CRC
        self.tx_use_crc_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            struct_frame,
            text="Include CRC",
            variable=self.tx_use_crc_var
        ).grid(row=4, column=0, sticky="w", pady=2)
        
        ttk.Label(struct_frame, text="CRC Type:").grid(row=4, column=1, sticky="e", padx=5)
        self.tx_crc_type_var = tk.StringVar(value="CRC16_CCITT")
        ttk.Combobox(
            struct_frame,
            textvariable=self.tx_crc_type_var,
            values=["CRC16_CCITT", "CRC8", "CRC32", "CHECKSUM"],
            state="readonly",
            width=15
        ).grid(row=4, column=2, columnspan=2, sticky="w")
        
        # Payload Frame
        payload_frame = ttk.LabelFrame(format_frame, text="Payload Configuration", padding="10")
        payload_frame.pack(fill="x", padx=5, pady=5)
        
        # Waveform type
        ttk.Label(payload_frame, text="Waveform:").grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.tx_waveform_var = tk.StringVar(value="SINE")
        ttk.Combobox(
            payload_frame,
            textvariable=self.tx_waveform_var,
            values=["SINE", "TRIANGLE", "SAWTOOTH", "SQUARE"],
            state="readonly",
            width=12
        ).grid(row=0, column=1, padx=(0, 20))
        
        # Sample count
        ttk.Label(payload_frame, text="Samples:").grid(row=0, column=2, sticky="w", padx=(0, 10))
        self.tx_samples_var = tk.StringVar(value="512")
        ttk.Combobox(
            payload_frame,
            textvariable=self.tx_samples_var,
            values=["64", "128", "256", "512", "1024", "2048", "255"],
            state="readonly",
            width=10
        ).grid(row=0, column=3, padx=(0, 20))
        
        # Max packet size
        ttk.Label(payload_frame, text="Max Pkt Size:").grid(row=0, column=4, sticky="w", padx=(0, 10))
        self.tx_max_pkt_var = tk.StringVar(value="256")
        ttk.Combobox(
            payload_frame,
            textvariable=self.tx_max_pkt_var,
            values=["64", "128", "256", "512", "1024", "255"],
            state="readonly",
            width=10
        ).grid(row=0, column=5)
        
        # Packet Preview Frame
        preview_frame = ttk.LabelFrame(format_frame, text="Packet Preview", padding="10")
        preview_frame.pack(fill="x", padx=5, pady=5)
        
        # Structure visualization
        ttk.Label(preview_frame, text="Structure:").grid(row=0, column=0, sticky="w")
        self.tx_struct_preview = ttk.Label(preview_frame, text="[CCSDS Hdr (6B)] [Data] [CRC (2B)]", font=("Consolas", 10))
        self.tx_struct_preview.grid(row=0, column=1, sticky="w", padx=10)
        
        # Sample packet hex
        ttk.Label(preview_frame, text="Sample (first 32 bytes):").grid(row=1, column=0, sticky="w", pady=(5, 0))
        self.tx_sample_hex = ttk.Label(preview_frame, text="", font=("Consolas", 9))
        self.tx_sample_hex.grid(row=1, column=1, sticky="w", padx=10, pady=(5, 0))
        
        ttk.Button(
            preview_frame,
            text="Generate Preview",
            command=self.update_tx_preview
        ).grid(row=0, column=2, rowspan=2, padx=20)
        
        # Apply button
        button_frame = ttk.Frame(format_frame)
        button_frame.pack(fill="x", padx=5, pady=10)
        
        ttk.Button(
            button_frame,
            text="Apply Configuration",
            command=self.apply_tx_config
        ).pack(side="right", padx=5)
        
        ttk.Button(
            button_frame,
            text="Reset to Default",
            command=self.reset_tx_config
        ).pack(side="right", padx=5)
        
        # Initialize preview
        self.update_tx_struct_preview()
    
    def on_tx_port_changed(self, event=None):
        """Handle TX port selection change."""
        port_idx = int(self.tx_port_var.get().split(" ")[0])
        config = self.tx_packet_configs[port_idx]
        
        # Load config values to UI
        self.tx_use_ccsds_var.set(config.use_ccsds_header)
        self.tx_use_marker_var.set(config.use_marker)
        self.tx_marker_var.set(config.marker_bytes)
        self.tx_use_ch_var.set(config.use_channel_id)
        self.tx_ch_size_var.set(str(config.channel_id_size))
        self.tx_ch_base_var.set(str(config.channel_id_base))
        self.tx_use_len_var.set(config.use_length_field)
        self.tx_len_size_var.set(str(config.length_field_size))
        self.tx_len_inc_hdr_var.set(config.length_includes_header)
        self.tx_use_crc_var.set(config.use_crc)
        self.tx_crc_type_var.set(config.crc_type)
        self.tx_waveform_var.set(config.waveform_type)
        self.tx_samples_var.set(str(config.num_samples))
        self.tx_max_pkt_var.set(str(config.max_packet_size))
        self.tx_preset_var.set(config.preset_name)
        
        self.update_tx_struct_preview()
    
    def on_tx_ccsds_toggle(self):
        """Handle CCSDS header toggle."""
        self.update_tx_struct_preview()
    
    def apply_tx_preset(self):
        """Apply selected preset to TX configuration."""
        preset = self.tx_preset_var.get()
        
        if preset == "CCSDS":
            self.tx_use_ccsds_var.set(True)
            self.tx_use_marker_var.set(False)
            self.tx_use_ch_var.set(False)
            self.tx_use_len_var.set(False)
            self.tx_use_crc_var.set(True)
            self.tx_crc_type_var.set("CRC16_CCITT")
        elif preset == "Simple (FF CH DATA)":
            self.tx_use_ccsds_var.set(False)
            self.tx_use_marker_var.set(True)
            self.tx_marker_var.set("FF")
            self.tx_use_ch_var.set(True)
            self.tx_ch_size_var.set("1")
            self.tx_use_len_var.set(False)
            self.tx_use_crc_var.set(False)
        elif preset == "Raw Data Only":
            self.tx_use_ccsds_var.set(False)
            self.tx_use_marker_var.set(False)
            self.tx_use_ch_var.set(False)
            self.tx_use_len_var.set(False)
            self.tx_use_crc_var.set(False)
        # Custom - don't change anything
        
        self.update_tx_struct_preview()
    
    def update_tx_struct_preview(self):
        """Update packet structure preview."""
        parts = []
        
        if self.tx_use_ccsds_var.get():
            parts.append("[CCSDS Hdr (6B)]")
        else:
            if self.tx_use_marker_var.get():
                marker = self.tx_marker_var.get().replace(' ', '')
                marker_len = len(marker) // 2 if marker else 1
                parts.append(f"[Marker ({marker_len}B)]")
            if self.tx_use_ch_var.get():
                ch_size = int(self.tx_ch_size_var.get())
                parts.append(f"[CH ({ch_size}B)]")
            if self.tx_use_len_var.get():
                len_size = int(self.tx_len_size_var.get())
                parts.append(f"[Len ({len_size}B)]")
        
        parts.append("[Data]")
        
        if self.tx_use_crc_var.get():
            crc_type = self.tx_crc_type_var.get()
            crc_sizes = {"CRC16_CCITT": 2, "CRC8": 1, "CRC32": 4, "CHECKSUM": 1}
            crc_size = crc_sizes.get(crc_type, 2)
            parts.append(f"[CRC ({crc_size}B)]")
        
        self.tx_struct_preview.config(text=" ".join(parts))
    
    def update_tx_preview(self):
        """Generate and show sample packet preview."""
        try:
            # Build a sample packet
            config = self._get_current_tx_config()
            port_idx = int(self.tx_port_var.get().split(" ")[0])
            
            # Generate sample waveform (first 16 bytes only for preview)
            waveform_map = {"SINE": WaveformType.SINE, "TRIANGLE": WaveformType.TRIANGLE,
                           "SAWTOOTH": WaveformType.SAWTOOTH, "SQUARE": WaveformType.SQUARE}
            waveform = waveform_map.get(config.waveform_type, WaveformType.SINE)
            data_segment = DataSegment(waveform_type=waveform, num_samples=32)
            sample_data = data_segment.to_bytes()[:16]
            
            if config.use_ccsds_header:
                # Use CommandGenerator for CCSDS packet
                cmd_gen = CommandGenerator(version=0, app_process_id=port_idx)
                packets = cmd_gen.generate_packet(sample_data, max_packet_size=64)
                if packets:
                    preview_hex = packets[0][:32].hex().upper()
                    preview_hex = ' '.join(preview_hex[i:i+2] for i in range(0, len(preview_hex), 2))
                else:
                    preview_hex = "No packet generated"
            else:
                # Build custom packet
                packet = b''
                if config.use_marker:
                    packet += config.get_marker_bytes()
                if config.use_channel_id:
                    ch_id = config.channel_id_base + port_idx
                    packet += ch_id.to_bytes(config.channel_id_size, 'big')
                if config.use_length_field:
                    # Calculate length
                    header_len = len(packet) + config.length_field_size if config.length_includes_header else 0
                    data_len = len(sample_data)
                    crc_len = {True: {"CRC16_CCITT": 2, "CRC8": 1, "CRC32": 4, "CHECKSUM": 1}.get(config.crc_type, 0)}.get(config.use_crc, 0)
                    total_len = header_len + data_len + crc_len
                    packet += total_len.to_bytes(config.length_field_size, 'big')
                
                packet += sample_data
                
                if config.use_crc:
                    packet += config.calculate_crc(packet)
                
                preview_hex = packet[:32].hex().upper()
                preview_hex = ' '.join(preview_hex[i:i+2] for i in range(0, len(preview_hex), 2))
            
            self.tx_sample_hex.config(text=preview_hex)
            
        except Exception as e:
            self.tx_sample_hex.config(text=f"Error: {str(e)}")
    
    def _get_current_tx_config(self) -> TxPacketFormatConfig:
        """Get TxPacketFormatConfig from current UI values."""
        return TxPacketFormatConfig(
            preset_name=self.tx_preset_var.get(),
            use_marker=self.tx_use_marker_var.get(),
            marker_bytes=self.tx_marker_var.get(),
            use_channel_id=self.tx_use_ch_var.get(),
            channel_id_size=int(self.tx_ch_size_var.get()),
            channel_id_base=int(self.tx_ch_base_var.get()),
            use_length_field=self.tx_use_len_var.get(),
            length_field_size=int(self.tx_len_size_var.get()),
            length_includes_header=self.tx_len_inc_hdr_var.get(),
            use_crc=self.tx_use_crc_var.get(),
            crc_type=self.tx_crc_type_var.get(),
            use_ccsds_header=self.tx_use_ccsds_var.get(),
            waveform_type=self.tx_waveform_var.get(),
            num_samples=int(self.tx_samples_var.get()),
            max_packet_size=int(self.tx_max_pkt_var.get())
        )
    
    def apply_tx_config(self):
        """Apply TX configuration to selected port(s)."""
        config = self._get_current_tx_config()
        
        if self.apply_all_ports_var.get():
            for i in range(6):
                self.tx_packet_configs[i] = TxPacketFormatConfig(**{**asdict(config)})
            messagebox.showinfo("Success", "TX configuration applied to all ports")
        else:
            port_idx = int(self.tx_port_var.get().split(" ")[0])
            self.tx_packet_configs[port_idx] = config
            messagebox.showinfo("Success", f"TX configuration applied to Port {port_idx + 1}")
    
    def reset_tx_config(self):
        """Reset TX configuration to default."""
        port_idx = int(self.tx_port_var.get().split(" ")[0])
        self.tx_packet_configs[port_idx] = TxPacketFormatConfig()
        self.on_tx_port_changed()
        messagebox.showinfo("Reset", f"Port {port_idx + 1} TX configuration reset to default")

    def setup_status_tab(self, parent):
        """Setup status monitoring tab with 6 port status displays."""
        status_frame = ttk.Frame(parent, padding="10")
        parent.add(status_frame, text="📊 Real-time Status")
        
        # Create scrollable frame for status displays
        canvas = tk.Canvas(status_frame)
        scrollbar = ttk.Scrollbar(status_frame, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas)
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Store status widgets
        self.status_widgets = {}
        
        # Create status displays for each port (6 slaves + 1 master)
        for i in range(7):
            self.create_port_status_group(scrollable_frame, i)
        
        # Pack scrollable elements
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
    
    def create_port_status_group(self, parent, port_id):
        """Create status display group for a single port."""
        # Status frame
        is_master = (port_id == 6)
        status_label = f"📊 Master Device Statistics" if is_master else f"📊 Port {port_id + 1} Statistics"
        status_frame = ttk.LabelFrame(parent, text=status_label, padding="10")
        status_frame.pack(fill="x", padx=5, pady=5)
        
        # Configure grid
        status_frame.columnconfigure(1, weight=1)
        status_frame.columnconfigure(3, weight=1)
        
        widgets = {}
        
        # Connection Status
        ttk.Label(status_frame, text="Status:").grid(row=0, column=0, sticky="w")
        widgets['conn_status'] = ttk.Label(status_frame, text="Disconnected", foreground="red")
        widgets['conn_status'].grid(row=0, column=1, sticky="w", padx=(5, 20))
        
        # Packets Sent/Received
        ttk.Label(status_frame, text="Packets:").grid(row=0, column=2, sticky="w")
        widgets['packets'] = ttk.Label(status_frame, text="Sent: 0 | Received: 0")
        widgets['packets'].grid(row=0, column=3, sticky="w", padx=(5, 0))
        
        # Latency Display
        ttk.Label(status_frame, text="Latency:").grid(row=1, column=0, sticky="w")
        widgets['latency'] = ttk.Label(status_frame, text="Avg: -- ms | Min: -- ms | Max: -- ms")
        widgets['latency'].grid(row=1, column=1, columnspan=3, sticky="w", padx=(5, 0))
        
        # Packet Loss Rate
        ttk.Label(status_frame, text="Packet Loss:").grid(row=2, column=0, sticky="w")
        widgets['packet_loss'] = ttk.Label(status_frame, text="0.0% (0 lost)")
        widgets['packet_loss'].grid(row=2, column=1, sticky="w", padx=(5, 0))
        
        # Reset button for this port
        widgets['reset_btn'] = ttk.Button(
            status_frame, 
            text="🔄 Reset Stats", 
            command=lambda p=port_id: self.reset_port_statistics(p)
        )
        widgets['reset_btn'].grid(row=2, column=2, columnspan=2, sticky="e", padx=(0, 0))
        
        self.status_widgets[port_id] = widgets
    
    def setup_log_tab(self, parent):
        """Setup communication log tab."""
        log_frame = ttk.Frame(parent, padding="10")
        parent.add(log_frame, text="📝 Communication Log")
        
        # Log control frame
        control_frame = ttk.Frame(log_frame)
        control_frame.pack(fill="x", pady=(0, 10))
        
        # Port filter
        ttk.Label(control_frame, text="Show Port:").pack(side="left")
        self.log_filter_var = tk.StringVar(value="All")
        filter_values = ["All"] + [f"Port {i+1}" for i in range(6)] + ["Master Device"]
        log_filter = ttk.Combobox(
            control_frame, 
            textvariable=self.log_filter_var, 
            values=filter_values,
            width=15
        )
        log_filter.pack(side="left", padx=(5, 20))
        
        # Debug mode checkbox
        self.debug_mode_var = tk.BooleanVar()
        debug_cb = ttk.Checkbutton(
            control_frame,
            text="🐛 Debug Mode",
            variable=self.debug_mode_var,
            command=self.toggle_debug_mode
        )
        debug_cb.pack(side="left", padx=(0, 20))
        self.create_tooltip(debug_cb, "Enable detailed packet logging\n• Show full hex dumps\n• Display packet generation details\n• Show waveform information")
        
        # Control buttons
        ttk.Button(control_frame, text="🗑️ Clear Log", 
                  command=self.clear_log).pack(side="left", padx=(0, 10))
        ttk.Button(control_frame, text="💾 Save Log", 
                  command=self.save_log).pack(side="left")
        
        # Log display
        self.log_text = scrolledtext.ScrolledText(log_frame, height=25, width=100,
                                                 font=("Consolas", 9))
        self.log_text.pack(fill="both", expand=True)
        
        # Configure text tags for colored output
        self.log_text.tag_configure("tx", foreground="blue")
        self.log_text.tag_configure("rx", foreground="green") 
        self.log_text.tag_configure("error", foreground="red")
        self.log_text.tag_configure("info", foreground="gray")
    
    def setup_charts_tab(self, parent):
        """Setup statistics charts tab."""
        charts_frame = ttk.Frame(parent, padding="10")
        parent.add(charts_frame, text="📈 Statistics Charts")
        
        # Create charts notebook for different views
        self.charts_notebook = ttk.Notebook(charts_frame)
        self.charts_notebook.pack(fill="both", expand=True)
        
        # Combined latency chart for all ports
        self.setup_combined_latency_chart()
        
        # Combined packet loss chart for all ports
        self.setup_combined_packet_loss_chart()
    
    def setup_combined_latency_chart(self):
        """Setup combined latency chart for all ports."""
        latency_frame = ttk.Frame(self.charts_notebook)
        self.charts_notebook.add(latency_frame, text="Latency Comparison")
        
        self.latency_fig = Figure(figsize=(12, 6), dpi=80)
        self.latency_ax = self.latency_fig.add_subplot(111)
        self.latency_ax.set_title("Latency Comparison (All Ports)")
        self.latency_ax.set_xlabel("Sample Number")
        self.latency_ax.set_ylabel("Latency (ms)")
        self.latency_ax.grid(True, alpha=0.3)
        
        latency_canvas = FigureCanvasTkAgg(self.latency_fig, latency_frame)
        latency_canvas.get_tk_widget().pack(fill="both", expand=True)
        self.latency_canvas = latency_canvas
    
    def setup_combined_packet_loss_chart(self):
        """Setup combined packet loss chart for all ports."""
        packet_loss_frame = ttk.Frame(self.charts_notebook)
        self.charts_notebook.add(packet_loss_frame, text="Packet Loss Comparison")
        
        self.packet_loss_fig = Figure(figsize=(12, 6), dpi=80)
        self.packet_loss_ax = self.packet_loss_fig.add_subplot(111)
        self.packet_loss_ax.set_title("Packet Loss Rate Comparison (All Ports)")
        self.packet_loss_ax.set_xlabel("Sample Number")
        self.packet_loss_ax.set_ylabel("Loss Rate (%)")
        self.packet_loss_ax.grid(True, alpha=0.3)
        
        packet_loss_canvas = FigureCanvasTkAgg(self.packet_loss_fig, packet_loss_frame)
        packet_loss_canvas.get_tk_widget().pack(fill="both", expand=True)
        self.packet_loss_canvas = packet_loss_canvas
    
    def setup_auto_port_detection(self):
        """Setup automatic port detection and monitoring."""
        # Store current ports for comparison
        self.last_known_ports = set()
        
        # Start periodic port monitoring
        self.monitor_ports()
        
    def monitor_ports(self):
        """Monitor for USB device changes and auto-refresh ports."""
        try:
            current_ports = set(port.device for port in serial.tools.list_ports.comports())
            
            # Check if ports have changed
            if current_ports != self.last_known_ports:
                added_ports = current_ports - self.last_known_ports
                removed_ports = self.last_known_ports - current_ports
                
                if added_ports or removed_ports:
                    # Log the changes
                    if hasattr(self, 'log_text'):
                        timestamp = datetime.now().strftime("%H:%M:%S")
                        if added_ports:
                            for port in added_ports:
                                self.log_text.insert(tk.END, f"[{timestamp}] ➕ New USB device detected: {port}\n")
                        if removed_ports:
                            for port in removed_ports:
                                self.log_text.insert(tk.END, f"[{timestamp}] ➖ USB device removed: {port}\n")
                        self.log_text.see(tk.END)
                    
                    # Auto-refresh ports
                    self.refresh_com_ports()
                    
                self.last_known_ports = current_ports
                
        except Exception as e:
            pass  # Silently handle errors in background monitoring
        
        # Schedule next check in 2 seconds
        self.root.after(2000, self.monitor_ports)

    def refresh_com_ports(self):
        """Refresh available COM ports for all port widgets."""
        try:
            # Get detailed port information
            port_info = serial.tools.list_ports.comports()
            ports = []
            port_descriptions = {}
            
            for port in port_info:
                ports.append(port.device)
                # Store description for tooltip or display
                desc = f"{port.device}"
                if port.description and port.description != 'n/a':
                    desc += f" - {port.description}"
                if port.manufacturer and port.manufacturer != 'n/a':
                    desc += f" ({port.manufacturer})"
                port_descriptions[port.device] = desc
            
            # Update all port combo boxes
            current_selections = {}
            for port_id, widgets in self.port_widgets.items():
                # Save current selection
                current_selections[port_id] = widgets['port_var'].get()
                
                # Update combo box values
                widgets['port_combo']['values'] = ports
                
                # If current selection is no longer available, clear it
                if current_selections[port_id] and current_selections[port_id] not in ports:
                    widgets['port_var'].set('')
                    # Update status if port was connected
                    if self.port_managers[port_id].is_connected:
                        widgets['status_label'].config(text="⚠️ Port Lost", foreground="orange")
                        # Attempt to disconnect cleanly
                        self.port_managers[port_id].disconnect()
                        widgets['connect_btn'].configure(text="🔌 Connect")
                
                # Auto-assign ports for empty selections
                if not widgets['port_var'].get() and ports:
                    # Find an unassigned port
                    used_ports = [w['port_var'].get() for w in self.port_widgets.values() 
                                 if w['port_var'].get()]
                    available_ports = [p for p in ports if p not in used_ports]
                    if available_ports:
                        widgets['port_var'].set(available_ports[0])
            
            # Show status message (only for manual refresh)
            if not hasattr(self, '_auto_refresh_in_progress'):
                ports_count = len(ports)
                if hasattr(self, 'log_text'):
                    timestamp = datetime.now().strftime("%H:%M:%S")
                    self.log_text.insert(tk.END, f"[{timestamp}] 🔄 COM ports refreshed: {ports_count} port(s) found\n")
                    if ports:
                        for port, desc in port_descriptions.items():
                            self.log_text.insert(tk.END, f"[{timestamp}]    📍 {desc}\n")
                    self.log_text.see(tk.END)
                
                # Flash reload buttons to show action completed
                for widgets in self.port_widgets.values():
                    reload_btn = widgets['reload_btn']
                    original_text = reload_btn['text']
                    reload_btn.config(text="✓", foreground="green")
                    self.root.after(500, lambda btn=reload_btn, txt=original_text: 
                                   btn.config(text=txt, foreground="black"))
                               
        except Exception as e:
            if hasattr(self, 'log_text'):
                timestamp = datetime.now().strftime("%H:%M:%S")
                self.log_text.insert(tk.END, f"[{timestamp}] ❌ Error refreshing COM ports: {e}\n")
                self.log_text.see(tk.END)
    
    def toggle_port_connection(self, port_id):
        """Toggle connection for specified port."""
        manager = self.port_managers[port_id]
        widgets = self.port_widgets[port_id]
        
        if not manager.is_connected:
            port = widgets['port_var'].get()
            baudrate = int(widgets['baudrate_var'].get())
            
            if manager.connect(port, baudrate):
                widgets['connect_btn'].configure(text="🔌 Disconnect")
                widgets['status_label'].configure(text="✅ Connected", foreground="green")
                self.status_widgets[port_id]['conn_status'].configure(text="✅ Connected", foreground="green")
                self.log_message(f"Port {port_id + 1}: Connected to {port} at {baudrate} baud", "info")
            else:
                messagebox.showerror("Connection Error", f"Failed to connect Port {port_id + 1}")
        else:
            manager.disconnect()
            widgets['connect_btn'].configure(text="🔌 Connect")
            widgets['status_label'].configure(text="❌ Disconnected", foreground="red")
            self.status_widgets[port_id]['conn_status'].configure(text="❌ Disconnected", foreground="red")
            self.log_message(f"Port {port_id + 1}: Disconnected", "info")
    
    def load_commands_from_file(self, port_id):
        """Load commands from txt file."""
        filename = filedialog.askopenfilename(
            title=f"Load Commands for Port {port_id + 1}",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")]
        )
        
        if filename:
            try:
                with open(filename, 'r', encoding='utf-8') as f:
                    commands = [line.strip() for line in f if line.strip()]
                
                if commands:
                    self.command_lists[port_id] = {
                        'commands': commands,
                        'current_index': 0,
                        'filename': filename.split('/')[-1]
                    }
                    
                    # Update command entry to show first command
                    widgets = self.port_widgets[port_id]
                    widgets['cmd_var'].set(commands[0])
                    
                    port_name = "Master Device" if port_id == 6 else f"Port {port_id + 1}"
                    self.log_message(
                        f"{port_name}: Loaded {len(commands)} commands from {self.command_lists[port_id]['filename']}",
                        "info"
                    )
                    messagebox.showinfo(
                        "Commands Loaded",
                        f"Loaded {len(commands)} commands for {port_name}"
                    )
                else:
                    messagebox.showwarning("Empty File", "The selected file is empty.")
                    
            except Exception as e:
                messagebox.showerror("Load Error", f"Failed to load commands: {e}")
    
    def send_test_packet(self, port_id):
        """Send test packet on specified port."""
        manager = self.port_managers[port_id]
        widgets = self.port_widgets[port_id]
        
        if not manager.is_connected:
            port_name = "Master Device" if port_id == 6 else f"Port {port_id + 1}"
            messagebox.showwarning("Not Connected", f"{port_name} is not connected.")
            return
        
        command = widgets['cmd_var'].get()
        if command:
            manager.send_packet(command)
    
    def toggle_auto_test(self, port_id):
        """Toggle automatic test for specified port."""
        widgets = self.port_widgets[port_id]
        manager = self.port_managers[port_id]
        
        if widgets['auto_test_var'].get():
            if manager.is_connected:
                self.start_auto_test(port_id)
            else:
                widgets['auto_test_var'].set(False)
                messagebox.showwarning("Not Connected", f"Port {port_id + 1} is not connected.")
        else:
            self.stop_auto_test(port_id)
    
    def start_auto_test(self, port_id):
        """Start automatic test for specified port with baud rate-aware delay calculation."""
        def auto_send():
            widgets = self.port_widgets[port_id]
            manager = self.port_managers[port_id]
            port_name = "Master Device" if port_id == 6 else f"Port {port_id + 1}"
            
            # Check if command list is loaded
            use_command_list = port_id in self.command_lists
            
            # Get baudrate for timing calculations
            baudrate = manager.current_baudrate
            first_iteration = True
            
            while widgets['auto_test_var'].get() and manager.is_connected:
                try:
                    user_interval = float(widgets['interval_var'].get())
                    
                    # Use command list if loaded, otherwise use manual command
                    if use_command_list:
                        cmd_data = self.command_lists[port_id]
                        command = cmd_data['commands'][cmd_data['current_index']]
                        
                        # Update UI to show current command
                        widgets['cmd_var'].set(command)
                        
                        # Send current command
                        if manager.is_connected:
                            manager.send_packet(command)
                        
                        # Move to next command (circular)
                        cmd_data['current_index'] = (cmd_data['current_index'] + 1) % len(cmd_data['commands'])
                        
                        # Estimate packet size (command + sequence + newline)
                        estimated_packet_size = len(command) + 10  # ~10 bytes for #seq\n overhead
                    else:
                        # Use manual command from entry
                        command = widgets['cmd_var'].get()
                        self.send_test_packet(port_id)
                        estimated_packet_size = len(command) + 10
                    
                    # Calculate transmission time and required delay
                    transmission_time = PortManager.calculate_transmission_time(estimated_packet_size, baudrate)
                    actual_delay, is_achievable, effective_interval = PortManager.calculate_required_delay(
                        user_interval, transmission_time
                    )
                    
                    # Log timing info on first iteration
                    if first_iteration:
                        effective_rate = 1.0 / effective_interval if effective_interval > 0 else 0
                        timing_info = (
                            f"{port_name}: Auto Test @ {baudrate} baud | "
                            f"TX Time: {transmission_time*1000:.1f}ms | "
                            f"Delay: {actual_delay*1000:.1f}ms | "
                            f"Rate: {effective_rate:.2f} Hz"
                        )
                        self.log_message(timing_info, "info")
                        
                        if not is_achievable:
                            self.log_message(
                                f"⚠ {port_name}: Requested interval ({user_interval*1000:.0f}ms) < TX time. Sending at maximum rate.",
                                "warning"
                            )
                        first_iteration = False
                    
                    time.sleep(actual_delay)
                except ValueError:
                    self.log_message(f"{port_name}: Invalid interval value, stopping auto test", "error")
                    widgets['auto_test_var'].set(False)
                    break
                except Exception as e:
                    self.log_message(f"{port_name}: Auto test error: {e}", "error")
                    widgets['auto_test_var'].set(False)
                    break
        
        if port_id not in self.auto_test_threads or not self.auto_test_threads[port_id].is_alive():
            auto_thread = threading.Thread(target=auto_send, daemon=True)
            auto_thread.start()
            self.auto_test_threads[port_id] = auto_thread
    
    def stop_auto_test(self, port_id):
        """Stop automatic test for specified port."""
        self.port_widgets[port_id]['auto_test_var'].set(False)
    
    def toggle_sample_packets(self, port_id):
        """Toggle sample packet sending for specified port."""
        manager = self.port_managers[port_id]
        widgets = self.port_widgets[port_id]
        
        if not manager.is_connected:
            port_name = "Master Device" if port_id == 6 else f"Port {port_id + 1}"
            messagebox.showwarning("Not Connected", f"{port_name} is not connected.")
            return
        
        if not manager.sample_packet_running:
            # Start sending sample packets
            manager.sample_packet_running = True
            widgets['sample_btn'].configure(text="⏸ Stop Sample")
            self.start_sample_packets(port_id)
        else:
            # Stop sending sample packets
            manager.sample_packet_running = False
            widgets['sample_btn'].configure(text="▶ Start Sample")

    def send_single_sample_packet(self, port_id):
        """Send exactly one sample packet for specified port."""
        manager = self.port_managers[port_id]
        widgets = self.port_widgets[port_id]

        if not manager.is_connected:
            port_name = "Master Device" if port_id == 6 else f"Port {port_id + 1}"
            messagebox.showwarning("Not Connected", f"{port_name} is not connected.")
            return

        try:
            # Get TX config for this port (only for ports 0-5)
            tx_config = self.tx_packet_configs.get(port_id) if port_id < 6 else None

            # Select source of sample settings
            if tx_config and not tx_config.use_ccsds_header:
                waveform_str = tx_config.waveform_type
                num_samples = tx_config.num_samples
                max_packet_size = tx_config.max_packet_size
            else:
                waveform_str = widgets['waveform_var'].get()
                num_samples = int(widgets['samples_var'].get())
                max_packet_size = int(widgets['pkt_size_var'].get())

            waveform_map = {
                "SINE": WaveformType.SINE,
                "TRIANGLE": WaveformType.TRIANGLE,
                "SAWTOOTH": WaveformType.SAWTOOTH,
                "SQUARE": WaveformType.SQUARE
            }
            waveform_type = waveform_map.get(waveform_str, WaveformType.SINE)

            num_packets, total_bytes = manager.send_sample_packets(
                waveform_type,
                num_samples,
                max_packet_size,
                tx_config,
                packet_limit=1
            )

            port_name = "Master Device" if port_id == 6 else f"Port {port_id + 1}"
            if num_packets > 0:
                self.log_message(
                    f"{port_name}: Sent single sample packet ({total_bytes} bytes) [{waveform_str}]",
                    "info"
                )
            else:
                self.log_message(f"{port_name}: No sample packet sent", "warning")

        except ValueError as e:
            self.log_message(f"Port {port_id + 1}: Invalid parameter: {e}", "error")
        except Exception as e:
            self.log_message(f"Port {port_id + 1}: Single sample packet error: {e}", "error")
    
    def calculate_timing_preview(self, port_id):
        """Calculate and display timing preview based on current settings and TX config."""
        widgets = self.port_widgets[port_id]
        manager = self.port_managers[port_id]
        
        try:
            # Get baudrate (serial line speed)
            if manager.is_connected:
                baudrate = manager.current_baudrate
            else:
                baudrate = int(widgets['baudrate_var'].get())
            
            # Get packet parameters from GUI
            num_samples = int(widgets['samples_var'].get())
            max_packet_size = int(widgets['pkt_size_var'].get())
            
            # Get desired data rate (bps) from user input
            desired_data_rate = float(widgets['data_rate_var'].get())
            
            # Get TX config for this port to determine actual packet structure
            tx_config = self.tx_packet_configs.get(port_id)
            
            # Calculate actual packet size based on TX config
            total_data_bytes = num_samples * 2  # 16-bit samples
            
            if tx_config is None or tx_config.use_ccsds_header:
                # CCSDS format: 6 bytes header + 2 bytes CRC per packet
                num_packets = (total_data_bytes + max_packet_size - 1) // max_packet_size
                overhead_per_packet = 8  # 6 header + 2 CRC
                total_bytes = total_data_bytes + (num_packets * overhead_per_packet)
                format_name = "CCSDS"
            elif tx_config.preset_name == "Raw Data Only":
                # Raw data only: no overhead
                total_bytes = total_data_bytes
                format_name = "Raw"
            elif tx_config.preset_name == "Simple (FF CH DATA)":
                # Simple format: marker + channel ID + data + CRC
                overhead = 0
                if tx_config.use_marker:
                    overhead += len(tx_config.get_marker_bytes())
                if tx_config.use_channel_id:
                    overhead += tx_config.channel_id_size
                if tx_config.use_length_field:
                    overhead += tx_config.length_field_size
                if tx_config.use_crc:
                    crc_sizes = {"CRC16_CCITT": 2, "CRC8": 1, "CRC32": 4, "CHECKSUM": 1}
                    overhead += crc_sizes.get(tx_config.crc_type, 0)
                total_bytes = total_data_bytes + overhead
                format_name = "Simple"
            else:
                # Custom format
                overhead = 0
                if tx_config.use_marker:
                    overhead += len(tx_config.get_marker_bytes())
                if tx_config.use_channel_id:
                    overhead += tx_config.channel_id_size
                if tx_config.use_length_field:
                    overhead += tx_config.length_field_size
                if tx_config.use_crc:
                    crc_sizes = {"CRC16_CCITT": 2, "CRC8": 1, "CRC32": 4, "CHECKSUM": 1}
                    overhead += crc_sizes.get(tx_config.crc_type, 0)
                total_bytes = total_data_bytes + overhead
                format_name = "Custom"
            
            # Calculate period from desired data rate
            # desired_data_rate is in bits per second
            # period = (total_bytes * 8 bits) / desired_data_rate
            if desired_data_rate > 0:
                calculated_period = (total_bytes * 8) / desired_data_rate
            else:
                calculated_period = 1.0
            
            # Calculate TX time at current baudrate
            transmission_time = PortManager.calculate_transmission_time(total_bytes, baudrate)
            
            # Calculate actual delay needed
            actual_delay, is_achievable, effective_interval = PortManager.calculate_required_delay(
                calculated_period, transmission_time
            )
            effective_rate = 1.0 / effective_interval if effective_interval > 0 else 0
            
            # Update UI labels
            widgets['pkt_bytes_label'].configure(text=f"Pkt: {total_bytes} B")
            widgets['period_label'].configure(text=f"Period: {calculated_period*1000:.1f}ms")
            widgets['rate_label'].configure(text=f"Freq: {effective_rate:.2f} Hz")
            
            # Check if achievable with current baudrate
            if is_achievable:
                widgets['pkt_bytes_label'].configure(foreground="blue")
                widgets['period_label'].configure(foreground="green")
                widgets['rate_label'].configure(foreground="purple")
                self.log_message(
                    f"Port {port_id + 1} [{format_name}]: {total_bytes} bytes @ {desired_data_rate/1000:.1f} kbps → "
                    f"Period: {calculated_period*1000:.1f}ms, TX: {transmission_time*1000:.1f}ms, "
                    f"Delay: {actual_delay*1000:.1f}ms",
                    "info"
                )
            else:
                widgets['pkt_bytes_label'].configure(foreground="red")
                widgets['period_label'].configure(foreground="orange")
                widgets['rate_label'].configure(foreground="red")
                self.log_message(
                    f"⚠ Port {port_id + 1}: Baudrate {baudrate} too slow! "
                    f"TX time ({transmission_time*1000:.1f}ms) > Period ({calculated_period*1000:.1f}ms). "
                    f"Max achievable: {1/transmission_time:.2f} Hz",
                    "warning"
                )
            
        except ValueError as e:
            widgets['pkt_bytes_label'].configure(text="Pkt: Error", foreground="red")
            widgets['period_label'].configure(text="Period: Error", foreground="red")
            widgets['rate_label'].configure(text="Freq: Error", foreground="red")
    
    def start_sample_packets(self, port_id):
        """Start continuous sample packet sending with data rate-aware delay calculation."""
        def sample_send_loop():
            widgets = self.port_widgets[port_id]
            manager = self.port_managers[port_id]
            port_name = "Master Device" if port_id == 6 else f"Port {port_id + 1}"
            
            # Get TX config for this port (only for ports 0-5)
            tx_config = self.tx_packet_configs.get(port_id) if port_id < 6 else None
            
            # Log initial timing info
            baudrate = manager.current_baudrate
            first_iteration = True
            
            while manager.sample_packet_running and manager.is_connected:
                try:
                    # Get parameters from GUI or TX config
                    if tx_config and not tx_config.use_ccsds_header:
                        # Use settings from TX Packet Format tab
                        waveform_str = tx_config.waveform_type
                        num_samples = tx_config.num_samples
                        max_packet_size = tx_config.max_packet_size
                    else:
                        # Use settings from Port Config tab
                        waveform_str = widgets['waveform_var'].get()
                        num_samples = int(widgets['samples_var'].get())
                        max_packet_size = int(widgets['pkt_size_var'].get())
                    
                    # Get desired data rate (bps) from TX Timing row
                    desired_data_rate = float(widgets['data_rate_var'].get())
                    
                    # Convert waveform string to enum
                    waveform_map = {
                        "SINE": WaveformType.SINE,
                        "TRIANGLE": WaveformType.TRIANGLE,
                        "SAWTOOTH": WaveformType.SAWTOOTH,
                        "SQUARE": WaveformType.SQUARE
                    }
                    waveform_type = waveform_map.get(waveform_str, WaveformType.SINE)
                    
                    # Send sample packets with TX config and get byte count
                    num_packets, total_bytes = manager.send_sample_packets(waveform_type, num_samples, max_packet_size, tx_config)
                    
                    if num_packets > 0:
                        # Calculate period from desired data rate
                        # period = (total_bytes * 8 bits) / desired_data_rate
                        if desired_data_rate > 0:
                            calculated_period = (total_bytes * 8) / desired_data_rate
                        else:
                            calculated_period = 1.0
                        
                        # Calculate transmission time and required delay
                        transmission_time = PortManager.calculate_transmission_time(total_bytes, baudrate)
                        actual_delay, is_achievable, effective_interval = PortManager.calculate_required_delay(
                            calculated_period, transmission_time
                        )
                        effective_rate = 1.0 / effective_interval if effective_interval > 0 else 0
                        
                        # Update UI timing labels
                        widgets['pkt_bytes_label'].configure(text=f"Pkt: {total_bytes} B")
                        widgets['period_label'].configure(text=f"Period: {calculated_period*1000:.1f}ms")
                        widgets['rate_label'].configure(text=f"Freq: {effective_rate:.2f} Hz")
                        
                        # Set colors based on achievability
                        if is_achievable:
                            widgets['pkt_bytes_label'].configure(foreground="blue")
                            widgets['period_label'].configure(foreground="green")
                            widgets['rate_label'].configure(foreground="purple")
                        else:
                            widgets['pkt_bytes_label'].configure(foreground="red")
                            widgets['period_label'].configure(foreground="orange")
                            widgets['rate_label'].configure(foreground="red")
                        
                        format_info = "CCSDS" if (tx_config is None or tx_config.use_ccsds_header) else tx_config.preset_name
                        
                        # Log timing info on first iteration or if not achievable
                        if first_iteration:
                            timing_info = (
                                f"{port_name}: {total_bytes} bytes @ {desired_data_rate/1000:.1f} kbps | "
                                f"TX: {transmission_time*1000:.1f}ms | "
                                f"Period: {calculated_period*1000:.1f}ms | "
                                f"Delay: {actual_delay*1000:.1f}ms | "
                                f"Freq: {effective_rate:.2f} Hz"
                            )
                            self.log_message(timing_info, "info")
                            
                            if not is_achievable:
                                self.log_message(
                                    f"⚠ {port_name}: Baudrate {baudrate} too slow! "
                                    f"TX time ({transmission_time*1000:.1f}ms) > Period ({calculated_period*1000:.1f}ms)",
                                    "warning"
                                )
                            first_iteration = False
                        
                        self.log_message(
                            f"{port_name}: Sent {num_packets} packet(s), {total_bytes} bytes [{waveform_str}, {format_info}]",
                            "info"
                        )
                        
                        # Wait for calculated delay
                        time.sleep(actual_delay)
                    else:
                        # No packets sent, wait a bit
                        time.sleep(0.1)
                    
                except ValueError as e:
                    self.log_message(f"{port_name}: Invalid parameter: {e}", "error")
                    manager.sample_packet_running = False
                    widgets['sample_btn'].configure(text="▶ Start Sample")
                    break
                except Exception as e:
                    self.log_message(f"{port_name}: Sample packet error: {e}", "error")
                    manager.sample_packet_running = False
                    widgets['sample_btn'].configure(text="▶ Start Sample")
                    break
        
        if port_id not in self.sample_packet_threads or not self.sample_packet_threads[port_id].is_alive():
            sample_thread = threading.Thread(target=sample_send_loop, daemon=True)
            sample_thread.start()
            self.sample_packet_threads[port_id] = sample_thread
    
    def reset_port_statistics(self, port_id):
        """Reset statistics for specified port."""
        manager = self.port_managers[port_id]
        manager.stats = CommunicationStats()
        manager.pending_packets.clear()
        manager.sequence_counter = 0
        manager.latency_history.clear()
        manager.packet_loss_history.clear()
        self.log_message(f"Port {port_id + 1}: Statistics reset", "info")
    
    def update_gui_elements(self):
        """Update all GUI elements with current statistics."""
        for port_id, manager in enumerate(self.port_managers):
            if port_id in self.status_widgets:
                widgets = self.status_widgets[port_id]
                stats = manager.stats
                
                # Update status labels
                widgets['packets'].configure(
                    text=f"Sent: {stats.packets_sent} | Received: {stats.packets_received}"
                )
                
                if stats.packets_received > 0:
                    widgets['latency'].configure(
                        text=f"Avg: {stats.avg_latency:.1f} ms | "
                             f"Min: {stats.min_latency:.1f} ms | "
                             f"Max: {stats.max_latency:.1f} ms"
                    )
                
                widgets['packet_loss'].configure(
                    text=f"{stats.packet_loss_rate:.1f}% ({stats.packets_lost} lost)"
                )
        
        # Update charts
        self.update_charts()
    
    def update_charts(self):
        """Update real-time charts for all ports."""
        # Only update charts if there's data to show
        has_latency_data = any(len(manager.latency_history) > 1 for manager in self.port_managers)
        has_packet_loss_data = any(len(manager.packet_loss_history) > 1 for manager in self.port_managers)
        
        if not has_latency_data and not has_packet_loss_data:
            return
            
        # Update latency chart
        if has_latency_data:
            self.latency_ax.clear()
            colors = ['blue', 'red', 'green', 'orange', 'purple', 'brown']
            
            for port_id, manager in enumerate(self.port_managers):
                if len(manager.latency_history) > 1:
                    self.latency_ax.plot(
                        list(manager.latency_history), 
                        color=colors[port_id],
                        linewidth=2, 
                        label=f'Port {port_id + 1}',
                        alpha=0.8
                    )
        
            self.latency_ax.set_title("Latency Comparison (All Ports)")
            self.latency_ax.set_xlabel("Sample Number")
            self.latency_ax.set_ylabel("Latency (ms)")
            self.latency_ax.grid(True, alpha=0.3)
            self.latency_ax.legend()
            self.latency_canvas.draw()
        
        # Update packet loss chart
        if has_packet_loss_data:
            self.packet_loss_ax.clear()
            colors = ['blue', 'red', 'green', 'orange', 'purple', 'brown']
            
            for port_id, manager in enumerate(self.port_managers):
                if len(manager.packet_loss_history) > 1:
                    self.packet_loss_ax.plot(
                        list(manager.packet_loss_history), 
                        color=colors[port_id],
                        linewidth=2, 
                        label=f'Port {port_id + 1}',
                        alpha=0.8
                    )
        
            self.packet_loss_ax.set_title("Packet Loss Rate Comparison (All Ports)")
            self.packet_loss_ax.set_xlabel("Sample Number")
            self.packet_loss_ax.set_ylabel("Loss Rate (%)")
            self.packet_loss_ax.grid(True, alpha=0.3)
            self.packet_loss_ax.legend()
            self.packet_loss_canvas.draw()
    
    def start_gui_update_timer(self):
        """Start periodic GUI update timer."""
        def update_loop():
            # Process data for all ports
            for port_id, manager in enumerate(self.port_managers):
                # Process received data
                try:
                    while True:
                        timestamp, data = manager.rx_queue.get_nowait()
                        manager.process_received_data(timestamp, data)
                except queue.Empty:
                    pass
                
                # Process log messages
                try:
                    while True:
                        timestamp, message, tag = manager.log_queue.get_nowait()
                        self.log_message(f"Port {port_id + 1}: {message}", tag)
                except queue.Empty:
                    pass
                
                # Cleanup timed-out packets
                manager.cleanup_timed_out_packets()
            
            # Update GUI elements
            self.update_gui_elements()
            
            # Schedule next update
            self.root.after(100, update_loop)
        
        self.root.after(100, update_loop)
    
    def log_message(self, message: str, tag: str = "info"):
        """Add message to communication log."""
        timestamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        formatted_message = f"[{timestamp}] {message}\n"
        
        # Apply filter if needed
        filter_value = self.log_filter_var.get()
        if filter_value != "All" and filter_value not in message:
            return
        
        self.log_text.insert(tk.END, formatted_message, tag)
        self.log_text.see(tk.END)
        
        # Limit log size
        if int(self.log_text.index(tk.END).split('.')[0]) > 1000:
            self.log_text.delete('1.0', '100.0')
    
    def toggle_debug_mode(self):
        """Toggle debug mode for all ports."""
        debug_enabled = self.debug_mode_var.get()
        
        # Update all port managers
        for manager in self.port_managers:
            manager.debug_mode = debug_enabled
        
        # Log the change
        status = "enabled" if debug_enabled else "disabled"
        self.log_message(f"🐛 Debug mode {status}", "info")
    
    def clear_log(self):
        """Clear communication log."""
        self.log_text.delete('1.0', tk.END)
    
    def save_log(self):
        """Save communication log to file."""
        filename = filedialog.asksaveasfilename(
            defaultextension=".txt",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
            title="Save Multi-Port Communication Log"
        )
        
        if filename:
            try:
                with open(filename, 'w', encoding='utf-8') as f:
                    f.write("SAME70-XPLD Multi-Port Communication Log\n")
                    f.write("=" * 50 + "\n")
                    f.write(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
                    
                    # Write statistics for all ports
                    for port_id, manager in enumerate(self.port_managers):
                        if manager.stats.packets_sent > 0 or manager.stats.packets_received > 0:
                            f.write(f"Port {port_id + 1} Statistics:\n")
                            f.write(f"  Packets Sent: {manager.stats.packets_sent}\n")
                            f.write(f"  Packets Received: {manager.stats.packets_received}\n")
                            f.write(f"  Packets Lost: {manager.stats.packets_lost}\n")
                            f.write(f"  Packet Loss Rate: {manager.stats.packet_loss_rate:.2f}%\n")
                            f.write(f"  Average Latency: {manager.stats.avg_latency:.2f} ms\n")
                            f.write(f"  Min Latency: {manager.stats.min_latency:.2f} ms\n")
                            f.write(f"  Max Latency: {manager.stats.max_latency:.2f} ms\n")
                            f.write("\n")
                    
                    f.write("Communication Log:\n")
                    f.write("-" * 50 + "\n")
                    log_content = self.log_text.get('1.0', tk.END)
                    f.write(log_content)
                
                messagebox.showinfo("Save Complete", f"Multi-port log saved to {filename}")
                
            except Exception as e:
                messagebox.showerror("Save Error", f"Failed to save log: {e}")
    
    def create_tooltip(self, widget, text):
        """Create a tooltip for the given widget."""
        return ToolTip(widget, text)
    
    def on_closing(self):
        """Handle application closing."""
        for manager in self.port_managers:
            if manager.is_connected:
                manager.disconnect()
        self.root.destroy()
    
    def run(self):
        """Start the GUI application."""
        self.root.mainloop()

if __name__ == "__main__":
    # Create and run the multi-port application
    app = MultiPortCommMonitor()
    app.run()