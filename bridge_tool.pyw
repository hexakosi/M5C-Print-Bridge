"""
AnkerMake M5C Bridge Tool
Tray-App mit MQTT-Monitoring und GCode-Transfer.
"""
import threading
import socket
import tkinter as tk
import tkinter.filedialog as filedialog
import json
import ssl
import os
import sys
import time
import struct
import uuid
import re
import io
from binascii import unhexlify
from email.parser import BytesParser
from email.policy import HTTP
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad
from PIL import Image, ImageDraw, ImageTk
from pystray import Icon, Menu, MenuItem
import paho.mqtt.client as mqtt
from anker_p2p import AnkerP2P, lan_search
from anker_cloud import AnkerCloud, CaptchaRequired
import glob
import base64
import logging

# Datenordner (Konfiguration, Log, Uploads): als Skript neben der Datei,
# als gepackte exe unter %APPDATA%\AnkerBridge (exe-Ordner ist evtl. schreibgeschuetzt)
if getattr(sys, "frozen", False):
    DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "AnkerBridge")
    os.makedirs(DATA_DIR, exist_ok=True)
else:
    DATA_DIR = os.path.dirname(os.path.abspath(__file__))

LOG_PATH = os.path.join(DATA_DIR, "bridge_debug.log")
# Icon: in der exe aus dem entpackten Bundle (_MEIPASS), sonst neben dem Skript
ICON_PATH = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))),
                         "icon.png")
# force=True: eigenes Datei-Log auch dann, wenn eine Bibliothek beim Import schon Logging eingerichtet hat
logging.basicConfig(filename=LOG_PATH, level=logging.DEBUG, force=True,
                    format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

# --- KONFIGURATION ---
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

# Alle Konfig-Werte: (Schluessel, Bezeichnung, Standardwert, geheim)
CONFIG_FIELDS = [
    ("email", "Anker-Account E-Mail", "", False),
    ("user_id", "User-ID", "", False),
    ("secret_key", "MQTT-Schlüssel (64 Hex-Zeichen)", "", True),
    ("region", "Region (eu / us)", "eu", False),
    ("printer_sn", "Seriennummer Drucker", "", False),
    ("printer_name", "Druckername", "AnkerMake M5C", False),
    ("printer_ip", "Drucker-IP (LAN)", "", False),
    ("p2p_duid", "P2P-DUID", "", False),
    ("user_name", "Absendername", "bridge", False),
    ("octoprint_host", "OctoPrint-Adresse", "127.0.0.1", False),
    ("octoprint_port", "OctoPrint-Port", "5000", False),
    ("octoprint_api_key", "OctoPrint-API-Key (optional)", "", True),
]
# Pflichtwerte fuer die MQTT-Verbindung
CONFIG_REQUIRED = ("email", "user_id", "secret_key", "printer_sn")
# Werte, die frueher fest im Code standen: bei bestehenden Configs einmalig uebernehmen
CA_CERT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "..", "eufybuild", "app", "src", "Release", "make-us.crt")

MQTT_AES_IV = b"3DPrintAnkerMake"

BROKER_MAP = {
    "eu": "make-mqtt-eu.ankermake.com",
    "us": "make-mqtt.ankermake.com",
}

# --- Farbschema (AnkerMake App) ---
BG_DARK = "#121212"
BG_CARD = "#1E1E1E"
BG_CARD_HOVER = "#2A2A2A"
TEXT_WHITE = "#FFFFFF"
TEXT_LIGHT = "#E0E0E0"
TEXT_GRAY = "#888888"
TEXT_DARK = "#555555"
ACCENT_GREEN = "#00C853"
ACCENT_GREEN_DIM = "#1B5E20"
ACCENT_RED = "#FF5252"
ACCENT_ORANGE = "#FF9800"
ACCENT_BLUE = "#2196F3"
BORDER_COLOR = "#333333"

STATUS_LABELS = {
    0: ("Inaktiv", "Bereit zum Drucken", ACCENT_GREEN),
    1: ("Druckt", "", ACCENT_BLUE),
    2: ("Pausiert", "Druck angehalten", ACCENT_ORANGE),
    4: ("Fertig", "Druck abgeschlossen", ACCENT_GREEN),
    8: ("Heizt auf", "Vorbereitung...", ACCENT_ORANGE),
}

POPUP_WIDTH = 380
# Anzeigename: Markennamen nur beschreibend verwenden ("für AnkerMake M5C")
APP_NAME = "M5C Print Bridge"
APP_TITLE = f"{APP_NAME} für AnkerMake M5C"
LOGO_WIDTH = 220      # Logo oben im Dashboard
POPUP_HEIGHT = 820    # 640 + Platz fuer das Logo


# ===================== Drucker-Status =====================

class PrinterState:
    """Speichert alle MQTT-Daten des Druckers."""

    def __init__(self):
        self.connected = False
        self.status = 0
        self.nozzle_temp = 0
        self.nozzle_target = 0
        self.bed_temp = 0
        self.bed_target = 0
        self.fan = 0
        self.speed = 0
        self.max_speed = 0
        self.print_name = ""
        self.print_progress = 0
        self.print_time = 0
        self.print_total_time = 0
        self.print_layer = 0
        self.print_total_layers = 0
        self.filament_used = 0
        self.file_transfer = False
        self.nozzle_type = 0
        self.is_leveled = False
        self.filament_type = []
        self.last_update = 0

    def update(self, cmd_type, data):
        """Verarbeitet eine MQTT-CommandType-Nachricht."""
        self.last_update = time.time()

        if cmd_type == 1000:
            self.status = data.get("value", 0)
        elif cmd_type == 1001:
            self.print_progress = data.get("progress", 0)
            self.print_time = data.get("time", 0)
            self.print_total_time = data.get("totalTime", 0)
            self.print_name = data.get("name", self.print_name)
            self.filament_used = data.get("filamentUsed", 0)
            self.speed = data.get("realSpeed", self.speed)
        elif cmd_type == 1003:
            self.nozzle_temp = data.get("currentTemp", 0)
            self.nozzle_target = data.get("targetTemp", 0)
        elif cmd_type == 1004:
            self.bed_temp = data.get("currentTemp", 0)
            self.bed_target = data.get("targetTemp", 0)
        elif cmd_type == 1005:
            self.fan = data.get("value", 0)
        elif cmd_type == 1006:
            self.speed = data.get("value", self.speed)
        elif cmd_type == 1028:
            self.connected = data.get("value", 0) == 1
        elif cmd_type == 1037:
            self.file_transfer = data.get("value", 0) == 1
        elif cmd_type == 1052:
            self.print_layer = data.get("real_print_layer", 0)
            self.print_total_layers = data.get("total_layer", 0)
        elif cmd_type == 1055:
            self.max_speed = data.get("max_print_speed", 0)
        elif cmd_type == 1072:
            self.is_leveled = data.get("isLeveled", False)
        elif cmd_type == 1093:
            self.nozzle_type = data.get("nozzle_type", 0)
        elif cmd_type == 1098:
            self.filament_type = data.get("filamentType", [])

    def temp_str(self, raw):
        """Centigrad-Rohwert in Grad-String."""
        return f"{raw / 100:.0f}"

    def progress_pct(self):
        """Fortschritt in Prozent."""
        return self.print_progress / 100

    def time_fmt(self, seconds):
        """Sekunden in h:mm Format."""
        if seconds <= 0:
            return "--:--"
        h = seconds // 3600
        m = (seconds % 3600) // 60
        return f"{h}:{m:02d}"


# ===================== MQTT-Verschluesselung =====================

def xor_checksum(data):
    result = 0
    for b in data:
        result ^= b
    return result


def mqtt_decrypt(payload, key):
    """MQTT-Payload entschluesseln."""
    if len(payload) < 2:
        return None
    raw = payload[:-1]
    for hdr_len in (24, 64, 16, 32, 48):
        encrypted = raw[hdr_len:]
        if len(encrypted) > 0 and len(encrypted) % 16 == 0:
            try:
                cipher = AES.new(key, AES.MODE_CBC, iv=MQTT_AES_IV)
                decrypted = unpad(cipher.decrypt(encrypted), 16)
                return json.loads(decrypted)
            except (ValueError, json.JSONDecodeError):
                continue
    return None


def mqtt_encrypt(data, key):
    """MQTT-Payload verschluesseln und mit MA-Header einrahmen."""
    json_bytes = json.dumps(data, separators=(",", ":")).encode("utf-8")
    cipher = AES.new(key, AES.MODE_CBC, iv=MQTT_AES_IV)
    encrypted = cipher.encrypt(pad(json_bytes, 16))

    # 64-Byte Header (Community-Projekt-Format, kompatibel mit M5/M5C)
    guid = str(uuid.uuid4()).encode("ascii")[:37].ljust(37, b"\x00")
    total_size = 64 + len(encrypted) + 1
    header = b"MA"
    header += struct.pack("<H", total_size)
    header += bytes([5, 1, 2, 5, ord("F")])  # m3-m7 Flags
    header += bytes([0xC0])                   # packet_type = Single
    header += struct.pack("<H", 0)            # packet_num
    header += struct.pack("<I", 0)            # time
    header += guid                            # device_guid (37 Bytes)
    header += b"\x00" * 11                    # Padding
    packet = header + encrypted
    return packet + bytes([xor_checksum(packet)])


# ===================== MQTT-Client =====================

class AnkerMQTT:
    """MQTT-Verbindung zum AnkerMake Drucker."""

    def __init__(self, config, state, on_update=None):
        self.config = config
        self.state = state
        self.on_update = on_update
        self.secret_key = unhexlify(config["secret_key"])
        self.client = None
        self._running = False
        self._mqtt_connected = False

    def start(self):
        self._running = True
        region = self.config.get("region", "eu")
        broker = BROKER_MAP.get(region, BROKER_MAP["eu"])
        sn = self.config["printer_sn"]

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        username = f"eufy_{self.config['user_id']}"
        self.client.username_pw_set(username, self.config["email"])

        if os.path.exists(CA_CERT):
            self.client.tls_set(ca_certs=CA_CERT, cert_reqs=ssl.CERT_REQUIRED)
        else:
            self.client.tls_set(cert_reqs=ssl.CERT_NONE)
            self.client.tls_insecure_set(True)

        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.on_disconnect = self._on_disconnect

        try:
            self.client.connect(broker, 8789, keepalive=30)
            self.client.loop_start()
        except Exception as e:
            print(f"MQTT Verbindung fehlgeschlagen: {e}")

    def send_command(self, command_data):
        """Verschluesselten MQTT-Befehl an den Drucker senden."""
        logging.debug(f"send_command aufgerufen: {command_data}")
        logging.debug(f"  client={self.client is not None}, mqtt_connected={self._mqtt_connected}")
        if not self.client or not self._mqtt_connected:
            logging.warning("MQTT nicht verbunden — Befehl verworfen")
            return False
        sn = self.config["printer_sn"]
        topic = f"/device/maker/{sn}/command"
        payload = mqtt_encrypt(command_data, self.secret_key)
        result = self.client.publish(topic, payload, qos=1)
        logging.debug(f"  publish rc={result.rc}, topic={topic}, payload_len={len(payload)}")
        try:
            result.wait_for_publish(timeout=5)
            logging.debug("  publish bestaetigt (PUBACK)")
        except Exception as e:
            logging.error(f"  publish fehlgeschlagen: {e}")
        return result.rc == 0

    # Werte aus AnkerNet-Plugin (DeviceObject::setPrintCtrl):
    # 2 = Pause, 3 = Fortsetzen, 4 = Stopp, 5 = Erneut drucken
    def print_pause(self):
        self._print_ctrl(2)

    def print_resume(self):
        self._print_ctrl(3)

    def print_stop(self):
        self._print_ctrl(4)

    def _print_ctrl(self, value):
        """Drucksteuerung im Studio-Format; ohne userId ignoriert der Drucker den Befehl."""
        self.send_command({
            "commandType": 1008,
            "value": value,
            "printMode": 1,
            "userName": self.config.get("user_name", "bridge"),
            "filePath": "",
            "userId": self.config["user_id"],
        })

    def stop(self):
        self._running = False
        if self.client:
            self.client.loop_stop()
            self.client.disconnect()

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc == 0:
            self._mqtt_connected = True
            sn = self.config["printer_sn"]
            client.subscribe(f"/phone/maker/{sn}/notice")
            client.subscribe(f"/phone/maker/{sn}/command/reply")
            client.subscribe(f"/phone/maker/{sn}/query/reply")
            self.state.connected = True
            if self.on_update:
                self.on_update()

    def _on_disconnect(self, client, userdata, flags, rc, properties=None):
        self._mqtt_connected = False
        self.state.connected = False
        if self.on_update:
            self.on_update()

    def _on_message(self, client, userdata, msg):
        data = mqtt_decrypt(msg.payload, self.secret_key)
        if data is None:
            return
        if "reply" in msg.topic:
            logging.debug(f"MQTT reply: {data}")
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and "commandType" in item:
                self.state.update(item["commandType"], item)
        if self.on_update:
            self.on_update()


# ===================== OctoPrint-Schnittstelle =====================

OCTOPRINT_VERSION = "1.10.0"
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
MAX_UPLOAD = 512 * 1024 * 1024


def safe_gcode_name(filename):
    """Nur Dateiname ohne Pfad, unkritische Zeichen, Endung .gcode."""
    name = os.path.basename((filename or "").replace("\\", "/"))
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .")
    if not name.lower().endswith(".gcode"):
        return None
    return name


def parse_multipart(content_type, body):
    """multipart/form-data in {feldname: (dateiname, bytes)} zerlegen."""
    msg = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body)
    fields = {}
    if not msg.is_multipart():
        return fields
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name:
            fields[name] = (part.get_filename(), part.get_payload(decode=True) or b"")
    return fields


# Statusseite fuer den Geraete-Tab von OrcaSlicer/PrusaSlicer (laedt http://host:port/)
STATUS_PAGE = """<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8"><title>{{APP_NAME}}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{margin:0;background:#121212;color:#e0e0e0;font-family:"Segoe UI",sans-serif}
main{max-width:520px;margin:0 auto;padding:24px}
header{text-align:center}header img{width:140px}
h1{font-size:18px;font-weight:600;margin:6px 0 20px;color:#fff}
.card{background:#1e1e1e;border-radius:10px;padding:16px 18px;margin-bottom:12px}
.row{display:flex;align-items:center;gap:10px}
.dot{width:12px;height:12px;border-radius:50%;background:#f44336;flex:none}
.big{font-size:20px;font-weight:600;color:#fff}.sub{color:#9e9e9e;font-size:13px;word-break:break-all}
.bar{height:8px;background:#333;border-radius:4px;overflow:hidden;margin:10px 0 6px}
.bar div{height:100%;width:0;background:#00c853;transition:width .5s}
.temps{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.t{font-size:26px;font-weight:600;color:#fff}.t small{font-size:13px;color:#9e9e9e;font-weight:400}
.btns{display:flex;gap:8px}
button{flex:1;border:0;border-radius:6px;padding:10px;font-size:14px;color:#fff;background:#2a2a2a;cursor:pointer}
button:hover{background:#333}button:disabled{opacity:.35;cursor:default}
#stop{background:#b71c1c}#msg{color:#9e9e9e;font-size:12px;text-align:center;margin-top:8px}
</style></head><body><main>
<header><img src="/bridge/logo.png" alt=""><h1>{{APP_NAME}}</h1></header>
<div class="card"><div class="row"><div class="dot" id="dot"></div>
<div><div class="big" id="label">Verbinde …</div><div class="sub" id="sub"></div></div></div></div>
<div class="card" id="job" hidden><div class="sub" id="name"></div>
<div class="bar"><div id="bar"></div></div>
<div class="row" style="justify-content:space-between"><span class="big" id="pct"></span>
<span class="sub" id="times"></span></div><div class="sub" id="layer"></div></div>
<div class="card temps"><div><div class="sub">Düse</div><div class="t" id="nozzle">--</div></div>
<div><div class="sub">Bett</div><div class="t" id="bed">--</div></div></div>
<div class="card btns"><button id="pause">⏸ Pause</button><button id="resume">▶ Fortsetzen</button>
<button id="stop">⏹ Stopp</button></div><div id="msg"></div>
</main><script>
const $=id=>document.getElementById(id);
const COLORS={0:"#00c853",1:"#2196f3",2:"#ff9800",4:"#00c853",8:"#ff9800"};
function temp(cur,target){return cur+"°C"+(target>0?" <small>→ "+target+"°C</small>":"");}
async function refresh(){
  try{
    const s=await (await fetch("/bridge/status",{cache:"no-store"})).json();
    $("label").textContent=s.connected?s.label:"Keine Verbindung zum Drucker";
    $("sub").textContent=s.connected?(s.printing?(s.printer||""):s.sub):"MQTT nicht verbunden";
    $("dot").style.background=s.connected?(COLORS[s.status]||"#9e9e9e"):"#f44336";
    $("job").hidden=!s.printing;
    $("name").textContent=s.name||"";
    $("bar").style.width=s.progress+"%";
    $("pct").textContent=s.progress.toFixed(1)+" %";
    $("times").textContent="Dauer "+s.elapsed+" · Rest "+s.remaining;
    $("layer").textContent=s.layers>0?"Layer "+s.layer+" / "+s.layers:"";
    $("nozzle").innerHTML=temp(s.nozzle,s.nozzle_target);
    $("bed").innerHTML=temp(s.bed,s.bed_target);
    $("pause").disabled=!(s.connected&&s.status==1);
    $("resume").disabled=!(s.connected&&s.status==2);
    $("stop").disabled=!(s.connected&&s.printing);
  }catch(e){$("label").textContent="Bridge nicht erreichbar";$("dot").style.background="#f44336";}
}
async function send(cmd,question){
  if(question&&!confirm(question))return;
  const r=await fetch("/bridge/control?cmd="+cmd,{method:"POST",headers:{"X-Bridge":"1"}});
  $("msg").textContent=r.ok?"Befehl gesendet: "+cmd:"Fehler beim Senden";
  setTimeout(refresh,1000);
}
$("pause").onclick=()=>send("pause");
$("resume").onclick=()=>send("resume");
$("stop").onclick=()=>send("stop","Druck wirklich abbrechen?");
refresh();setInterval(refresh,2000);
</script></body></html>
"""


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """HTTP-Server mit exklusivem Port: unter Windows erlaubt SO_REUSEADDR sonst
    mehreren Programmen denselben Port – Uploads landen dann beim falschen."""
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def acquire_single_instance():
    """Nur eine Bridge pro Benutzer: benannter Windows-Mutex. False, wenn schon eine laeuft."""
    if os.name != "nt":
        return True
    import ctypes
    kernel32 = ctypes.windll.kernel32
    acquire_single_instance.handle = kernel32.CreateMutexW(None, False, "Local\\M5CPrintBridge")
    return kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


class OctoPrintHandler(BaseHTTPRequestHandler):
    """Minimale OctoPrint-API fuer PrusaSlicer/OrcaSlicer ("Hochladen und drucken")."""
    app = None

    def log_message(self, fmt, *args):
        # pythonw hat kein stderr
        logging.debug("OctoPrint: " + fmt % args)

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        key = self.app.config.get("octoprint_api_key", "")
        if key and self.headers.get("X-Api-Key") != key:
            self._json(403, {"error": "Invalid API key"})
            return False
        return True

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _status_json(self):
        """Druckerstatus fuer die Statusseite (Geraete-Tab im Slicer)."""
        s = self.app.state
        label, sub, _color = STATUS_LABELS.get(s.status, ("Unbekannt", "", None))
        remaining = s.print_total_time - s.print_time if s.print_total_time > s.print_time else 0
        return {
            "connected": s.connected, "status": s.status, "label": label, "sub": sub,
            "printing": s.status in (1, 2, 8), "busy": self.app.is_busy(),
            "name": s.print_name, "progress": round(s.progress_pct(), 1),
            "elapsed": s.time_fmt(s.print_time), "remaining": s.time_fmt(remaining),
            "layer": s.print_layer, "layers": s.print_total_layers,
            "nozzle": s.temp_str(s.nozzle_temp), "nozzle_target": s.temp_str(s.nozzle_target),
            "bed": s.temp_str(s.bed_temp), "bed_target": s.temp_str(s.bed_target),
            "printer": self.app.config.get("printer_name", ""),
            # Diagnose: wohin die Bridge tatsaechlich loggt
            "log": [getattr(h, "baseFilename", type(h).__name__) for h in logging.getLogger().handlers],
        }

    def do_GET(self):
        path = self.path.split("?")[0]
        # Statusseite ohne API-Key: der Geraete-Tab des Slicers sendet keinen Key mit
        if path in ("/", "/index.html"):
            page = STATUS_PAGE.replace("{{APP_NAME}}", APP_NAME).encode("utf-8")
            self._send(200, page, "text/html; charset=utf-8")
            return
        if path == "/bridge/status":
            self._json(200, self._status_json())
            return
        if path == "/bridge/logo.png":
            try:
                with open(ICON_PATH, "rb") as f:
                    self._send(200, f.read(), "image/png")
            except OSError:
                self._json(404, {"error": "Not found"})
            return
        if not self._authorized():
            return
        if path == "/api/version":
            self._json(200, {"api": "0.1", "server": OCTOPRINT_VERSION,
                             "text": f"OctoPrint {OCTOPRINT_VERSION}"})
        elif path == "/api/server":
            self._json(200, {"version": OCTOPRINT_VERSION, "safemode": None})
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self):
        if self.path.split("?")[0] == "/bridge/control":
            # Eigener Header: fremde Webseiten koennen ihn ohne CORS-Freigabe nicht setzen
            if self.headers.get("X-Bridge") != "1":
                self._json(403, {"error": "Forbidden"})
                return
            cmd = self.path.split("cmd=")[-1] if "cmd=" in self.path else ""
            if cmd not in ("pause", "resume", "stop"):
                self._json(400, {"error": "Unknown command"})
                return
            logging.info(f"Statusseite: Befehl {cmd}")
            self.app._handle_command(cmd)
            self._json(200, {"ok": True})
            return
        if not self._authorized():
            return
        if self.path.split("?")[0] != "/api/files/local":
            self._json(404, {"error": "Not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_UPLOAD:
            self._json(413 if length > MAX_UPLOAD else 400, {"error": "Invalid upload size"})
            return
        fields = parse_multipart(self.headers.get("Content-Type", ""), self.rfile.read(length))
        filename, data = fields.get("file", (None, b""))
        name = safe_gcode_name(filename)
        if not name or not data:
            self._json(415, {"error": "Only .gcode files are supported"})
            return
        start_print = fields.get("print", (None, b""))[1].decode("utf-8", "ignore").strip().lower() == "true"
        if start_print and self.app.is_busy():
            self._json(409, {"error": "Printer is busy"})
            return

        os.makedirs(UPLOAD_DIR, exist_ok=True)
        path = os.path.join(UPLOAD_DIR, name)
        with open(path, "wb") as f:
            f.write(data)
        logging.info(f"OctoPrint-Upload: {name} ({len(data)} Bytes), drucken={start_print}")
        if start_print:
            self.app.submit_print(path)
        self._json(201, {"done": True, "files": {"local": {
            "name": name, "origin": "local",
            "refs": {"resource": f"http://{self.headers.get('Host', '')}/api/files/local/{name}"},
        }}})


# ===================== Popup-GUI =====================

class BridgePopup:
    """Popup-Fenster im AnkerMake App-Stil."""

    def __init__(self, root, state, config, on_command=None):
        self.root = root
        self.state = state
        self.config = config
        self.on_command = on_command
        self.popup = None
        self._drag_data = {"x": 0, "y": 0}
        self._update_job = None

    def toggle(self):
        if self.popup and self.popup.winfo_exists():
            self.close()
        else:
            self.show()

    def show(self):
        if self.popup and self.popup.winfo_exists():
            self.popup.lift()
            return

        self.popup = tk.Toplevel(self.root)
        self.popup.overrideredirect(True)
        self.popup.attributes("-topmost", True)
        self.popup.configure(bg=BG_DARK)
        self.popup.resizable(False, False)

        # Position: unten rechts, ueber der Taskbar
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        x = screen_w - POPUP_WIDTH - 12
        y = screen_h - POPUP_HEIGHT - 60
        self.popup.geometry(f"{POPUP_WIDTH}x{POPUP_HEIGHT}+{x}+{y}")

        self._build_ui()
        self._schedule_update()

        # Beim Klick ausserhalb schliessen
        self.popup.bind("<FocusOut>", lambda e: None)

    def close(self):
        if self._update_job:
            self.popup.after_cancel(self._update_job)
            self._update_job = None
        if self.popup:
            self.popup.destroy()
            self.popup = None

    @staticmethod
    def _load_logo(width):
        """Icon ohne transparenten Rand, auf Breite skaliert; None wenn nicht ladbar."""
        try:
            img = Image.open(ICON_PATH).convert("RGBA")
        except OSError:
            return None
        bbox = img.getchannel("A").point(lambda v: 255 if v > 40 else 0).getbbox()
        if bbox:
            img = img.crop(bbox)
        height = round(img.height * width / img.width)
        return ImageTk.PhotoImage(img.resize((width, height), Image.LANCZOS))

    def _build_ui(self):
        p = self.popup
        pad = 12

        # --- Titelleiste ---
        title_frame = tk.Frame(p, bg="#1A1A1A", height=40)
        title_frame.pack(fill=tk.X)
        title_frame.pack_propagate(False)

        dot = tk.Label(title_frame, text="●", fg=ACCENT_GREEN, bg="#1A1A1A",
                       font=("Segoe UI", 10))
        dot.pack(side=tk.LEFT, padx=(pad, 4))

        tk.Label(title_frame, text=APP_NAME, fg=TEXT_WHITE, bg="#1A1A1A",
                 font=("Segoe UI Semibold", 11)).pack(side=tk.LEFT)

        close_btn = tk.Label(title_frame, text="✕", fg=TEXT_GRAY, bg="#1A1A1A",
                             font=("Segoe UI", 12), cursor="hand2")
        close_btn.pack(side=tk.RIGHT, padx=pad)
        close_btn.bind("<Button-1>", lambda e: self.close())

        # Titelleiste ziehbar
        title_frame.bind("<Button-1>", self._start_drag)
        title_frame.bind("<B1-Motion>", self._do_drag)

        # --- Trennlinie ---
        tk.Frame(p, bg=BORDER_COLOR, height=1).pack(fill=tk.X)

        # --- Scrollbarer Content ---
        content = tk.Frame(p, bg=BG_DARK)
        content.pack(fill=tk.BOTH, expand=True, padx=pad, pady=(pad, 0))

        # Logo gross oben (Referenz halten, sonst raeumt Tk das Bild weg)
        self._logo_img = self._load_logo(LOGO_WIDTH)
        if self._logo_img:
            tk.Label(content, image=self._logo_img, bg=BG_DARK).pack(pady=(0, 8))

        # Druckername
        name = self.config.get("printer_name", "AnkerMake M5C")
        tk.Label(content, text=name, fg=TEXT_WHITE, bg=BG_DARK,
                 font=("Segoe UI Semibold", 13), anchor="w").pack(fill=tk.X)

        tk.Frame(content, bg=BORDER_COLOR, height=1).pack(fill=tk.X, pady=(6, 10))

        # --- Status-Karte ---
        self.status_frame = self._make_card(content, "Status")
        self.status_dot = tk.Label(self.status_frame, text="●", fg=ACCENT_GREEN,
                                   bg=BG_CARD, font=("Segoe UI", 14))
        self.status_dot.pack(side=tk.LEFT, padx=(0, 8))

        status_text_frame = tk.Frame(self.status_frame, bg=BG_CARD)
        status_text_frame.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.status_label = tk.Label(status_text_frame, text="Verbinde...", fg=TEXT_WHITE,
                                     bg=BG_CARD, font=("Segoe UI Semibold", 12), anchor="w")
        self.status_label.pack(fill=tk.X)
        self.status_sub = tk.Label(status_text_frame, text="", fg=TEXT_GRAY,
                                   bg=BG_CARD, font=("Segoe UI", 9), anchor="w")
        self.status_sub.pack(fill=tk.X)

        # --- Temperatur-Karten ---
        tk.Label(content, text="Kontrolle", fg=TEXT_GRAY, bg=BG_DARK,
                 font=("Segoe UI", 9), anchor="w").pack(fill=tk.X, pady=(10, 4))

        temp_row = tk.Frame(content, bg=BG_DARK)
        temp_row.pack(fill=tk.X)
        temp_row.columnconfigure(0, weight=1)
        temp_row.columnconfigure(1, weight=1)

        # Duese
        nozzle_card = tk.Frame(temp_row, bg=BG_CARD, padx=12, pady=10)
        nozzle_card.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        self.nozzle_val = tk.Label(nozzle_card, text="--", fg=TEXT_WHITE, bg=BG_CARD,
                                   font=("Segoe UI Light", 32), anchor="w")
        self.nozzle_val.pack(fill=tk.X)
        self.nozzle_unit = tk.Label(nozzle_card, text="°C", fg=TEXT_GRAY, bg=BG_CARD,
                                    font=("Segoe UI", 10), anchor="w")
        self.nozzle_unit.place(relx=0.75, rely=0.15)
        tk.Label(nozzle_card, text="Düse", fg=TEXT_GRAY, bg=BG_CARD,
                 font=("Segoe UI", 10), anchor="w").pack(fill=tk.X)
        self.nozzle_target_lbl = tk.Label(nozzle_card, text="--", fg=TEXT_DARK, bg=BG_CARD,
                                          font=("Segoe UI", 9), anchor="w")
        self.nozzle_target_lbl.pack(fill=tk.X)

        # Heizbett
        bed_card = tk.Frame(temp_row, bg=BG_CARD, padx=12, pady=10)
        bed_card.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        self.bed_val = tk.Label(bed_card, text="--", fg=TEXT_WHITE, bg=BG_CARD,
                                font=("Segoe UI Light", 32), anchor="w")
        self.bed_val.pack(fill=tk.X)
        self.bed_unit = tk.Label(bed_card, text="°C", fg=TEXT_GRAY, bg=BG_CARD,
                                 font=("Segoe UI", 10), anchor="w")
        self.bed_unit.place(relx=0.75, rely=0.15)
        tk.Label(bed_card, text="Heizbett", fg=TEXT_GRAY, bg=BG_CARD,
                 font=("Segoe UI", 10), anchor="w").pack(fill=tk.X)
        self.bed_target_lbl = tk.Label(bed_card, text="--", fg=TEXT_DARK, bg=BG_CARD,
                                       font=("Segoe UI", 9), anchor="w")
        self.bed_target_lbl.pack(fill=tk.X)

        # --- Druck-Info (anfangs versteckt) ---
        self.print_frame = tk.Frame(content, bg=BG_DARK)
        self.print_frame.pack(fill=tk.X, pady=(10, 0))

        self.print_card = tk.Frame(self.print_frame, bg=BG_CARD, padx=12, pady=10)
        self.print_card.pack(fill=tk.X)

        self.print_name_lbl = tk.Label(self.print_card, text="", fg=TEXT_WHITE, bg=BG_CARD,
                                       font=("Segoe UI Semibold", 10), anchor="w",
                                       wraplength=POPUP_WIDTH - 60)
        self.print_name_lbl.pack(fill=tk.X)

        # Fortschrittsbalken
        bar_frame = tk.Frame(self.print_card, bg="#333333", height=6)
        bar_frame.pack(fill=tk.X, pady=(8, 4))
        bar_frame.pack_propagate(False)
        self.progress_bar = tk.Frame(bar_frame, bg=ACCENT_GREEN, height=6)
        self.progress_bar.place(relx=0, rely=0, relwidth=0, relheight=1)

        self.progress_lbl = tk.Label(self.print_card, text="0%", fg=ACCENT_GREEN, bg=BG_CARD,
                                     font=("Segoe UI Semibold", 10), anchor="e")
        self.progress_lbl.pack(fill=tk.X)

        # Detail-Zeilen
        detail_frame = tk.Frame(self.print_card, bg=BG_CARD)
        detail_frame.pack(fill=tk.X, pady=(4, 0))

        self.time_lbl = tk.Label(detail_frame, text="", fg=TEXT_GRAY, bg=BG_CARD,
                                 font=("Segoe UI", 9), anchor="w")
        self.time_lbl.pack(fill=tk.X)
        self.layer_lbl = tk.Label(detail_frame, text="", fg=TEXT_GRAY, bg=BG_CARD,
                                  font=("Segoe UI", 9), anchor="w")
        self.layer_lbl.pack(fill=tk.X)
        self.speed_lbl = tk.Label(detail_frame, text="", fg=TEXT_GRAY, bg=BG_CARD,
                                  font=("Segoe UI", 9), anchor="w")
        self.speed_lbl.pack(fill=tk.X)

        # --- Drucksteuerung (nur sichtbar beim Drucken) ---
        self.ctrl_frame = tk.Frame(content, bg=BG_DARK)
        self.ctrl_frame.pack(fill=tk.X, pady=(8, 0))

        ctrl_card = tk.Frame(self.ctrl_frame, bg=BG_CARD, padx=10, pady=8)
        ctrl_card.pack(fill=tk.X)
        ctrl_card.columnconfigure(0, weight=1)
        ctrl_card.columnconfigure(1, weight=1)
        ctrl_card.columnconfigure(2, weight=1)

        self.pause_btn = tk.Label(ctrl_card, text="⏸ Pause", fg=TEXT_WHITE,
                                   bg=ACCENT_BLUE, font=("Segoe UI Semibold", 10),
                                   cursor="hand2", pady=6, anchor="center")
        self.pause_btn.grid(row=0, column=0, sticky="ew", padx=(0, 3))
        self.pause_btn.bind("<Button-1>", lambda e: self._on_pause())

        self.resume_btn = tk.Label(ctrl_card, text="▶ Weiter", fg=TEXT_WHITE,
                                    bg=ACCENT_GREEN, font=("Segoe UI Semibold", 10),
                                    cursor="hand2", pady=6, anchor="center")
        self.resume_btn.grid(row=0, column=1, sticky="ew", padx=3)
        self.resume_btn.bind("<Button-1>", lambda e: self._on_resume())

        self.stop_btn = tk.Label(ctrl_card, text="⏹ Stopp", fg=TEXT_WHITE,
                                  bg=ACCENT_RED, font=("Segoe UI Semibold", 10),
                                  cursor="hand2", pady=6, anchor="center")
        self.stop_btn.grid(row=0, column=2, sticky="ew", padx=(3, 0))
        self.stop_btn.bind("<Button-1>", lambda e: self._on_stop())

        # --- Luefter/Speed-Zeile ---
        self.info_frame = tk.Frame(content, bg=BG_DARK)
        self.info_frame.pack(fill=tk.X, pady=(10, 0))

        info_card = tk.Frame(self.info_frame, bg=BG_CARD, padx=12, pady=8)
        info_card.pack(fill=tk.X)
        info_card.columnconfigure(0, weight=1)
        info_card.columnconfigure(1, weight=1)
        info_card.columnconfigure(2, weight=1)

        self.fan_lbl = self._mini_stat(info_card, "Lüfter", "--", 0)
        self.speed_stat = self._mini_stat(info_card, "Speed", "--", 1)
        self.filament_lbl = self._mini_stat(info_card, "Filament", "--", 2)

        # --- Senden-Button ---
        btn_frame = tk.Frame(p, bg=BG_DARK, padx=pad, pady=pad)
        btn_frame.pack(fill=tk.X, side=tk.BOTTOM)

        self.send_btn = tk.Label(btn_frame, text="An Drucker senden", fg=TEXT_WHITE,
                                  bg=ACCENT_GREEN, font=("Segoe UI Semibold", 12),
                                  cursor="hand2", pady=10, anchor="center")
        self.send_btn.pack(fill=tk.X)
        self.send_btn.bind("<Button-1>", lambda e: self._on_send())

    def _make_card(self, parent, title):
        tk.Label(parent, text=title, fg=TEXT_GRAY, bg=BG_DARK,
                 font=("Segoe UI", 9), anchor="w").pack(fill=tk.X, pady=(0, 4))
        card = tk.Frame(parent, bg=BG_CARD, padx=12, pady=10)
        card.pack(fill=tk.X)
        return card

    def _mini_stat(self, parent, label, value, col):
        frame = tk.Frame(parent, bg=BG_CARD)
        frame.grid(row=0, column=col, sticky="nsew")
        val = tk.Label(frame, text=value, fg=TEXT_WHITE, bg=BG_CARD,
                       font=("Segoe UI", 11), anchor="center")
        val.pack()
        tk.Label(frame, text=label, fg=TEXT_DARK, bg=BG_CARD,
                 font=("Segoe UI", 8), anchor="center").pack()
        return val

    def _start_drag(self, event):
        self._drag_data["x"] = event.x
        self._drag_data["y"] = event.y

    def _do_drag(self, event):
        x = self.popup.winfo_x() + event.x - self._drag_data["x"]
        y = self.popup.winfo_y() + event.y - self._drag_data["y"]
        self.popup.geometry(f"+{x}+{y}")

    def _on_pause(self):
        if self.on_command:
            self.on_command("pause", None)

    def _on_resume(self):
        if self.on_command:
            self.on_command("resume", None)

    def _on_stop(self):
        if self.on_command:
            self.on_command("stop", None)

    def _on_send(self):
        path = filedialog.askopenfilename(
            title="GCode-Datei waehlen",
            filetypes=[("GCode", "*.gcode"), ("Alle Dateien", "*.*")]
        )
        if not path:
            return
        if self.on_command:
            self.on_command("send_file", path)

    def show_transfer_status(self, text, color=ACCENT_GREEN):
        """Transfer-Fortschritt im Senden-Button anzeigen."""
        if self.popup and self.popup.winfo_exists():
            self.popup.after(0, lambda: self._update_send_btn(text, color))

    def _update_send_btn(self, text, color):
        if hasattr(self, "send_btn") and self.send_btn.winfo_exists():
            self.send_btn.config(text=text, bg=color)

    def _schedule_update(self):
        if self.popup and self.popup.winfo_exists():
            self._refresh()
            self._update_job = self.popup.after(1000, self._schedule_update)

    def _refresh(self):
        """Aktualisiert alle Anzeigeelemente."""
        s = self.state

        # Status
        status_info = STATUS_LABELS.get(s.status, ("Unbekannt", "", TEXT_GRAY))
        self.status_label.config(text=status_info[0])
        sub = status_info[1]
        if s.status == 1 and s.print_name:
            sub = s.print_name
        self.status_sub.config(text=sub)
        color = status_info[2] if s.connected else ACCENT_RED
        self.status_dot.config(fg=color)

        # Temperaturen
        nozzle = s.temp_str(s.nozzle_temp)
        bed = s.temp_str(s.bed_temp)
        self.nozzle_val.config(text=nozzle)
        self.bed_val.config(text=bed)

        nt = f"→ {s.temp_str(s.nozzle_target)}°C" if s.nozzle_target > 0 else "--"
        bt = f"→ {s.temp_str(s.bed_target)}°C" if s.bed_target > 0 else "--"
        self.nozzle_target_lbl.config(text=nt)
        self.bed_target_lbl.config(text=bt)

        # Farbe je nach Heiz-Status
        if s.nozzle_target > 0 and s.nozzle_temp < s.nozzle_target:
            self.nozzle_val.config(fg=ACCENT_ORANGE)
        elif s.nozzle_temp > 5000:
            self.nozzle_val.config(fg=ACCENT_RED)
        else:
            self.nozzle_val.config(fg=TEXT_WHITE)

        if s.bed_target > 0 and s.bed_temp < s.bed_target:
            self.bed_val.config(fg=ACCENT_ORANGE)
        elif s.bed_temp > 8000:
            self.bed_val.config(fg=ACCENT_RED)
        else:
            self.bed_val.config(fg=TEXT_WHITE)

        # Druck-Info + Steuerung
        is_printing = s.status in (1, 2, 8)
        if is_printing:
            self.print_name_lbl.config(text=s.print_name or "Unbekannt")
            pct = s.progress_pct()
            self.progress_bar.place(relwidth=max(0.01, pct / 100))
            self.progress_lbl.config(text=f"{pct:.1f}%")

            elapsed = s.time_fmt(s.print_time)
            remaining = s.time_fmt(s.print_total_time - s.print_time
                                    if s.print_total_time > s.print_time else 0)
            self.time_lbl.config(text=f"Dauer: {elapsed}  ·  Restzeit: {remaining}")

            if s.print_total_layers > 0:
                self.layer_lbl.config(text=f"Layer: {s.print_layer} / {s.print_total_layers}")
            else:
                self.layer_lbl.config(text="")

            if s.speed > 0:
                self.speed_lbl.config(text=f"Geschwindigkeit: {s.speed} mm/s")
            else:
                self.speed_lbl.config(text="")

            # Pack-Reihenfolge sicherstellen: print, ctrl, info
            if not self.print_frame.winfo_ismapped():
                self.print_frame.pack_forget()
                self.ctrl_frame.pack_forget()
                self.info_frame.pack_forget()
                self.print_frame.pack(fill=tk.X, pady=(10, 0))
                self.ctrl_frame.pack(fill=tk.X, pady=(8, 0))
                self.info_frame.pack(fill=tk.X, pady=(10, 0))
        else:
            self.print_frame.pack_forget()
            self.ctrl_frame.pack_forget()

        # Mini-Stats
        fan_pct = f"{s.fan}%" if s.fan > 0 else "Aus"
        self.fan_lbl.config(text=fan_pct)

        speed_txt = f"{s.speed}" if s.speed > 0 else "--"
        self.speed_stat.config(text=speed_txt)

        filament = f"{s.filament_used:.1f}m" if s.filament_used > 0 else "--"
        self.filament_lbl.config(text=filament)

    def update_from_mqtt(self):
        """Thread-sicherer Update-Trigger."""
        if self.popup and self.popup.winfo_exists():
            self.popup.after(0, self._refresh)


# ===================== Hauptklasse =====================

class BridgeTool:
    """Tray-App mit MQTT-Monitoring."""

    def __init__(self):
        self.config = self._load_config()
        self.state = PrinterState()
        self.mqtt_client = None
        self.popup = None
        self.tray_icon = None
        self.root = None
        self.octoprint_server = None
        self._transfer_lock = threading.Lock()
        self._settings_win = None

    def _load_config(self):
        """Config laden; fehlt die Datei oder fehlen Werte, werden sie (leer) angelegt."""
        config = {}
        exists = os.path.exists(CONFIG_PATH)
        if exists:
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    config = json.load(f)
            except (OSError, ValueError) as e:
                # Kaputte Datei nicht ueberschreiben, sondern beiseitelegen
                logging.error(f"config.json unlesbar ({e}), lege neue an")
                os.replace(CONFIG_PATH, CONFIG_PATH + ".defekt")
                exists = False
        changed = not exists
        for key, _label, default, _secret in CONFIG_FIELDS:
            if key not in config:
                config[key] = default
                changed = True
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        if changed:
            self._save_config(config)
            logging.info(f"Konfiguration angelegt/ergaenzt: {CONFIG_PATH}")
        return config

    def _save_config(self, config):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)

    def _config_complete(self):
        return all(str(self.config.get(k, "")).strip() for k in CONFIG_REQUIRED)

    def _open_settings(self, icon=None, item=None):
        """Einstellungen aus dem Tray-Menue (laeuft im Tk-Thread)."""
        self.root.after(0, self._show_settings)

    def _show_settings(self):
        """Fenster zum Bearbeiten aller Config-Werte."""
        if self._settings_win and self._settings_win.winfo_exists():
            self._settings_win.lift()
            self._settings_win.focus_force()
            return
        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title(f"{APP_NAME} – Einstellungen")
        win.configure(bg=BG_DARK)
        win.resizable(False, False)
        win.attributes("-topmost", True)

        tk.Label(win, text="Einstellungen", fg=TEXT_WHITE, bg=BG_DARK,
                 font=("Segoe UI Semibold", 14)).grid(row=0, column=0, columnspan=2,
                                                      sticky="w", padx=20, pady=(16, 4))
        tk.Label(win, text=CONFIG_PATH, fg=TEXT_DARK, bg=BG_DARK,
                 font=("Segoe UI", 8)).grid(row=1, column=0, columnspan=2,
                                            sticky="w", padx=20, pady=(0, 10))

        # --- Werte automatisch ermitteln ---
        auto = tk.Frame(win, bg=BG_DARK)
        auto.grid(row=2, column=0, columnspan=2, sticky="we", padx=20, pady=(0, 10))
        status_lbl = tk.Label(win, text="", fg=TEXT_GRAY, bg=BG_DARK, font=("Segoe UI", 9),
                              wraplength=520, justify="left")

        def set_status(text, color=TEXT_GRAY):
            if status_lbl.winfo_exists():
                status_lbl.configure(text=text, fg=color)

        def fill(values):
            """Gefundene Werte in die Felder uebernehmen (leere Werte ueberspringen)."""
            for k, v in values.items():
                if k in vars_ and v not in (None, ""):
                    vars_[k].set(str(v))

        def auto_btn(text, command):
            tk.Button(auto, text=text, command=command, bg=BG_CARD, fg=TEXT_LIGHT,
                      activebackground=BG_CARD_HOVER, activeforeground=TEXT_WHITE,
                      font=("Segoe UI", 9), relief=tk.FLAT, cursor="hand2",
                      padx=10, pady=3).pack(side=tk.LEFT, padx=(0, 6))

        auto_btn("Vom Anker-Konto abrufen…",
                 lambda: self._cloud_login_dialog(win, vars_, fill, set_status))
        auto_btn("Im LAN suchen", lambda: self._fill_from_lan(win, vars_, fill, set_status))
        auto_btn("Aus Studio übernehmen", lambda: self._fill_from_studio(win, fill, set_status))

        vars_ = {}
        secret_entries = []
        for i, (key, label, _default, secret) in enumerate(CONFIG_FIELDS, start=3):
            tk.Label(win, text=label, fg=TEXT_GRAY, bg=BG_DARK,
                     font=("Segoe UI", 10)).grid(row=i, column=0, sticky="w",
                                                 padx=(20, 10), pady=3)
            var = tk.StringVar(value=str(self.config.get(key, "")))
            entry = tk.Entry(win, textvariable=var, width=46, font=("Segoe UI", 10),
                             bg=BG_CARD, fg=TEXT_WHITE, insertbackground=TEXT_WHITE,
                             relief=tk.FLAT, bd=4, show="•" if secret else "")
            entry.grid(row=i, column=1, sticky="we", padx=(0, 20), pady=3)
            vars_[key] = var
            if secret:
                secret_entries.append(entry)

        row = len(CONFIG_FIELDS) + 3
        show_var = tk.BooleanVar(value=False)

        def toggle_secret():
            for e in secret_entries:
                e.configure(show="" if show_var.get() else "•")

        tk.Checkbutton(win, text="Geheime Werte anzeigen", variable=show_var,
                       command=toggle_secret, fg=TEXT_GRAY, bg=BG_DARK,
                       selectcolor=BG_CARD, activebackground=BG_DARK,
                       activeforeground=TEXT_WHITE, font=("Segoe UI", 9)
                       ).grid(row=row, column=1, sticky="w", pady=(4, 0))

        status_lbl.grid(row=row + 1, column=0, columnspan=2, sticky="w", padx=20)
        error_lbl = tk.Label(win, text="", fg=ACCENT_RED, bg=BG_DARK,
                             font=("Segoe UI", 9), wraplength=520, justify="left")
        error_lbl.grid(row=row + 2, column=0, columnspan=2, sticky="w", padx=20)

        def save():
            new = {k: v.get().strip() for k, v in vars_.items()}
            err = self._validate_config(new)
            if err:
                error_lbl.configure(text=err)
                return
            new["octoprint_port"] = int(new["octoprint_port"])
            self._apply_config(new)
            win.destroy()

        btns = tk.Frame(win, bg=BG_DARK)
        btns.grid(row=row + 3, column=0, columnspan=2, sticky="e", padx=20, pady=(8, 16))
        tk.Button(btns, text="Abbrechen", command=win.destroy, bg=BG_CARD, fg=TEXT_LIGHT,
                  font=("Segoe UI", 10), relief=tk.FLAT, cursor="hand2",
                  padx=14, pady=4).pack(side=tk.RIGHT, padx=(8, 0))
        tk.Button(btns, text="Speichern", command=save, bg=ACCENT_GREEN, fg=TEXT_WHITE,
                  font=("Segoe UI Semibold", 10), relief=tk.FLAT, cursor="hand2",
                  padx=14, pady=4).pack(side=tk.RIGHT)
        win.bind("<Return>", lambda e: save())
        win.bind("<Escape>", lambda e: win.destroy())
        win.focus_force()

    # --- Einstellungen automatisch ausfuellen ---

    def _run_bg(self, work, done):
        """work() im Hintergrund ausfuehren, danach done(ergebnis, fehler) im Tk-Thread."""
        def runner():
            try:
                result, error = work(), None
            except Exception as e:  # Fehler wird im Fenster angezeigt
                result, error = None, e
            self.root.after(0, lambda: done(result, error))
        threading.Thread(target=runner, daemon=True).start()

    def _choose(self, parent, title, options, on_pick):
        """Auswahlliste; on_pick(index) nach Doppelklick oder „Übernehmen“."""
        dlg = tk.Toplevel(parent)
        dlg.title(title)
        dlg.configure(bg=BG_DARK)
        dlg.transient(parent)
        dlg.attributes("-topmost", True)
        tk.Label(dlg, text=title, fg=TEXT_WHITE, bg=BG_DARK,
                 font=("Segoe UI Semibold", 11)).pack(anchor="w", padx=16, pady=(12, 6))
        lb = tk.Listbox(dlg, width=60, height=min(len(options), 8), bg=BG_CARD, fg=TEXT_WHITE,
                        selectbackground=ACCENT_GREEN_DIM, relief=tk.FLAT,
                        font=("Segoe UI", 10), activestyle="none")
        for option in options:
            lb.insert(tk.END, option)
        lb.selection_set(0)
        lb.pack(padx=16, fill=tk.X)

        def ok(_event=None):
            sel = lb.curselection()
            if sel:
                dlg.destroy()
                on_pick(sel[0])

        lb.bind("<Double-Button-1>", ok)
        dlg.bind("<Return>", ok)
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        tk.Button(dlg, text="Übernehmen", command=ok, bg=ACCENT_GREEN, fg=TEXT_WHITE,
                  font=("Segoe UI Semibold", 10), relief=tk.FLAT, cursor="hand2",
                  padx=14, pady=3).pack(anchor="e", padx=16, pady=12)
        dlg.focus_force()

    def _fill_from_lan(self, win, vars_, fill, set_status):
        """Drucker-IP und P2P-DUID per LAN-Broadcast ermitteln."""
        set_status("Suche Drucker im LAN …")

        def done(found, err):
            if err:
                set_status(f"LAN-Suche fehlgeschlagen: {err}", ACCENT_RED)
                return
            if not found:
                set_status("Kein Gerät gefunden. Ist der Drucker an und im selben Netz?",
                           ACCENT_ORANGE)
                return
            # Bekannte DUID bevorzugen, sonst nur Drucker (DUID-Praefix mit „AKM“)
            duid = vars_["p2p_duid"].get().strip()
            printers = ([f for f in found if f[1] == duid]
                        or [f for f in found if "AKM" in f[1].split("-")[0]] or found)

            def apply(i):
                ip, d = printers[i]
                fill({"printer_ip": ip, "p2p_duid": d})
                set_status(f"Übernommen: {ip} / {d} – bitte speichern.", ACCENT_GREEN)

            if len(printers) == 1:
                apply(0)
            else:
                self._choose(win, "Drucker auswählen", [f"{ip}    {d}" for ip, d in printers],
                             apply)

        self._run_bg(lan_search, done)

    def _fill_from_studio(self, win, fill, set_status):
        """User-ID und Seriennummer aus den Dateien des eufyMake/AnkerMake Studios lesen."""
        values, serials = {}, []
        for profile in glob.glob(os.path.join(os.environ.get("APPDATA", ""), "*Studio Profile")):
            for ini in sorted(glob.glob(os.path.join(profile, "*Studio_*.ini"))):
                with open(ini, encoding="utf-8", errors="replace") as f:
                    m = re.search(r"^user_id\s*=\s*([0-9a-f]{40})\s*$", f.read(), re.M)
                if m:
                    values["user_id"] = m.group(1)
            diag = os.path.join(profile, "diagnostics")
            if os.path.isdir(diag):
                serials += [d for d in os.listdir(diag) if re.fullmatch(r"[A-Z0-9]{16}", d)]
        serials = sorted(set(serials))
        if not values and not serials:
            set_status("Keine Studio-Daten gefunden (Studio installiert und angemeldet?).",
                       ACCENT_ORANGE)
            return

        def apply(sn=None):
            fill({**values, "printer_sn": sn})
            set_status("Aus Studio übernommen: User-ID"
                       + (f", Seriennummer {sn}" if sn else "")
                       + ". MQTT-Schlüssel gibt es nur über das Anker-Konto.", ACCENT_GREEN)

        if len(serials) > 1:
            self._choose(win, "Drucker auswählen", serials, lambda i: apply(serials[i]))
        else:
            apply(serials[0] if serials else None)

    def _cloud_login_dialog(self, win, vars_, fill, set_status):
        """Anker-Login: holt User-ID, MQTT-Schlüssel und Druckerdaten. Passwort wird nicht gespeichert."""
        dlg = tk.Toplevel(win)
        dlg.title("Anker-Konto")
        dlg.configure(bg=BG_DARK)
        dlg.resizable(False, False)
        dlg.transient(win)
        dlg.attributes("-topmost", True)

        def label(text, size=10, color=TEXT_GRAY, **grid):
            lbl = tk.Label(dlg, text=text, fg=color, bg=BG_DARK, font=("Segoe UI", size),
                           wraplength=380, justify="left")
            lbl.pack(anchor="w", padx=20, **grid)
            return lbl

        def entry(var, show=""):
            e = tk.Entry(dlg, textvariable=var, width=40, font=("Segoe UI", 10), bg=BG_CARD,
                         fg=TEXT_WHITE, insertbackground=TEXT_WHITE, relief=tk.FLAT, bd=4,
                         show=show)
            e.pack(fill=tk.X, padx=20, pady=(2, 8))
            return e

        tk.Label(dlg, text="Vom Anker-Konto abrufen", fg=TEXT_WHITE, bg=BG_DARK,
                 font=("Segoe UI Semibold", 13)).pack(anchor="w", padx=20, pady=(16, 2))
        label("Das Passwort wird nur für die Anmeldung verwendet und nicht gespeichert.", 9,
              TEXT_DARK, pady=(0, 10))
        label("E-Mail")
        email_var = tk.StringVar(value=vars_["email"].get())
        email_entry = entry(email_var)
        label("Passwort")
        pw_var = tk.StringVar()
        pw_entry = entry(pw_var, show="•")

        # Captcha (nur sichtbar, wenn der Server eines verlangt)
        captcha = {"id": ""}
        captcha_frame = tk.Frame(dlg, bg=BG_DARK)
        captcha_img_lbl = tk.Label(captcha_frame, bg=BG_DARK)
        captcha_img_lbl.pack(anchor="w")
        answer_var = tk.StringVar()
        tk.Entry(captcha_frame, textvariable=answer_var, width=20, font=("Segoe UI", 10),
                 bg=BG_CARD, fg=TEXT_WHITE, insertbackground=TEXT_WHITE, relief=tk.FLAT,
                 bd=4).pack(anchor="w", pady=(4, 8))

        msg = label("", 9)
        btn = tk.Button(dlg, text="Anmelden", bg=ACCENT_GREEN, fg=TEXT_WHITE,
                        font=("Segoe UI Semibold", 10), relief=tk.FLAT, cursor="hand2",
                        padx=14, pady=4)
        btn.pack(anchor="e", padx=20, pady=(4, 16))

        def show_captcha(data):
            captcha["id"] = data.get("captcha_id", "")
            raw = str(data.get("item") or data.get("captcha_img") or "")
            try:
                img = Image.open(io.BytesIO(base64.b64decode(raw.split(",")[-1])))
                captcha["img"] = ImageTk.PhotoImage(img)  # Referenz halten
                captcha_img_lbl.configure(image=captcha["img"])
            except Exception:
                captcha_img_lbl.configure(text="(Captcha-Bild nicht darstellbar)", fg=TEXT_GRAY)
            captcha_frame.pack(anchor="w", padx=20, before=msg)

        def login(_event=None):
            email, password = email_var.get().strip(), pw_var.get()
            if not email or not password:
                msg.configure(text="Bitte E-Mail und Passwort eingeben.", fg=ACCENT_ORANGE)
                return
            btn.configure(state=tk.DISABLED)
            msg.configure(text="Melde an …", fg=TEXT_GRAY)
            cloud = AnkerCloud(vars_["region"].get().strip() or "eu")
            answer = answer_var.get().strip()

            def work():
                cloud.login(email, password, captcha["id"], answer)
                return cloud.printers()

            def done(printers, err):
                if not dlg.winfo_exists():
                    return
                btn.configure(state=tk.NORMAL)
                if isinstance(err, CaptchaRequired):
                    show_captcha(err.data)
                    msg.configure(text="Bitte die Zeichen aus dem Bild eingeben.",
                                  fg=ACCENT_ORANGE)
                    return
                if err:
                    logging.warning(f"Anker-Login fehlgeschlagen: {err}")
                    msg.configure(text=f"Anmeldung fehlgeschlagen: {err}", fg=ACCENT_RED)
                    return
                pw_var.set("")
                if not printers:
                    msg.configure(text="Angemeldet, aber kein Drucker im Konto gefunden.",
                                  fg=ACCENT_ORANGE)
                    return
                account = {"email": cloud.email, "user_id": cloud.user_id,
                           "region": cloud.region}

                def apply(i):
                    p = printers[i]
                    fill({**account, **{k: v for k, v in p.items() if k != "model"}})
                    set_status(f"Vom Konto übernommen: {p['printer_name']} ({p['printer_sn']})"
                               " – bitte speichern.", ACCENT_GREEN)

                dlg.destroy()
                if len(printers) == 1:
                    apply(0)
                else:
                    self._choose(win, "Drucker auswählen",
                                 [f"{p['printer_name']}  ({p['printer_sn']})" for p in printers],
                                 apply)

            self._run_bg(work, done)

        btn.configure(command=login)
        dlg.bind("<Return>", login)
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        (pw_entry if email_var.get() else email_entry).focus_force()

    @staticmethod
    def _validate_config(new):
        """Fehlertext oder None. Leere Pflichtfelder sind erlaubt (dann kein MQTT)."""
        key = new["secret_key"]
        if key and not re.fullmatch(r"[0-9a-fA-F]{64}", key):
            return "MQTT-Schlüssel muss aus 64 Hex-Zeichen bestehen."
        if new["region"] not in BROKER_MAP:
            return f"Region muss eine von {', '.join(BROKER_MAP)} sein."
        if not new["octoprint_port"].isdigit() or not 0 < int(new["octoprint_port"]) < 65536:
            return "OctoPrint-Port muss eine Zahl zwischen 1 und 65535 sein."
        if new["printer_ip"] and not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", new["printer_ip"]):
            return "Drucker-IP muss eine IPv4-Adresse sein (z. B. 192.168.178.10)."
        return None

    def _apply_config(self, new):
        """Speichern und MQTT/OctoPrint mit den neuen Werten neu starten."""
        old = dict(self.config)
        # Im selben dict aendern: Popup und Server halten eine Referenz darauf
        self.config.clear()
        self.config.update(new)
        self._save_config(self.config)
        logging.info("Einstellungen gespeichert")

        if self.mqtt_client:
            self.mqtt_client.stop()
            self.mqtt_client = None
            self.state.connected = False
        if self._config_complete():
            self._start_mqtt()

        if (old.get("octoprint_host"), str(old.get("octoprint_port"))) != \
                (new["octoprint_host"], str(new["octoprint_port"])):
            if self.octoprint_server:
                self.octoprint_server.shutdown()
                self.octoprint_server.server_close()
                self.octoprint_server = None
            self._start_octoprint_server()

    def _start_mqtt(self):
        self.mqtt_client = AnkerMQTT(
            self.config, self.state,
            on_update=lambda: self.popup.update_from_mqtt() if self.popup else None
        )
        self.mqtt_client.start()

    def _create_tray_icon(self):
        try:
            return Image.open(ICON_PATH).convert("RGBA")
        except OSError as e:
            logging.warning(f"Icon {ICON_PATH} nicht ladbar ({e}), nutze Ersatz-Icon")
        # Ersatz-Icon, falls icon.png fehlt
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Drucker-Symbol: Rahmen + Plattform
        draw.rounded_rectangle([8, 8, 56, 56], radius=8, fill="#1E1E1E", outline=ACCENT_GREEN, width=2)
        draw.rectangle([18, 28, 46, 44], fill=ACCENT_GREEN)
        draw.rectangle([22, 14, 42, 28], fill="#333333", outline=ACCENT_GREEN, width=1)
        # Duese
        draw.polygon([(30, 44), (34, 44), (32, 50)], fill=ACCENT_GREEN)
        return img

    def _on_tray_click(self, icon, item):
        if self.popup:
            self.root.after(0, self.popup.toggle)

    def _handle_command(self, cmd, arg=None):
        """Leitet Steuerungsbefehle an den MQTT-Client weiter."""
        logging.debug(f"_handle_command: cmd={cmd}, mqtt_client={self.mqtt_client is not None}")
        if cmd == "pause" and self.mqtt_client:
            self.mqtt_client.print_pause()
        elif cmd == "resume" and self.mqtt_client:
            self.mqtt_client.print_resume()
        elif cmd == "stop" and self.mqtt_client:
            self.mqtt_client.print_stop()
        elif cmd == "send_file" and arg:
            threading.Thread(target=self._send_file, args=(arg,), daemon=True).start()

    def is_busy(self):
        """Drucker druckt/heizt/pausiert oder ein Transfer laeuft bereits."""
        return self._transfer_lock.locked() or self.state.status in (1, 2, 8)

    def submit_print(self, filepath):
        """Druckauftrag aus der OctoPrint-Schnittstelle starten."""
        if self.tray_icon and self.tray_icon.HAS_NOTIFICATION:
            self.tray_icon.notify(f"Sende {os.path.basename(filepath)} an den Drucker",
                                  APP_NAME)
        threading.Thread(target=self._send_file, args=(filepath,), daemon=True).start()

    def _start_octoprint_server(self):
        """OctoPrint-kompatiblen Upload-Server starten (Standard: nur lokal)."""
        host = self.config.get("octoprint_host", "127.0.0.1")
        port = int(self.config.get("octoprint_port", 5000))
        OctoPrintHandler.app = self
        try:
            self.octoprint_server = ExclusiveHTTPServer((host, port), OctoPrintHandler)
        except OSError as e:
            logging.error(f"OctoPrint-Server auf {host}:{port} nicht startbar: {e}")
            # Hinweis erst, wenn das Tray-Icon sichtbar ist
            def warn():
                try:
                    self.tray_icon.notify(f"Port {port} ist belegt – Slicer-Upload nicht möglich. "
                                          "Läuft schon ein anderes Programm darauf?", APP_NAME)
                except Exception:
                    pass
            self.root.after(3000, warn)
            return
        threading.Thread(target=self.octoprint_server.serve_forever, daemon=True).start()
        logging.info(f"OctoPrint-Server laeuft auf http://{host}:{port}")

    def _send_file(self, filepath):
        """GCode-Datei per P2P an den Drucker senden (Hintergrund-Thread)."""
        if not self.config.get("printer_ip") or not self.config.get("p2p_duid"):
            logging.error("Dateitransfer: Drucker-IP oder P2P-DUID fehlt in den Einstellungen")
            self.popup.show_transfer_status("IP/DUID fehlt (Einstellungen)", ACCENT_RED)
            return
        if not self._transfer_lock.acquire(blocking=False):
            self.popup.show_transfer_status("Transfer laeuft bereits", ACCENT_ORANGE)
            return
        try:
            self._send_file_locked(filepath)
        finally:
            self._transfer_lock.release()

    def _send_file_locked(self, filepath):
        self.popup.show_transfer_status("Verbinde...", ACCENT_BLUE)
        try:
            ip = self.config["printer_ip"]
            duid = self.config["p2p_duid"]
            p2p = AnkerP2P(ip, duid)
            p2p.connect()

            def on_progress(sent, total):
                pct = int(sent * 100 / total)
                self.popup.show_transfer_status(f"Sende: {pct}%", ACCENT_BLUE)

            user_id = self.config.get("user_id", "")
            logging.info("P2P-Transfer startet: %s", filepath)
            p2p.send_file(filepath, user_name=self.config.get("user_name") or "bridge",
                          user_id=user_id, machine_id="-",
                          on_progress=on_progress)
            p2p.close()
            logging.info("P2P-Transfer fertig (%d DRW-Neuversand)", p2p.resends)
            self.popup.show_transfer_status("Gesendet!", ACCENT_GREEN)
            time.sleep(3)
            self.popup.show_transfer_status("An Drucker senden", ACCENT_GREEN)
        except Exception as e:
            logging.error("Dateitransfer fehlgeschlagen: %r", e)
            self.popup.show_transfer_status(f"Fehler: {e}", ACCENT_RED)
            time.sleep(5)
            self.popup.show_transfer_status("An Drucker senden", ACCENT_GREEN)

    def _quit(self, icon, item):
        if self.octoprint_server:
            self.octoprint_server.shutdown()
        if self.mqtt_client:
            self.mqtt_client.stop()
        icon.stop()
        self.root.after(0, self.root.destroy)

    def run(self):
        self.root = tk.Tk()
        self.root.withdraw()

        # Fenster-Icon fuer Popup und Einstellungen (Referenz halten, sonst verschwindet es)
        icon_img = self._create_tray_icon()
        self._window_icon = ImageTk.PhotoImage(icon_img.resize((64, 64), Image.LANCZOS))
        self.root.iconphoto(True, self._window_icon)

        self.popup = BridgePopup(self.root, self.state, self.config,
                                  on_command=self._handle_command)

        # Unvollstaendige Config: Einstellungen oeffnen statt MQTT zu starten
        if self._config_complete():
            self._start_mqtt()
        else:
            self.root.after(300, self._show_settings)

        # Tray-Icon (icon_img von oben)
        menu = Menu(
            MenuItem("Dashboard", self._on_tray_click, default=True),
            MenuItem("Einstellungen", self._open_settings),
            Menu.SEPARATOR,
            MenuItem("Beenden", self._quit),
        )
        self.tray_icon = Icon(APP_NAME, icon_img, APP_TITLE, menu)

        # Tray in eigenem Thread
        tray_thread = threading.Thread(target=self.tray_icon.run, daemon=True)
        tray_thread.start()

        self._start_octoprint_server()

        self.root.mainloop()


if __name__ == "__main__":
    if not acquire_single_instance():
        logging.warning("Bridge laeuft bereits – zweiter Start beendet")
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, f"{APP_NAME} läuft bereits (Symbol im Infobereich der Taskleiste).",
            APP_NAME, 0x40)
        sys.exit(0)
    app = BridgeTool()
    app.run()
