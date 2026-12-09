"""
AnkerMake M5C P2P-Dateitransfer (LAN)
Reines Python, kein PPCS_API.dll.
Basiert auf dem Protokoll des Community-Projekts ankermake-m5-protocol.

Protokoll-Stack:
  UDP → PPPP-Framing → DRW (zuverlaessiger Kanal) → XZYH/AABB (Befehle/Dateien)
"""
import socket
import struct
import threading
import hashlib
import time
import os
import zipfile
import io
import uuid
import json
import string
import secrets


# --- Konstanten ---

PPPP_LAN_PORT = 32108
PPPP_MAGIC = 0xF1
DRW_SEGMENT = 1024
DRW_WINDOW = 64      # max. unbestaetigte DRW-Segmente
DRW_RESEND = 0.5     # Sekunden bis zum Neuversand ohne ACK
# M5C erwartet 128-KB-Bloecke wie das Studio (P2PFileTransfer::WorkOnce: 0x20000);
# 32 KB (Community-Projekt fuer den M5) fuehrt zu Fehler 0xFE01030005
CHUNK_SIZE = 128 * 1024
CONNECT_TIMEOUT = 10.0
AABB_TIMEOUT = 30.0

# PPPP-Pakettypen
PKT_HELLO = 0x00
PKT_HELLO_ACK = 0x01
PKT_DEV_LGN_CRC = 0x12
PKT_DEV_LGN_ACK = 0x13
PKT_LAN_SEARCH = 0x30
PKT_PUNCH = 0x41
PKT_P2P_RDY = 0x42
PKT_P2P_RDY_ACK = 0x43
PKT_DRW = 0xD0
PKT_DRW_ACK = 0xD1
PKT_ALIVE = 0xE0
PKT_ALIVE_ACK = 0xE1
PKT_CLOSE = 0xF0

# XZYH-Befehle
XZYH_SEND_FILE = 0x3A98

# AABB-Frametypen
AABB_BEGIN = 0x00
AABB_DATA = 0x01
AABB_END = 0x02
AABB_ABORT = 0x03
AABB_REPLY = 0x80

# AABB-Antwortcodes
REPLY_OK = 0x00
REPLY_ERR_TIMEOUT = 0xFC
REPLY_ERR_FRAME = 0xFD
REPLY_ERR_MD5 = 0xFE
REPLY_ERR_BUSY = 0xFF

REPLY_NAMES = {
    REPLY_OK: "OK",
    REPLY_ERR_TIMEOUT: "Timeout",
    REPLY_ERR_FRAME: "Frame-Fehler",
    REPLY_ERR_MD5: "MD5 falsch",
    REPLY_ERR_BUSY: "Drucker beschaeftigt",
}


def ppcs_crc16(data):
    """CRC-16/CCITT fuer AABB-Frames."""
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = (crc << 1) ^ 0x1021
            else:
                crc <<= 1
            crc &= 0xFFFF
    return crc


class Duid:
    """P2P-Geraetekennung (Format PRAEFIX-123456-ABCDE)."""

    def __init__(self, prefix, serial, check):
        self.prefix = prefix
        self.serial = serial
        self.check = check

    @classmethod
    def from_string(cls, s):
        parts = s.split("-")
        if len(parts) != 3:
            raise ValueError(f"Ungueltiges DUID-Format: {s}")
        return cls(parts[0], int(parts[1]), parts[2])

    def pack(self):
        return (self.prefix.encode("ascii").ljust(8, b"\x00")
                + struct.pack(">I", self.serial)
                + self.check.encode("ascii").ljust(6, b"\x00")
                + b"\x00\x00")


def pack_host(ip, port):
    """Host-Struct: 1 Null + afam(2) + port(u16le) + IPv4 + 8 Null."""
    addr_bytes = socket.inet_aton(ip)
    return (b"\x00" + bytes([2])
            + struct.pack("<H", port)
            + addr_bytes + b"\x00" * 8)


def lan_search(timeout=3.0):
    """Anker-Geraete im LAN finden (Broadcast LAN_SEARCH, Antwort PUNCH mit DUID).

    Rueckgabe: Liste von (ip, duid), z. B. [("192.168.1.50", "EUPRAKM-012345-ABCDE")].
    Drucker haben ein DUID-Praefix mit "AKM" (z. B. EUPRAKM).
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind(("", 0))
    sock.settimeout(0.3)
    search = struct.pack(">BBH", PPPP_MAGIC, PKT_LAN_SEARCH, 0)
    found = {}
    try:
        for _ in range(3):
            sock.sendto(search, ("255.255.255.255", PPPP_LAN_PORT))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            pkt_type, payload = AnkerP2P._parse_pkt(data)
            if pkt_type != PKT_PUNCH or len(payload) < 18:
                continue
            prefix = payload[0:8].rstrip(b"\x00").decode("ascii", "replace")
            serial = struct.unpack(">I", payload[8:12])[0]
            check = payload[12:18].rstrip(b"\x00").decode("ascii", "replace")
            found[addr[0]] = f"{prefix}-{serial:06d}-{check}"
    finally:
        sock.close()
    return sorted(found.items())


class AnkerP2P:
    """P2P-Verbindung zum AnkerMake M5C ueber LAN (UDP)."""

    def __init__(self, printer_ip, duid_str):
        self.ip = printer_ip
        self.duid = Duid.from_string(duid_str)
        self.sock = None
        self.peer_addr = None  # (ip, port) — wird beim Handshake gesetzt
        self.connected = False
        self._running = False
        self._recv_thread = None
        self._tx_index = [0] * 8
        self._pending_acks = {}
        self.resends = 0  # Anzahl neu gesendeter DRW-Segmente (Diagnose)
        self._rx_buf = {}
        self._aabb_reply_evt = threading.Event()
        self._aabb_reply_code = None
        self._lock = threading.Lock()

    # --- Oeffentliche API ---

    def connect(self, timeout=CONNECT_TIMEOUT):
        """LAN-Verbindung aufbauen."""
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(2.0)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.bind(("", 0))
        self.peer_addr = (self.ip, PPPP_LAN_PORT)
        self._punched = False

        self._running = True
        self._recv_thread = threading.Thread(target=self._recv_loop, daemon=True)
        self._recv_thread.start()

        # Der Drucker antwortet von einem anderen Port als 32108. Auf eine Unicast-Anfrage
        # verwirft die Windows-Firewall diese Antwort, wenn das Programm keine Freigabe hat
        # (z. B. die gepackte exe). Antworten auf Broadcasts laesst Windows durch.
        search = struct.pack(">BBH", PPPP_MAGIC, PKT_LAN_SEARCH, 0)
        deadline = time.time() + timeout
        next_search = 0
        while not self.connected and time.time() < deadline:
            if time.time() >= next_search and not self._punched:
                for target in ((self.ip, PPPP_LAN_PORT), ("255.255.255.255", PPPP_LAN_PORT)):
                    try:
                        self.sock.sendto(search, target)
                    except OSError:
                        pass
                next_search = time.time() + 1.0
            time.sleep(0.1)

        if not self.connected:
            self.close()
            raise ConnectionError("P2P-Verbindung zum Drucker fehlgeschlagen")

    def send_file(self, filepath, user_name="bridge", user_id="-",
                  machine_id="-", on_progress=None):
        """GCode-Datei zippen und an den Drucker senden."""
        if not self.connected:
            raise ConnectionError("Nicht verbunden")

        basename = os.path.basename(filepath)
        zip_name = os.path.splitext(basename)[0] + ".zip"

        # GCode in ZIP packen
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(filepath, basename)
        zip_data = buf.getvalue()
        md5 = hashlib.md5(zip_data).hexdigest()

        # XZYH: Dateitransfer ankuendigen (Kanal 0)
        # JSON wie Studio (P2PFileTransfer::AssembleUuid); ohne die Timeouts
        # bricht der M5C Transfers mit mehreren Bloecken ab
        if not machine_id or machine_id == "-":
            machine_id = uuid.uuid4().hex
        alphabet = string.ascii_letters + string.digits
        head = {
            "uuid": machine_id,
            "timeout": 40,
            "total_timeout": 120,
            "flag": 0,
            "device": "pc-slicer",
            "random": "".join(secrets.choice(alphabet) for _ in range(10)),
        }
        self._send_xzyh(json.dumps(head, separators=(",", ":")).encode("utf-8"),
                        cmd=XZYH_SEND_FILE)
        time.sleep(0.5)

        # AABB BEGIN: Metadaten (Kanal 1), letzte Angabe = uuid aus dem Header
        meta = f"0,{zip_name},{len(zip_data)},{md5},{user_name},{user_id},{machine_id}"
        self._aabb_request(meta.encode("utf-8") + b"\x00",
                           frametype=AABB_BEGIN, pos=0)

        # AABB DATA: Datei in 128-KB-Chunks (Kanal 1)
        # Wie im Studio: sn = Blockzaehler (0, 1, 2, ...), pos = Byte-Offset
        total = len(zip_data)
        sent = 0
        count = 0
        while sent < total:
            chunk = zip_data[sent:sent + CHUNK_SIZE]
            self._aabb_request(chunk, frametype=AABB_DATA,
                               pos=sent, sn=count & 0xFF)
            sent += len(chunk)
            count += 1
            if on_progress:
                on_progress(sent, total)

        # AABB END: Transfer abschliessen (Kanal 1)
        self._aabb_request(b"", frametype=AABB_END, pos=0)

        if on_progress:
            on_progress(total, total)

    def close(self):
        self._running = False
        self.connected = False
        if self.sock:
            try:
                self._send_pkt(PKT_CLOSE)
            except OSError:
                pass
            self.sock.close()
            self.sock = None

    # --- PPPP-Framing ---

    def _send_pkt(self, pkt_type, payload=b""):
        header = struct.pack(">BBH", PPPP_MAGIC, pkt_type, len(payload))
        self.sock.sendto(header + payload, self.peer_addr)

    @staticmethod
    def _parse_pkt(data):
        if len(data) < 4:
            return None, b""
        magic, pkt_type, length = struct.unpack(">BBH", data[:4])
        if magic != PPPP_MAGIC:
            return None, b""
        return pkt_type, data[4:4 + length]

    # --- DRW: zuverlaessiger Kanal ---

    def _send_drw(self, chan, data):
        """Daten segmentiert ueber DRW senden.

        Zuverlaessig wie im Community-Projekt: hoechstens DRW_WINDOW Segmente
        unbestaetigt, fehlende ACKs fuehren nach DRW_RESEND Sekunden zum
        Neuversand. Kehrt erst zurueck, wenn alle Segmente bestaetigt sind.
        """
        inflight = {}  # idx -> [ack_event, payload, naechster_versand]
        offset = 0
        deadline = time.time() + AABB_TIMEOUT
        while offset < len(data) or inflight:
            # Sendefenster auffuellen
            while offset < len(data) and len(inflight) < DRW_WINDOW:
                seg = data[offset:offset + DRW_SEGMENT]
                with self._lock:
                    idx = self._tx_index[chan]
                    self._tx_index[chan] = (idx + 1) & 0xFFFF
                payload = bytes([0xD1]) + struct.pack(">BH", chan, idx) + seg
                evt = threading.Event()
                self._pending_acks[(chan, idx)] = evt
                self._send_pkt(PKT_DRW, payload)
                inflight[idx] = [evt, payload, time.time() + DRW_RESEND]
                offset += len(seg)

            # Bestaetigte entfernen, ueberfaellige erneut senden
            now = time.time()
            for idx, entry in list(inflight.items()):
                if entry[0].is_set():
                    del inflight[idx]
                elif now >= entry[2]:
                    self._send_pkt(PKT_DRW, entry[1])
                    entry[2] = now + DRW_RESEND
                    self.resends += 1

            if not self.connected:
                raise ConnectionError("Drucker hat die P2P-Verbindung beendet")
            if now > deadline:
                raise TimeoutError(f"DRW: {len(inflight)} Segmente unbestaetigt")
            if inflight:
                time.sleep(0.002)

    def _send_drw_ack(self, chan, index):
        payload = bytes([0xD1]) + struct.pack(">BHH", chan, 1, index)
        self._send_pkt(PKT_DRW_ACK, payload)

    # --- XZYH: Command-Layer ---

    def _send_xzyh(self, data, cmd, chan=0):
        header = b"XZYH"
        header += struct.pack("<HI", cmd, len(data))
        header += bytes([0, 0, chan, 0, 0, 0])
        self._send_drw(chan, header + data)

    # --- AABB: Dateitransfer ---

    def _send_aabb(self, data, frametype, pos=0, sn=0):
        header = b"\xaa\xbb"
        header += struct.pack("<BBII", frametype, sn, pos, len(data))
        crc_input = header[2:] + data
        crc = ppcs_crc16(crc_input)
        self._send_drw(1, header + data + struct.pack("<H", crc))

    def _aabb_request(self, data, frametype, pos=0, sn=0):
        """AABB-Frame senden und auf Antwort warten."""
        self._aabb_reply_evt.clear()
        self._aabb_reply_code = None
        self._send_aabb(data, frametype, pos, sn)

        if not self._aabb_reply_evt.wait(AABB_TIMEOUT):
            raise TimeoutError(f"Keine Antwort vom Drucker (AABB type={frametype})")

        if self._aabb_reply_code != REPLY_OK:
            name = REPLY_NAMES.get(self._aabb_reply_code,
                                   f"0x{self._aabb_reply_code:02X}")
            raise RuntimeError(f"Drucker-Fehler: {name}")

    # --- Empfang ---

    def _recv_loop(self):
        while self._running:
            try:
                raw, addr = self.sock.recvfrom(8192)
            except socket.timeout:
                if self.connected:
                    try:
                        self._send_pkt(PKT_ALIVE)
                    except OSError:
                        pass
                continue
            except OSError:
                break
            # Nur Pakete des Druckers; Antworten anderer Geraete auf den Broadcast ignorieren
            if addr[0] != self.ip:
                continue
            # Peer-Adresse auf den tatsaechlichen Antwort-Port setzen
            if addr != self.peer_addr:
                self.peer_addr = addr
            pkt_type, payload = self._parse_pkt(raw)
            if pkt_type is not None:
                self._on_packet(pkt_type, payload)

    def _on_packet(self, pkt_type, payload):
        if pkt_type == PKT_HELLO:
            self._send_pkt(PKT_HELLO_ACK, payload)

        elif pkt_type == PKT_ALIVE:
            self._send_pkt(PKT_ALIVE_ACK)

        elif pkt_type == PKT_PUNCH:
            # Nur die erste Antwort beantworten (Suche geht per Unicast und Broadcast raus)
            if self._punched:
                return
            self._punched = True
            self._send_pkt(PKT_CLOSE)
            self._send_pkt(PKT_P2P_RDY, self.duid.pack())

        elif pkt_type == PKT_P2P_RDY:
            local_ip = self.sock.getsockname()[0] or "0.0.0.0"
            local_port = self.sock.getsockname()[1]
            host = pack_host(local_ip, local_port)
            payload = self.duid.pack() + host + b"\x00" * 8
            self._send_pkt(PKT_P2P_RDY_ACK, payload)
            self.connected = True

        elif pkt_type == PKT_DRW:
            self._on_drw(payload)

        elif pkt_type == PKT_DRW_ACK:
            self._on_drw_ack(payload)

        elif pkt_type == PKT_CLOSE:
            self.connected = False
            self._running = False

    def _on_drw(self, payload):
        if len(payload) < 4:
            return
        chan = payload[1]
        index = struct.unpack(">H", payload[2:4])[0]
        data = payload[4:]
        self._send_drw_ack(chan, index)

        if chan not in self._rx_buf:
            self._rx_buf[chan] = bytearray()
        self._rx_buf[chan].extend(data)

        if chan == 1:
            self._try_parse_aabb_reply()

    def _on_drw_ack(self, payload):
        if len(payload) < 4:
            return
        chan = payload[1]
        count = struct.unpack(">H", payload[2:4])[0]
        for i in range(count):
            off = 4 + i * 2
            if off + 2 <= len(payload):
                idx = struct.unpack(">H", payload[off:off + 2])[0]
                key = (chan, idx)
                evt = self._pending_acks.pop(key, None)
                if evt:
                    evt.set()

    def _try_parse_aabb_reply(self):
        """AABB-REPLY aus dem Empfangspuffer von Kanal 1 lesen."""
        buf = self._rx_buf.get(1, bytearray())
        while len(buf) >= 12:
            if buf[0:2] != b"\xaa\xbb":
                buf.pop(0)
                continue
            frametype = buf[2]
            data_len = struct.unpack("<I", buf[8:12])[0]
            total = 12 + data_len + 2
            if len(buf) < total:
                break
            data = bytes(buf[12:12 + data_len])
            del buf[:total]

            if frametype == AABB_REPLY:
                self._aabb_reply_code = data[0] if data else 0xFF
                self._aabb_reply_evt.set()

        self._rx_buf[1] = buf
