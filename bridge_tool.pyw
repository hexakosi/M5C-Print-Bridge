"""
AnkerMake M5C Bridge Tool
Tray-App mit MQTT-Monitoring und GCode-Transfer.
"""
import threading
import socket
import tkinter as tk
import tkinter.filedialog as filedialog
import tkinter.messagebox
import json
import ssl
import os
import sys
import time
import struct
import uuid
import re
import io
import datetime
import subprocess
import shutil
import urllib.parse
import urllib.request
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
    ("octoprint_host", "OctoPrint-Endpunkt", "127.0.0.1", False),
    ("octoprint_port", "OctoPrint-Port", "5000", False),
    ("octoprint_api_key", "OctoPrint-API-Key (optional)", "", True),
    ("video_url", "Videostream-URL (optional)", "", False),
    ("spoolman_url", "Spoolman-URL (optional)", "", False),
    ("finish_url", "Webhook nach Druckende (optional)", "", False),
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
APP_VERSION = "1.0.6"
APP_TITLE = f"{APP_NAME} {APP_VERSION} für AnkerMake M5C"

# Grenzen fuer manuelle Steuerung (M5C: Duese max. 300 °C, Bett max. 100 °C)
NOZZLE_MAX_TEMP = 300
BED_MAX_TEMP = 100
EXTRUDE_MIN_TEMP = 80     # Einziehen/Extrudieren erst ab dieser Duesentemperatur
EXTRUDE_MAX_MM = 100
EXTRUDE_FEEDRATE = 300  # mm/min (5 mm/s)
HOME_TIMEOUT_S = 120    # max. Wartezeit auf das Ende der Referenzfahrt
MOVE_MAX_MM = 100       # groesste Achsbewegung je Klick
MOVE_FEED_XY = 3000     # mm/min (50 mm/s)
MOVE_FEED_Z = 600       # mm/min (10 mm/s)
LOGO_WIDTH = 160      # Logo oben im Dashboard
CAMERA_MAX_W = 960    # max. Breite des Kamera-Fensters im Tray (Bild wird verkleinert)
POPUP_HEIGHT = 955    # 640 + Logo + Filament-Steuerung + Spoolman-Zeile


# ===================== Drucker-Status =====================

class PrinterState:
    """Speichert alle MQTT-Daten des Druckers."""

    def __init__(self):
        self.connected = False
        self.status = 0
        # X/Y bewegt die Firmware nur nach einer Referenzfahrt ("echo:Home X First")
        self.xy_homed = False
        self.homing = False
        self.nozzle_temp = 0
        self.nozzle_target = 0
        self.bed_temp = 0
        self.bed_target = 0
        self.fan = 0
        self.speed = 0
        self.max_speed = 0
        self.print_name = ""
        self.print_progress = 0
        self.print_time = 0        # bisherige Druckdauer (s)
        self.print_remaining = 0   # Restzeit laut Drucker (s)
        self.print_layer = 0
        self.print_total_layers = 0
        self.filament_used = 0
        self.filament_unit = "mm"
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
            # Laut Mitschnitt: "time" = Restzeit, "totalTime" = bisherige Dauer (Sekunden),
            # "filamentUsed" = Gesamtbedarf des Auftrags (konstant, Einheit filamentUnit)
            self.print_remaining = data.get("time", 0)
            self.print_time = data.get("totalTime", 0)
            self.filament_unit = data.get("filamentUnit", self.filament_unit)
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

    def filament_str(self):
        """Filament "verbraucht / gesamt". Der Drucker meldet in filamentUsed den
        Gesamtbedarf des Auftrags (bleibt konstant), verbraucht = Gesamt x Fortschritt."""
        total = self.filament_used
        used = total * min(1.0, self.progress_pct() / 100)
        unit = self.filament_unit
        if unit == "mm" and total >= 1000:
            total, used, unit = total / 1000, used / 1000, "m"
        return f"{used:.1f} / {total:g} {unit}"

    def progress_pct(self):
        """Fortschritt in Prozent."""
        return self.print_progress / 100

    def time_fmt(self, seconds):
        """Sekunden als hh:mm:ss (wie in AnkerMake Studio)."""
        if seconds <= 0:
            return "--:--:--"
        h, rest = divmod(int(seconds), 3600)
        m, sec = divmod(rest, 60)
        return f"{h:02d}:{m:02d}:{sec:02d}"

    def end_str(self):
        """Voraussichtliches Druckende als Uhrzeit (aus Restzeit); morgen/Wochentag falls spaeter."""
        if self.print_remaining <= 0:
            return "--:--"
        end = datetime.datetime.now() + datetime.timedelta(seconds=int(self.print_remaining))
        days = (end.date() - datetime.date.today()).days
        clock = end.strftime("%H:%M")
        if days == 0:
            return clock
        if days == 1:
            return f"morgen {clock}"
        return f"{('Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So')[end.weekday()]} {clock}"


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
        self._gcode_lock = threading.Lock()      # G-Code-Zeilen nacheinander senden
        self._gcode_reply = threading.Event()    # Antwort (commandType 1043) des Druckers
        self._gcode_reply_text = ""              # resData der letzten 1043-Antwort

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

    def send_gcode(self, gcode, timeout=5):
        """G-Code per MQTT ausfuehren (commandType 1043).

        Der Drucker fuehrt pro Befehl nur die erste Zeile aus (Antwort enthielt bei
        "G91 / G1 Z10 / G90" nur ein "ok"). Deshalb jede Zeile einzeln senden und vor der
        naechsten auf die Antwort warten, damit die Reihenfolge stimmt.
        """
        lines = [ln.strip() for ln in gcode.splitlines() if ln.strip()]
        logging.info(f"G-Code senden: {lines!r}")
        replies = []   # Antworttexte des Druckers, je Zeile
        with self._gcode_lock:
            for line in lines:
                self._gcode_reply.clear()
                self._gcode_reply_text = ""
                if not self.send_command({"commandType": 1043, "cmdData": line, "cmdLen": len(line)}):
                    return None
                if not self._gcode_reply.wait(timeout=timeout):
                    logging.warning(f"Keine Antwort auf G-Code {line!r} – sende trotzdem weiter")
                replies.append(self._gcode_reply_text)
        return replies

    def set_temperature(self, which, celsius):
        """Zieltemperatur setzen: which = "nozzle" oder "bed"."""
        self.send_gcode(f"{'M104' if which == 'nozzle' else 'M140'} S{int(celsius)}")

    def extrude(self, mm):
        """Filament bewegen: positiv = extrudieren, negativ = einziehen (relativ, M83)."""
        self.send_gcode(f"M83\nG1 E{mm:.1f} F{EXTRUDE_FEEDRATE}\nM82")

    def move(self, axis, mm):
        """Achse relativ bewegen (G91), danach wieder absolut (G90).
        Rueckgabe: Fehlertext oder None. Ist die Achse nicht referenziert, verweigert die
        Firmware die Bewegung und antwortet "echo:Home X First" (bzw. Y)."""
        feed = MOVE_FEED_Z if axis == "Z" else MOVE_FEED_XY
        replies = self.send_gcode(f"G91\nG1 {axis}{mm:.2f} F{feed}\nG90")
        if replies is None:
            return "Befehl konnte nicht gesendet werden (MQTT)."
        if any("echo:Home" in r for r in replies):
            self.state.xy_homed = False
            return f"{axis}-Achse ist nicht referenziert – bitte zuerst „Home“ drücken."
        return None

    def home(self):
        """Alle Achsen referenzieren; X/Y erst freigeben, wenn die Fahrt abgeschlossen ist.
        M400 wartet in der Firmware, bis alle Bewegungen fertig sind – seine Antwort
        markiert das Ende der Referenzfahrt."""
        self.state.homing = True
        self.state.xy_homed = False
        try:
            replies = self.send_gcode("G28\nM400", timeout=HOME_TIMEOUT_S)
            if replies is None:
                logging.warning("Home: Befehl konnte nicht gesendet werden")
                return
            self.state.xy_homed = True
            logging.info("Home abgeschlossen – X/Y freigegeben")
        finally:
            self.state.homing = False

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
        self.state.xy_homed = False
        if self.on_update:
            self.on_update()

    def _on_message(self, client, userdata, msg):
        data = mqtt_decrypt(msg.payload, self.secret_key)
        if data is None:
            return
        if "reply" in msg.topic:
            logging.debug(f"MQTT reply: {data}")
        items = data if isinstance(data, list) else [data]
        if "reply" in msg.topic and any(isinstance(i, dict) and i.get("commandType") == 1043
                                        for i in items):
            self._gcode_reply_text = next((str(i.get("resData", "")) for i in items
                                           if isinstance(i, dict) and i.get("commandType") == 1043), "")
            self._gcode_reply.set()
        for item in items:
            if isinstance(item, dict) and "commandType" in item:
                self.state.update(item["commandType"], item)
        if self.state.status in (1, 2, 8):
            self.state.xy_homed = False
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
[hidden]{display:none!important}
body{margin:0;background:#121212;color:#e0e0e0;font-family:"Segoe UI",sans-serif;display:flex;flex-direction:column;min-height:100vh}
main{width:100%;max-width:520px;flex:none}
.layout{flex:1;display:flex;gap:24px;justify-content:center;align-items:center;padding:24px}
aside{flex:1;max-width:960px;min-width:320px}
@media(max-width:900px){.layout{flex-direction:column}aside{width:100%;max-width:520px}}
footer{text-align:center;color:#555;font-size:11px;padding:10px 0 14px}
.small{flex:none;padding:5px 10px;font-size:12px}
.cwrap{position:relative;user-select:none;cursor:crosshair;line-height:0;overflow:hidden;border-radius:8px;touch-action:none}
.cwrap img{width:100%;display:block;pointer-events:none}
#csel{position:absolute;border:2px solid #00c853;box-shadow:0 0 0 9999px rgba(0,0,0,.55);pointer-events:none}
.crow{display:flex;gap:8px;margin-top:10px}
.vbox{background:#000;border-radius:10px;aspect-ratio:16/9;position:relative;overflow:hidden;display:flex;align-items:center;justify-content:center}
.vbox img,.vbox video{width:100%;height:100%;object-fit:contain;display:block}
#vmedia{position:absolute;inset:0}
#play{flex:none;width:76px;height:76px;border-radius:50%;background:rgba(0,200,83,.9);font-size:30px;padding:0 0 0 6px;position:relative;z-index:1}#play:hover{background:#00c853}
#vstop{position:absolute;top:10px;right:10px;flex:none;padding:6px 12px;font-size:12px;background:rgba(0,0,0,.6);z-index:2}
.vhead{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}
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
.ctrls{display:flex;flex-wrap:wrap;gap:12px}
.ctrls>.card{margin-bottom:0;display:flex;flex-direction:column;justify-content:center;padding:14px}
.ctrls>.card:first-child{flex:1 1 380px}.ctrls>.card:last-child{flex:1 1 300px}
.ctrls button{padding:9px 6px;font-size:13px}
.ex .icon{flex:none;width:34px;height:34px;padding:0;display:flex;align-items:center;justify-content:center;color:#bdbdbd}
.ex .icon.on{background:#1565c0;color:#fff}
#axes{margin-top:12px;margin-bottom:0}
.axgrid{display:flex;gap:28px;align-items:center;justify-content:center;flex-wrap:wrap;margin-top:12px}
.dpad{display:grid;grid-template-columns:repeat(3,64px);grid-template-rows:repeat(3,44px);gap:6px}
.zcol{display:grid;grid-template-rows:repeat(2,44px);gap:6px;width:110px}
.dpad button,.zcol button{padding:0;font-size:13px;white-space:nowrap}
.dpad .hm{background:#37474f}.zcol button{background:#4e342e}.ctrls #mm{width:56px!important}
button{flex:1;border:0;border-radius:6px;padding:10px;font-size:14px;color:#fff;background:#2a2a2a;cursor:pointer}
button:hover{background:#333}button:disabled{opacity:.35;cursor:default}
#stop{background:#b71c1c}#msg{color:#9e9e9e;font-size:12px;text-align:center;margin-top:8px}#msg:empty{display:none}
.temp{border-radius:8px;padding:6px;margin:-6px}.temp.edit{cursor:pointer}.temp.edit:hover{background:#262626}
.temp input{width:70px;margin-top:6px}
input{background:#121212;color:#fff;border:1px solid #333;border-radius:5px;padding:6px;font-size:14px}
input:disabled{color:#555;border-color:#262626}
.ex{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.ex .sub{flex:none}
.ex button{flex:1 1 90px;white-space:nowrap}.btns button{white-space:nowrap}
#retract{background:#1565c0}#extrude{background:#2e7d32}
.hint{color:#757575;font-size:12px;margin-top:8px}
.spool{display:flex;gap:14px;align-items:center}.spool svg{flex:none}
.spool .info{flex:1;min-width:0}.spool a{color:#9e9e9e}
.sbar{height:6px;background:#333;border-radius:3px;overflow:hidden;margin:6px 0 4px}.sbar div{height:100%}
.ssel{margin-top:10px;display:flex;gap:8px;align-items:center}.ssel select{flex:1;min-width:0}
select{background:#121212;color:#fff;border:1px solid #333;border-radius:5px;padding:5px;font-size:13px}
.rt{font-size:32px;font-weight:700;color:#00c853;font-variant-numeric:tabular-nums;line-height:1.1}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(84px,1fr));gap:8px;margin-top:8px}
.st .v{color:#fff;font-size:14px;font-weight:600;font-variant-numeric:tabular-nums}
</style></head><body><div class="layout"><main>
<header><img src="/bridge/logo.png" alt=""><h1>{{APP_NAME}}</h1></header>
<div class="card"><div class="row"><div class="dot" id="dot"></div>
<div><div class="big" id="label">Verbinde …</div><div class="sub" id="sub"></div></div></div></div>
<div class="card row" id="shutdown" hidden style="border:1px solid #ff9800;color:#ff9800;font-size:14px;justify-content:space-between">
<span style="display:flex;align-items:center;gap:8px"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" style="flex:none"><path d="M12 3v8"/><path d="M6.4 6.4a8 8 0 1 0 11.2 0"/></svg>PC wird nach dem laufenden Druck heruntergefahren</span><button class="small" id="shutoff">Aufheben</button></div>
<div class="card" id="job" hidden><div class="sub" id="name"></div>
<div class="row" style="justify-content:space-between;align-items:flex-end;margin-top:10px">
<div><div class="rt" id="remain"></div><div class="sub" style="color:#00c853">Restzeit</div></div>
<span class="big" id="pct"></span></div>
<div class="bar"><div id="bar"></div></div><div class="stats" id="stats"></div></div>
<div class="card temps"><div class="temp" id="t_nozzle" data-w="nozzle"><div class="sub">Düse</div>
<div class="t" id="nozzle">--</div><input id="i_nozzle" type="number" min="0" hidden></div>
<div class="temp" id="t_bed" data-w="bed"><div class="sub">Bett</div><div class="t" id="bed">--</div>
<input id="i_bed" type="number" min="0" hidden></div></div>
<div class="card" id="spoolcard" hidden><div class="spool"><div id="spoolicon"></div>
<div class="info"><div class="sub" id="spoolsrc">Spoolman</div><div class="v" id="spoolname" style="color:#fff;font-weight:600"></div>
<div class="sbar"><div id="spoolbar"></div></div><div class="sub" id="spoolrest"></div></div></div>
<div class="ssel"><span class="sub">Spule</span><select id="spoolsel"><option value="">Automatisch (aus G-Code)</option></select></div></div>
</main>
<aside><div class="card" id="video" hidden><div class="vhead"><span class="sub">Kamera <span id="vmsg"></span></span><button class="small" id="cropbtn" title="Bildausschnitt festlegen">✂ Ausschnitt</button></div>
<div class="vbox" id="vbox"><div id="vmedia"></div><button id="play" title="Stream starten">▶</button><button id="vstop" hidden>■ Stopp</button></div>
<div id="crop" hidden><div class="cwrap" id="cwrap"><img id="cimg" alt=""><div id="csel" hidden></div></div>
<div class="hint" id="cmsg"></div><div class="crow"><button id="csave">Ausschnitt übernehmen</button><button id="cfull">Ganzes Bild</button><button id="ccancel">Abbrechen</button></div></div></div>
<div class="ctrls"><div class="card"><div class="ex"><button class="icon" id="axbtn" title="Achsen bewegen"><svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M9 2h6v6l-3 3-3-3zM2 9h6l3 3-3 3H2zM22 9v6h-6l-3-3 3-3zM9 22v-6l3-3 3 3v6z"/></svg></button><span class="sub">Filament</span>
<input id="mm" type="number" value="10" min="1" style="width:70px"><span class="sub">mm</span>
<button id="retract">⬆ Einziehen</button><button id="extrude">⬇ Extrudieren</button></div>
<div class="hint" id="hint"></div></div>
<div class="card"><div class="btns"><button id="pause">⏸ Pause</button><button id="resume">▶ Fortsetzen</button>
<button id="stop">⏹ Stopp</button></div><div id="msg"></div></div></div>
<div class="card" id="axes" hidden><div class="ex"><span class="sub">Achsen bewegen · Weite</span>
<input id="axmm" type="number" value="10" min="0.1" step="0.1" style="width:70px"><span class="sub">mm</span></div>
<div class="axgrid"><div class="dpad">
<span></span><button data-ax="y" data-dir="+">▲ Y+</button><span></span>
<button data-ax="x" data-dir="-">◀ X−</button><button class="hm" id="home" title="Alle Achsen referenzieren (G28)">⌂ Home</button><button data-ax="x" data-dir="+">X+ ▶</button>
<span></span><button data-ax="y" data-dir="-">▼ Y−</button><span></span></div>
<div class="zcol"><button data-ax="z" data-dir="+">▲ Z hoch</button><button data-ax="z" data-dir="-">▼ Z runter</button></div></div>
<div class="hint" id="axhint"></div><div id="axmsg" class="hint" style="text-align:center"></div></div></aside></div>
<footer id="ver"></footer><script>
const $=id=>document.getElementById(id);
const COLORS={0:"#00c853",1:"#2196f3",2:"#ff9800",4:"#00c853",8:"#ff9800"};
let S=null,editing=null;
const esc=v=>String(v).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function temp(cur,target){return cur+"°C"+(target>0?" <small>→ "+target+"°C</small>":"");}
async function refresh(){
  try{
    const s=await (await fetch("/bridge/status",{cache:"no-store"})).json();S=s;
    $("label").textContent=s.connected?s.label:"Keine Verbindung zum Drucker";
    $("sub").textContent=s.connected?(s.printing?(s.printer||""):s.sub):"MQTT nicht verbunden";
    $("shutdown").hidden=!s.shutdown_armed;
    $("dot").style.background=s.connected?(COLORS[s.status]||"#9e9e9e"):"#f44336";
    $("job").hidden=!s.printing;
    $("name").textContent=s.name||"";
    $("bar").style.width=s.progress+"%";
    $("pct").textContent=s.progress.toFixed(1)+" %";
    $("remain").textContent=s.remaining;
    const st=[["Layer",s.layers>0?s.layer+" / "+s.layers:"--"],["Dauer",s.elapsed],["Ende",s.end]];
    if(s.filament)st.push(["Filament",s.filament]);
    $("stats").innerHTML=st.map(([k,v])=>'<div class="st"><div class="sub">'+k+'</div><div class="v">'+esc(v)+'</div></div>').join("");
    $("nozzle").innerHTML=temp(s.nozzle,s.nozzle_target);
    $("bed").innerHTML=temp(s.bed,s.bed_target);
    $("pause").disabled=!(s.connected&&s.status==1);
    $("resume").disabled=!(s.connected&&s.status==2);
    $("stop").disabled=!(s.connected&&s.printing);
    $("ver").textContent="Version "+s.version;
    setupVideo(s.video_url,s.video_mode,s.video_crop,s.video_aspect);
    showSpool(s.spool);
    for(const w of ["nozzle","bed"]){$("t_"+w).classList.toggle("edit",s.manual);}
    if(!s.manual&&editing)endEdit();
    for(const b of $("axes").querySelectorAll("button")){
      const xy=b.dataset.ax=="x"||b.dataset.ax=="y";
      b.disabled=!s.manual||s.homing||(xy&&!s.xy_homed);
    }
    $("axmm").disabled=!s.manual;
    $("axhint").textContent=!s.connected?"Keine Verbindung zum Drucker.":
      !s.manual?"Während eines Druckauftrags gesperrt.":
      s.homing?"Referenzfahrt läuft …":
      !s.xy_homed?"X und Y sind gesperrt, bis „Home“ ausgeführt wurde – ohne Referenzfahrt verweigert der Drucker diese Achsen. Z ist frei.":
      "Achsen referenziert.";
    const ex=s.manual&&s.extrude_ok;
    $("mm").disabled=$("retract").disabled=$("extrude").disabled=!ex;
    $("hint").textContent=!s.connected?"Keine Verbindung zum Drucker.":
      !s.manual?"Temperatur und Filament sind während eines Druckauftrags gesperrt.":
      !s.extrude_ok?"Einziehen/Extrudieren ab "+s.extrude_min+" °C Düsentemperatur – Temperatur anklicken zum Aufheizen.":
      "Temperatur anklicken, um eine Zieltemperatur zu setzen.";
  }catch(e){$("label").textContent="Bridge nicht erreichbar";$("dot").style.background="#f44336";}
}
async function send(cmd,question,value,okText,out){
  if(question&&!confirm(question))return false;
  const q="/bridge/control?cmd="+cmd+(value!==undefined?"&value="+encodeURIComponent(value):"");
  const r=await fetch(q,{method:"POST",headers:{"X-Bridge":"1"}});
  let err="";if(!r.ok){try{err=(await r.json()).error}catch(e){err="Fehler beim Senden"}}
  const m=$(out||"msg");m.style.color=r.ok?"#00c853":"#f44336";
  m.textContent=r.ok?(okText||"Befehl gesendet: "+cmd):err;
  setTimeout(refresh,1000);return r.ok;
}
function startEdit(w){
  if(!S||!S.manual||editing===w)return;endEdit();editing=w;
  const i=$("i_"+w);i.max=w=="nozzle"?S.nozzle_max:S.bed_max;
  i.value=w=="nozzle"?(S.nozzle_target_raw||""):(S.bed_target_raw||"");
  i.hidden=false;i.focus();i.select();
  $("msg").style.color="#9e9e9e";$("msg").textContent="Zieltemperatur eingeben (0 = aus), Enter zum Senden, Esc zum Abbrechen.";
}
function endEdit(){if(!editing)return;$("i_"+editing).hidden=true;editing=null;}
for(const w of ["nozzle","bed"]){
  $("t_"+w).onclick=()=>startEdit(w);
  $("i_"+w).onkeydown=async e=>{
    if(e.key==="Escape"){endEdit();$("msg").textContent="";}
    if(e.key==="Enter"){const v=$("i_"+w).value;
      if(await send(w=="nozzle"?"set_nozzle":"set_bed",null,v,(w=="nozzle"?"Düse":"Heizbett")+": Ziel "+v+" °C gesendet."))endEdit();}
  };
}
$("shutoff").onclick=async()=>{
  const r=await fetch("/bridge/shutdown?value=off",{method:"POST",headers:{"X-Bridge":"1"}});
  if(r.ok)await refresh();
};
$("axbtn").onclick=()=>{$("axes").hidden=!$("axes").hidden;$("axbtn").classList.toggle("on",!$("axes").hidden);};
for(const b of document.querySelectorAll("[data-ax]"))b.onclick=()=>{
  const d=parseFloat($("axmm").value),max=S?S.move_max:100;
  if(!(d>0&&d<=max)){$("axmsg").style.color="#f44336";$("axmsg").textContent="Weite: 0,1 bis "+max+" mm.";return;}
  const v=b.dataset.dir=="-"?-d:d;
  send("move_"+b.dataset.ax,null,v,b.dataset.ax.toUpperCase()+" "+(v<0?"−":"+")+d+" mm gesendet.","axmsg");
};
$("home").onclick=()=>send("home","Alle Achsen referenzieren (Home)?",undefined,"Referenzfahrt gestartet.","axmsg");
$("retract").onclick=()=>send("extrude",null,-Math.abs($("mm").value),Math.abs($("mm").value)+" mm werden eingezogen.");
$("extrude").onclick=()=>send("extrude",null,Math.abs($("mm").value),Math.abs($("mm").value)+" mm werden extrudiert.");
// --- Spoolman: Spule als Grafik (Fuellhoehe = Restmenge), Name, Fuellstand ---
function spoolSvg(colors,pct){
  const p=pct==null?60:Math.max(0,Math.min(100,pct)),h=12+40*p/100,y=28-h/2,w=28/colors.length;
  let band=colors.map((c,i)=>'<rect x="'+(8+i*w)+'" y="'+y+'" width="'+(w+.3)+'" height="'+h+'" fill="'+c+'"/>').join("");
  return '<svg width="48" height="58" viewBox="0 0 44 56"><rect x="8" y="22" width="28" height="12" fill="#555"/>'+band+
    '<rect x="8" y="'+y+'" width="28" height="'+h+'" fill="none" stroke="#fff" stroke-opacity=".45"/>'+
    '<rect x="2" y="1" width="6" height="54" rx="2" fill="#8a8a8a"/><rect x="36" y="1" width="6" height="54" rx="2" fill="#8a8a8a"/></svg>';
}
let spoolList=null,spoolKey="";
async function loadSpools(){
  try{spoolList=await (await fetch("/bridge/spools",{cache:"no-store"})).json();}catch(e){return;}
  const sel=$("spoolsel"),cur=S&&S.spool?String(S.spool.manual||""):"";
  sel.innerHTML='<option value="">Automatisch (aus G-Code)</option>'+spoolList.map(o=>'<option value="'+o.id+'">'+esc(o.label)+'</option>').join("");
  sel.value=cur;
}
function showSpool(sp){
  $("spoolcard").hidden=!sp;
  if(!sp)return;
  if(!spoolList||!spoolList.length)loadSpools();
  if(document.activeElement!==$("spoolsel"))$("spoolsel").value=String(sp.manual||"");
  const key=JSON.stringify(sp);if(key===spoolKey)return;spoolKey=key;
  if(sp.id==null){
    $("spoolicon").innerHTML=spoolSvg(["#444"],0);
    $("spoolname").textContent=sp.error?sp.error:(sp.loading?"Lade Spulen …":
      (sp.job_material?"Keine passende "+sp.job_material+"-Spule in Spoolman":"Kein Filament aus G-Code bekannt"));
    $("spoolsrc").textContent="Spoolman";$("spoolbar").style.width="0";$("spoolrest").textContent=sp.error||sp.loading?"":"Spule unten manuell wählen.";
    return;
  }
  $("spoolicon").innerHTML=spoolSvg(sp.colors,sp.pct);
  $("spoolname").innerHTML='<a href="'+esc(sp.link)+'" target="_blank" style="color:#fff;text-decoration:none">'+esc((sp.vendor?sp.vendor+" · ":"")+sp.name)+'</a>';
  $("spoolsrc").textContent="Spoolman · "+sp.material+" · "+(sp.source==="manuell"?"manuell gewählt":(sp.sure?"automatisch erkannt":"vermutet – bitte prüfen"))+
    (sp.report?(sp.sure||sp.source==="manuell"?" · Verbrauch wird gemeldet":" · Verbrauch wird so nicht gemeldet"):"");
  const pct=sp.pct==null?0:sp.pct;
  $("spoolbar").style.width=pct+"%";$("spoolbar").style.background=pct<15?"#f44336":pct<30?"#ff9800":"#00c853";
  let t=sp.remaining==null?"Restmenge unbekannt":sp.remaining+" g"+(sp.total?" von "+sp.total+" g":"")+(sp.pct!=null?" ("+sp.pct+" %)":"");
  if(sp.after!=null)t+=" · nach diesem Druck ≈ "+sp.after+" g";
  $("spoolrest").textContent=t;$("spoolrest").style.color=sp.after!=null&&sp.after<0?"#f44336":"";
}
$("spoolsel").onfocus=loadSpools;
$("spoolsel").onchange=async e=>{
  await fetch("/bridge/spool?id="+encodeURIComponent(e.target.value),{method:"POST",headers:{"X-Bridge":"1"}});
  spoolKey="";await refresh();
};
let vUrl=null,vMode="",vKey="";
function setupVideo(url,mode,crop,aspect){
  const key=url+"|"+mode+"|"+(crop||"");
  if(key===vKey)return;
  vKey=key;vUrl=url;vMode=mode;stopVideo();
  $("vbox").style.aspectRatio=aspect||"16/9";
  $("cropbtn").hidden=mode==="no_ffmpeg"||!S.ffmpeg;
  $("video").hidden=!url;
  if(mode==="no_ffmpeg"){$("play").disabled=true;$("vmsg").textContent="Für diesen Stream fehlt ffmpeg.";}
  else $("play").disabled=false;
}
function playVideo(){
  if(!vUrl)return;stopVideo();
  const isVideo=vMode==="video",el=document.createElement(isVideo?"video":"img");
  if(isVideo){el.autoplay=true;el.muted=true;el.playsInline=true;el.controls=true;}
  el.onerror=()=>{stopVideo();$("vmsg").textContent="Stream nicht erreichbar.";};
  el.src=vMode==="proxy"?"/bridge/video?t="+Date.now():vUrl;
  $("vmedia").appendChild(el);
  $("play").hidden=true;$("vstop").hidden=false;$("vmsg").textContent=vMode==="proxy"?"Verbinde …":"";
  if(!isVideo)el.onload=()=>{$("vmsg").textContent="";};
}
function stopVideo(){
  // src leeren beendet die Verbindung, die Bridge stoppt dann ffmpeg
  for(const el of $("vmedia").querySelectorAll("img,video")){el.onerror=null;el.removeAttribute("src");if(el.load)el.load();el.remove();}
  $("play").hidden=false;$("vstop").hidden=true;$("vmsg").textContent="";
}
$("play").onclick=playVideo;$("vstop").onclick=stopVideo;
// --- Bildausschnitt: Standbild holen, Rechteck aufziehen, speichern ---
let sel=null,dragStart=null;
function showSel(c){
  sel=c;const el=$("csel");
  if(!c){el.hidden=true;return;}
  el.hidden=false;el.style.left=c[0]*100+"%";el.style.top=c[1]*100+"%";
  el.style.width=c[2]*100+"%";el.style.height=c[3]*100+"%";
}
function openCrop(){
  stopVideo();$("vbox").hidden=true;$("crop").hidden=false;$("cropbtn").disabled=true;
  showSel(null);$("cmsg").textContent="Standbild wird geladen …";
  const img=$("cimg");
  img.onload=()=>{$("cmsg").textContent="Ausschnitt mit der Maus aufziehen.";showSel(S.video_crop);};
  img.onerror=()=>{$("cmsg").textContent="Standbild nicht abrufbar – ist die Kamera erreichbar?";};
  img.src="/bridge/snapshot?t="+Date.now();
}
function closeCrop(){$("crop").hidden=true;$("vbox").hidden=false;$("cropbtn").disabled=false;$("cimg").removeAttribute("src");}
function relPos(e){
  const r=$("cwrap").getBoundingClientRect();
  return [Math.min(1,Math.max(0,(e.clientX-r.left)/r.width)),Math.min(1,Math.max(0,(e.clientY-r.top)/r.height))];
}
$("cwrap").onpointerdown=e=>{if(!$("cimg").naturalWidth)return;dragStart=relPos(e);$("cwrap").setPointerCapture(e.pointerId);showSel([dragStart[0],dragStart[1],0,0]);};
$("cwrap").onpointermove=e=>{if(!dragStart)return;const p=relPos(e);
  showSel([Math.min(dragStart[0],p[0]),Math.min(dragStart[1],p[1]),Math.abs(p[0]-dragStart[0]),Math.abs(p[1]-dragStart[1])]);};
$("cwrap").onpointerup=()=>{dragStart=null;};
async function saveCrop(value,aspect){
  const q="/bridge/video_crop?value="+encodeURIComponent(value)+"&aspect="+encodeURIComponent(aspect||"");
  const r=await fetch(q,{method:"POST",headers:{"X-Bridge":"1"}});
  if(!r.ok){let err="Fehler";try{err=(await r.json()).error}catch(e){}$("cmsg").textContent=err;return;}
  closeCrop();await refresh();
}
$("csave").onclick=()=>{
  if(!sel||sel[2]<0.05||sel[3]<0.05){$("cmsg").textContent="Bitte zuerst einen Ausschnitt aufziehen.";return;}
  const img=$("cimg"),aspect=(sel[2]*img.naturalWidth/(sel[3]*img.naturalHeight)).toFixed(4);
  saveCrop(sel.map(v=>v.toFixed(4)).join(","),aspect);
};
$("cfull").onclick=()=>saveCrop("","");
$("ccancel").onclick=closeCrop;
$("cropbtn").onclick=openCrop;
$("pause").onclick=()=>send("pause");
$("resume").onclick=()=>send("resume");
$("stop").onclick=()=>send("stop","Druck wirklich abbrechen?");
refresh();setInterval(refresh,2000);
</script></body></html>
"""


# ===================== Autostart & Webhook =====================
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "M5C Print Bridge"
SEND_TEXT = "An Drucker senden"
SEND_LOCKED_TEXT = "Senden nicht möglich – Druck läuft"
FINISH_DELAY_S = 15     # Countdown bis zum Aufruf der Webhook-URL
SHUTDOWN_DELAY_S = 60   # Countdown bis zum harten Herunterfahren nach Druckende


def autostart_command():
    """Startbefehl fuer den Autostart: die exe selbst bzw. pythonw + Skript."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return f'"{pyw if os.path.exists(pyw) else sys.executable}" "{os.path.abspath(__file__)}"'


def autostart_enabled():
    """True, wenn der Autostart-Eintrag (HKCU\\...\\Run) vorhanden ist."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            winreg.QueryValueEx(key, AUTOSTART_NAME)
        return True
    except OSError:
        return False


def set_autostart(enable):
    """Autostart-Eintrag fuer den angemeldeten Benutzer setzen oder entfernen."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enable:
            winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, AUTOSTART_NAME)
            except FileNotFoundError:
                pass


def refresh_autostart():
    """Aktiven Autostart auf die laufende exe umstellen (z. B. nach Update mit neuem
    Dateinamen); nur in der exe, damit Testlaeufe als Skript den Eintrag nicht aendern."""
    if not getattr(sys, "frozen", False) or not autostart_enabled():
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            current = winreg.QueryValueEx(key, AUTOSTART_NAME)[0]
        if current != autostart_command():
            set_autostart(True)
            logging.info(f"Autostart aktualisiert: {current} -> {autostart_command()}")
    except OSError as e:
        logging.warning(f"Autostart konnte nicht aktualisiert werden: {e}")


def shutdown_pc():
    """PC sofort hart herunterfahren (/f: Programme ohne Rueckfrage schliessen)."""
    subprocess.run(["shutdown", "/s", "/f", "/t", "0"], check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def call_webhook(url, payload):
    """Webhook per POST (JSON) aufrufen, z. B. Home Assistant /api/webhook/<id>.
    Rueckgabe: HTTP-Statuscode; Fehler werden als OSError weitergegeben."""
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status


# ===================== Spoolman =====================
SPOOLMAN_CACHE_S = 30   # Spulenliste so lange zwischenspeichern

# Farbwoerter im Slicer-Profilnamen (z. B. "PETG Black") -> Hex-Farbe
_COLOR_WORDS = {
    "black": "000000", "schwarz": "000000", "white": "ffffff", "weiss": "ffffff", "weiß": "ffffff",
    "red": "ff0000", "rot": "ff0000", "blue": "0000ff", "blau": "0000ff", "green": "00a000",
    "gruen": "00a000", "grün": "00a000", "yellow": "ffff00", "gelb": "ffff00", "orange": "ff8000",
    "grey": "808080", "gray": "808080", "grau": "808080", "silver": "c0c0c0", "silber": "c0c0c0",
    "gold": "d4af37", "purple": "800080", "lila": "800080", "violett": "800080", "pink": "ff69b4",
    "brown": "8b4513", "braun": "8b4513", "beige": "f5f5dc",
}


def _norm(text):
    """Vergleichsform: nur Kleinbuchstaben und Ziffern."""
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _hex_rgb(value):
    value = str(value or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        return None
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _color_dist(a, b):
    a, b = _hex_rgb(a), _hex_rgb(b)
    if not a or not b:
        return None
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


def _spool_colors(filament):
    """Farben einer Spoolman-Filamentsorte (einfarbig oder mehrfarbig)."""
    raw = [filament.get("color_hex")] if filament.get("color_hex") \
        else str(filament.get("multi_color_hexes") or "").split(",")
    return [c.strip().lstrip("#") for c in raw if _hex_rgb(c)]


def read_gcode_filament(path):
    """Filamentangaben aus den Slicer-Kommentaren (Anfang und Ende der G-Code-Datei)."""
    info = {}
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            chunks = [f.read(65536)]
            if size > 65536:
                f.seek(max(65536, size - 131072))
                chunks.append(f.read())
    except OSError:
        return info
    text = b"\n".join(chunks).decode("utf-8", "replace")
    for key in ("filament_type", "filament_vendor", "filament_settings_id",
                "filament_colour", "total filament used [g]"):
        m = re.search(r"^;\s*" + re.escape(key) + r"\s*[=:]\s*(.+)$", text, re.M)
        if m:
            # Bei mehreren Filamenten durch ";" getrennt -> erstes nehmen
            info[key] = m.group(1).strip().split(";")[0].strip().strip('"')
    return info


class Spoolman:
    """Liest Spulen aus Spoolman (REST /api/v1/spool) und ordnet das Filament des
    aktuellen Drucks zu. Netzabfragen laufen im Hintergrund, die Statusseite wartet nie."""

    def __init__(self, app):
        self.app = app
        self._lock = threading.Lock()
        self._spools = []
        self._url = ""
        self._time = 0
        self._error = ""
        self._loading = False
        self._gcode_cache = {}
        self._job = None        # laufender Druck fuer die Verbrauchsmeldung

    def url(self):
        return str(self.app.config.get("spoolman_url", "") or "").strip().rstrip("/")

    def refresh(self):
        """Beim naechsten Abruf neu laden (z. B. nach Aenderung der Einstellungen)."""
        with self._lock:
            self._time = 0

    def spools(self):
        """Zwischengespeicherte Spulenliste; ist sie veraltet, wird im Hintergrund nachgeladen."""
        url = self.url()
        if not url:
            return []
        with self._lock:
            stale = self._url != url or time.time() - self._time > SPOOLMAN_CACHE_S
            if stale and not self._loading:
                self._loading = True
                threading.Thread(target=self._load, args=(url,), daemon=True).start()
            return list(self._spools) if self._url == url else []

    def _load(self, url):
        spools, err = None, ""
        try:
            req = urllib.request.Request(url + "/api/v1/spool?allow_archived=false",
                                         headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                spools = [sp for sp in json.loads(resp.read()) if not sp.get("archived")]
        except (OSError, ValueError) as e:
            err = "Spoolman nicht erreichbar"
            logging.warning(f"{err}: {e}")
        with self._lock:
            if spools is not None:
                self._spools = spools
            elif self._url != url:
                self._spools = []
            self._url, self._error, self._time, self._loading = url, err, time.time(), False

    def job_filament(self):
        """Filamentangaben aus dem G-Code des aktuellen/letzten Drucks (nur ueber die Bridge gesendete)."""
        name = self.app.state.print_name
        if not name:
            return {}
        path = os.path.join(UPLOAD_DIR, os.path.basename(name))
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            return {}
        if key not in self._gcode_cache:
            self._gcode_cache = {key: read_gcode_filament(path)}
        return self._gcode_cache[key]

    @staticmethod
    def match(spools, fil):
        """Beste Spule zum G-Code-Filament. Material muss passen; Hersteller, Farbe und
        Namensteile erhoehen die Wertung. Rueckgabe (spule, sicher)."""
        mat = _norm(fil.get("filament_type"))
        if not mat:
            return None, False
        vendor = _norm(fil.get("filament_vendor"))
        setting = str(fil.get("filament_settings_id", "")).lower()
        hint = next((_COLOR_WORDS[w] for w in re.findall(r"[a-zäöüß]+", setting) if w in _COLOR_WORDS), None)
        best, best_key, best_sure = None, None, False
        for sp in spools:
            f = sp.get("filament") or {}
            smat = _norm(f.get("material"))
            if smat == mat:
                score = 40
            elif smat and (smat.startswith(mat) or mat.startswith(smat)):
                score = 20      # z. B. PLA <-> PLA+
            else:
                continue
            sure = False
            sv = _norm((f.get("vendor") or {}).get("name"))
            if vendor and sv and min(len(vendor), len(sv)) >= 4 and (vendor in sv or sv in vendor):
                score += 30
                sure = True
            colors = _spool_colors(f)
            for ref, pts in ((hint, 20), (fil.get("filament_colour"), 10)):
                dists = [d for d in (_color_dist(ref, c) for c in colors) if d is not None]
                if dists and min(dists) < 80:
                    score += pts
            words = [w for w in re.findall(r"[a-zäöüß0-9]+", str(f.get("name", "")).lower()) if len(w) >= 3]
            score += 10 * sum(1 for w in words if w in setting)
            if (sp.get("remaining_weight") or 0) > 0:
                score += 5
            key = (score, sp.get("last_used") or "")
            if best_key is None or key > best_key:
                best, best_key, best_sure = sp, key, sure
        return best, best_sure

    def job_grams(self, fil=None):
        """Filamentbedarf des Drucks in g: Slicer-Angabe aus dem G-Code, sonst Druckerwert (falls in g)."""
        fil = self.job_filament() if fil is None else fil
        try:
            grams = float(fil.get("total filament used [g]", 0))
        except ValueError:
            grams = 0
        st = self.app.state
        if not grams and st.filament_unit == "g":
            grams = float(st.filament_used or 0)
        return grams

    def report_enabled(self):
        return bool(self.url()) and bool(self.app.config.get("spoolman_report"))

    def track(self):
        """Nach jedem MQTT-Update: laufenden Druck merken und beim Druckende den Verbrauch
        an Spoolman melden (nur wenn in den Einstellungen aktiviert)."""
        st = self.app.state
        printing = st.status in (1, 2, 8)
        if printing and st.print_name:
            job = self._job
            if not job or job["name"] != st.print_name:
                job = {"name": st.print_name, "progress": 0.0, "spool": None, "label": "",
                       "sure": False, "grams": 0.0, "mm": 0.0}
                self._job = job
            # Fortschritt kann am Druckende auf 0 springen -> hoechsten Wert behalten
            job["progress"] = max(job["progress"], st.progress_pct())
            if self.url():
                cur = self.current() or {}
                if cur.get("id") is not None:
                    job["spool"] = cur["id"]
                    job["label"] = f"{cur.get('vendor', '')} {cur.get('name', '')}".strip() or f"Spule {cur['id']}"
                    job["sure"] = bool(cur.get("sure") or cur.get("source") == "manuell")
            job["grams"] = self.job_grams() or job["grams"]
            if st.filament_unit == "mm" and st.filament_used:
                job["mm"] = float(st.filament_used)
            return
        if self._job and not printing:
            job, self._job = self._job, None
            finished = st.status == 4 or job["progress"] >= 99
            share = 1.0 if finished else job["progress"] / 100
            if self.report_enabled():
                threading.Thread(target=self._report, args=(job, share, finished),
                                 daemon=True).start()

    def _report(self, job, share, finished):
        """Verbrauch per PUT /api/v1/spool/{id}/use an Spoolman melden."""
        what = "Druck fertig" if finished else f"Druck abgebrochen bei {share * 100:.0f} %"
        if job["spool"] is None or not job["sure"]:
            msg = f"Spoolman: Verbrauch nicht gemeldet ({what}) – keine sicher zugeordnete Spule. " \
                  "Bitte die Spule auf der Statusseite wählen und in Spoolman nachtragen."
            logging.warning(msg)
            self.app.notify(msg)
            return
        if job["grams"]:
            body, amount = {"use_weight": round(job["grams"] * share, 2)}, f"{job['grams'] * share:.1f} g"
        elif job["mm"]:
            body, amount = {"use_length": round(job["mm"] * share, 1)}, f"{job['mm'] * share / 1000:.2f} m"
        else:
            logging.warning("Spoolman: Verbrauch unbekannt, nichts gemeldet")
            return
        if share <= 0:
            return
        try:
            req = urllib.request.Request(f"{self.url()}/api/v1/spool/{job['spool']}/use",
                                         data=json.dumps(body).encode("utf-8"), method="PUT",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                rest = json.loads(resp.read()).get("remaining_weight")
        except (OSError, ValueError) as e:
            msg = f"Spoolman: Meldung fehlgeschlagen ({amount} für {job['label']}): {e}"
            logging.error(msg)
            self.app.notify(msg)
            return
        self.refresh()
        rest_txt = f", Rest {rest:.0f} g" if isinstance(rest, (int, float)) else ""
        msg = f"Spoolman: {amount} von {job['label']} abgebucht ({what}{rest_txt})"
        logging.info(msg)
        self.app.notify(msg)

    def label(self, sp):
        f = sp.get("filament") or {}
        parts = [(f.get("vendor") or {}).get("name", ""), f.get("name", "")]
        text = " ".join(p for p in parts if p) or f"Spule {sp.get('id')}"
        rest = sp.get("remaining_weight")
        extra = ", ".join(x for x in (f.get("material", ""), f"{rest:.0f} g" if rest is not None else "") if x)
        return f"{text} ({extra})" if extra else text

    def current(self):
        """Spule fuer die Anzeige: manuell gewaehlt, sonst aus dem G-Code zugeordnet. None = kein Spoolman."""
        url = self.url()
        if not url:
            return None
        spools = self.spools()
        with self._lock:
            res = {"error": self._error, "loading": self._loading and not spools, "url": url}
        sid = str(self.app.config.get("spool_id", "") or "")
        spool, source, sure = None, "", True
        if sid:
            spool = next((sp for sp in spools if str(sp.get("id")) == sid), None)
            source = "manuell"
        fil = self.job_filament()
        if spool is None:
            spool, sure = self.match(spools, fil)
            source = "automatisch" if spool else ""
        res.update({"manual": sid, "source": source, "sure": sure, "report": self.report_enabled(),
                    "job_material": fil.get("filament_type", "")})
        if not spool:
            return res
        f = spool.get("filament") or {}
        total = spool.get("initial_weight") or f.get("weight") or 0
        rest = spool.get("remaining_weight")
        st = self.app.state
        job_g = self.job_grams(fil)
        printing = st.status in (1, 2, 8)
        res.update({
            "id": spool.get("id"), "label": self.label(spool),
            "vendor": (f.get("vendor") or {}).get("name", ""), "name": f.get("name", ""),
            "material": f.get("material", ""),
            "colors": ["#" + c.upper() for c in _spool_colors(f)] or ["#9E9E9E"],
            "remaining": round(rest) if rest is not None else None,
            "total": round(total) if total else None,
            "pct": max(0, min(100, round(100 * rest / total))) if rest is not None and total else None,
            "after": round(rest - job_g) if printing and rest is not None and job_g else None,
            "link": f"{url}/spool/show/{spool.get('id')}",
        })
        return res


# --- Videostream fuer die Statusseite ---
MAX_VIDEO_CLIENTS = 3
_video_clients = threading.BoundedSemaphore(MAX_VIDEO_CLIENTS)


def find_ffmpeg():
    """Mitgeliefertes ffmpeg (imageio-ffmpeg, auch in der exe) oder ffmpeg aus PATH."""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def parse_crop(value):
    """Gespeicherten Ausschnitt "x,y,b,h" (Anteile 0..1) lesen; None = ganzes Bild."""
    try:
        x, y, w, h = (float(v) for v in str(value or "").split(","))
    except ValueError:
        return None
    if not (0 <= x < 1 and 0 <= y < 1 and 0.02 <= w <= 1 and 0.02 <= h <= 1
            and x + w <= 1.0001 and y + h <= 1.0001):
        return None
    return x, y, w, h


def ffmpeg_input(url):
    """ffmpeg-Eingangsoptionen; RTSP ueber TCP mit 10 s Timeout."""
    args = []
    if url.lower().startswith(("rtsp://", "rtsps://")):
        args += ["-rtsp_transport", "tcp", "-timeout", "10000000"]
    return args + ["-i", url]


def video_mode(url, crop=None):
    """Wie die Statusseite den Stream zeigt:
    proxy = Bridge wandelt per ffmpeg in MJPEG um (RTSP, RTMP, HLS oder mit Ausschnitt),
    video = <video>-Element (MP4/WebM), img = direkt als Bild (MJPEG), "" = kein Stream."""
    if not url:
        return ""
    low = url.lower()
    if (low.startswith(("rtsp://", "rtsps://", "rtmp://")) or ".m3u8" in low
            or parse_crop(crop)):
        return "proxy" if find_ffmpeg() else "no_ffmpeg"
    if re.search(r"\.(mp4|webm|ogg)(\?|$)", low):
        return "video"
    return "img"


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

    def _snapshot(self):
        """Einzelbild des Streams (ganzes Bild) zum Festlegen des Ausschnitts."""
        url = self.app.config.get("video_url", "")
        ffmpeg = find_ffmpeg()
        if not url or not ffmpeg:
            self._json(404, {"error": "Kein Videostream oder kein ffmpeg"})
            return
        if not _video_clients.acquire(blocking=False):
            self._json(429, {"error": "Zu viele gleichzeitige Videoabrufe"})
            return
        cmd = ([ffmpeg, "-hide_banner", "-loglevel", "error"] + ffmpeg_input(url)
               + ["-frames:v", "1", "-vf", "scale='min(1920,iw)':-2", "-q:v", "3",
                  "-f", "image2", "-c:v", "mjpeg", "pipe:1"])
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=25, stdin=subprocess.DEVNULL,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if proc.returncode != 0 or not proc.stdout:
                logging.warning(f"Standbild fehlgeschlagen: {proc.stderr.decode('utf-8', 'replace')[-500:]}")
                self._json(502, {"error": "Standbild nicht abrufbar"})
            else:
                self._send(200, proc.stdout, "image/jpeg")
        except subprocess.TimeoutExpired:
            logging.warning("Standbild: Zeitueberschreitung")
            self._json(504, {"error": "Kamera antwortet nicht"})
        finally:
            _video_clients.release()

    def _save_spool(self):
        """Aktive Spule manuell setzen (POST mit X-Bridge-Header); leer = automatisch."""
        if self.headers.get("X-Bridge") != "1":
            self._json(403, {"error": "Forbidden"})
            return
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
        value = query.get("id", [""])[0].strip()
        if value and not value.isdigit():
            self._json(400, {"error": "Ungültige Spulen-ID"})
            return
        if value:
            self.app.config["spool_id"] = value
        else:
            self.app.config.pop("spool_id", None)
        self.app._save_config(self.app.config)
        logging.info(f"Spule: {value or 'automatisch'}")
        self._json(200, {"ok": True})

    def _save_crop(self):
        """Ausschnitt speichern (POST mit X-Bridge-Header); leerer Wert = ganzes Bild."""
        if self.headers.get("X-Bridge") != "1":
            self._json(403, {"error": "Forbidden"})
            return
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
        value = query.get("value", [""])[0].strip()
        cfg = self.app.config
        if not value:
            cfg.pop("video_crop", None)
            cfg.pop("video_aspect", None)
        else:
            crop = parse_crop(value)
            try:
                aspect = float(query.get("aspect", [""])[0])
            except ValueError:
                aspect = 0
            if not crop or not 0.1 < aspect < 10:
                self._json(400, {"error": "Ungültiger Ausschnitt"})
                return
            cfg["video_crop"] = ",".join(f"{v:.4f}" for v in crop)
            cfg["video_aspect"] = f"{aspect:.4f}"
        self.app._save_config(cfg)
        logging.info(f"Video-Ausschnitt: {cfg.get('video_crop', 'ganzes Bild')}")
        self._json(200, {"ok": True})

    def _stream_video(self):
        """Videostream per ffmpeg in MJPEG (multipart) umwandeln. ffmpeg laeuft nur,
        solange die Statusseite den Stream abruft (Play), und endet beim Stoppen."""
        url = self.app.config.get("video_url", "")
        ffmpeg = find_ffmpeg()
        crop = parse_crop(self.app.config.get("video_crop"))
        if video_mode(url, self.app.config.get("video_crop")) != "proxy" or not ffmpeg:
            self._json(404, {"error": "Kein umwandelbarer Videostream"})
            return
        if not _video_clients.acquire(blocking=False):
            self._json(429, {"error": "Zu viele gleichzeitige Videoabrufe"})
            return
        vf = "scale='min(1280,iw)':-2"
        if crop:
            # Ausschnitt in Anteilen der Bildgroesse, auf gerade Pixelzahlen gerundet
            x, y, w, h = crop
            vf = (f"crop=trunc(iw*{w:.4f}/2)*2:trunc(ih*{h:.4f}/2)*2:"
                  f"trunc(iw*{x:.4f}):trunc(ih*{y:.4f})," + vf)
        cmd = ([ffmpeg, "-hide_banner", "-loglevel", "error"] + ffmpeg_input(url)
               + ["-an", "-vf", vf, "-r", "10", "-q:v", "6", "-f", "mpjpeg", "pipe:1"])
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            logging.info("Videostream gestartet")
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace;boundary=ffmpeg")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    err = proc.stderr.read().decode("utf-8", "replace").strip()
                    if err:
                        logging.warning(f"ffmpeg: {err[-500:]}")
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # Statusseite hat den Stream beendet (Stopp)
        except OSError as e:
            logging.error(f"Videostream fehlgeschlagen: {e}")
        finally:
            if proc and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            _video_clients.release()
            logging.info("Videostream beendet")

    def _status_json(self):
        """Druckerstatus fuer die Statusseite (Geraete-Tab im Slicer)."""
        s = self.app.state
        label, sub, _color = STATUS_LABELS.get(s.status, ("Unbekannt", "", None))
        return {
            "connected": s.connected, "status": s.status, "label": label, "sub": sub,
            "printing": s.status in (1, 2, 8), "busy": self.app.is_busy(),
            "name": s.print_name, "progress": round(s.progress_pct(), 1),
            "elapsed": s.time_fmt(s.print_time), "remaining": s.time_fmt(s.print_remaining),
            "layer": s.print_layer, "layers": s.print_total_layers,
            "end": s.end_str(),
            "filament": s.filament_str() if s.filament_used else "",
            "nozzle": s.temp_str(s.nozzle_temp), "nozzle_target": s.temp_str(s.nozzle_target),
            "bed": s.temp_str(s.bed_temp), "bed_target": s.temp_str(s.bed_target),
            "printer": self.app.config.get("printer_name", ""),
            "version": APP_VERSION,
            "spool": self.app.spoolman.current(),
            "video_url": self.app.config.get("video_url", ""),
            "video_mode": video_mode(self.app.config.get("video_url", ""),
                                     self.app.config.get("video_crop")),
            "video_crop": parse_crop(self.app.config.get("video_crop")),
            "video_aspect": self.app.config.get("video_aspect", "") if parse_crop(
                self.app.config.get("video_crop")) else "",
            "ffmpeg": bool(find_ffmpeg()),
            "manual": self.app.state.connected and s.status not in (1, 2, 8) and not self.app.is_busy(),
            "extrude_ok": s.nozzle_temp >= EXTRUDE_MIN_TEMP * 100,
            "move_max": MOVE_MAX_MM,
            "xy_homed": s.xy_homed, "homing": s.homing,
            "shutdown_armed": bool(getattr(self.app, "shutdown_armed", False)),
            "extrude_min": EXTRUDE_MIN_TEMP, "nozzle_max": NOZZLE_MAX_TEMP, "bed_max": BED_MAX_TEMP,
            "nozzle_target_raw": s.nozzle_target // 100, "bed_target_raw": s.bed_target // 100,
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
        if path == "/bridge/video":
            self._stream_video()
            return
        if path == "/bridge/spools":
            sm = self.app.spoolman
            self._json(200, [{"id": sp.get("id"), "label": sm.label(sp)} for sp in sm.spools()])
            return
        if path == "/bridge/snapshot":
            self._snapshot()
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
        if self.path.split("?")[0] == "/bridge/shutdown":
            # Nur Aufheben ist ueber die Statusseite moeglich, Aktivieren nur in den Einstellungen
            if self.headers.get("X-Bridge") != "1":
                self._json(403, {"error": "Forbidden"})
                return
            if "value=off" not in self.path:
                self._json(400, {"error": "Only value=off is supported"})
                return
            if getattr(self.app, "shutdown_armed", False):
                self.app.shutdown_armed = False
                logging.info("Statusseite: Herunterfahren nach Druck aufgehoben")
                if self.app.popup:
                    self.app.popup.update_from_mqtt()
            self._json(200, {"ok": True})
            return
        if self.path.split("?")[0] == "/bridge/spool":
            self._save_spool()
            return
        if self.path.split("?")[0] == "/bridge/video_crop":
            self._save_crop()
            return
        if self.path.split("?")[0] == "/bridge/control":
            # Eigener Header: fremde Webseiten koennen ihn ohne CORS-Freigabe nicht setzen
            if self.headers.get("X-Bridge") != "1":
                self._json(403, {"error": "Forbidden"})
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            cmd = query.get("cmd", [""])[0]
            value = query.get("value", [None])[0]
            if cmd not in ("pause", "resume", "stop", "set_nozzle", "set_bed", "extrude",
                           "move_x", "move_y", "move_z", "home"):
                self._json(400, {"error": "Unknown command"})
                return
            logging.info(f"Statusseite: Befehl {cmd} {value or ''}")
            err = self.app._handle_command(cmd, value)
            if err:
                self._json(409, {"error": err})
            else:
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

    def __init__(self, root, state, config, on_command=None, spoolman=None):
        self.root = root
        self.state = state
        self.config = config
        self.on_command = on_command
        self.spoolman = spoolman
        self.popup = None
        self._drag_data = {"x": 0, "y": 0}
        self._update_job = None
        self.shutdown_info = None   # Callable: Herunterfahren nach Druck aktiv?
        self._axes_win = None       # Zusatzfenster "Achsen bewegen"
        self._cam_win = None        # Zusatzfenster "Kamera"
        self._icons = {}            # PhotoImages der Icons (Referenzen halten)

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
        name_row = tk.Frame(content, bg=BG_DARK)
        name_row.pack(fill=tk.X)
        tk.Label(name_row, text=name, fg=TEXT_WHITE, bg=BG_DARK,
                 font=("Segoe UI Semibold", 13), anchor="w").pack(side=tk.LEFT, fill=tk.X)
        # Kamera-Icon: nur sichtbar, wenn eine Videostream-URL eingerichtet ist (siehe _refresh)
        self._icons["cam"] = self._make_icon("camera", TEXT_LIGHT, BG_DARK, 22)
        self.cam_btn = tk.Label(name_row, image=self._icons["cam"], bg=BG_DARK, cursor="hand2")
        self.cam_btn.bind("<Button-1>", lambda e: self._open_camera())
        self._cam_shown = False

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

        # Temperatur per Klick setzen (nur ausserhalb von Druckauftraegen)
        self._temp_edit = None
        for which, card, target_lbl in (("nozzle", nozzle_card, self.nozzle_target_lbl),
                                        ("bed", bed_card, self.bed_target_lbl)):
            entry = tk.Entry(card, width=6, font=("Segoe UI", 10), bg=BG_DARK, fg=TEXT_WHITE,
                             insertbackground=TEXT_WHITE, relief=tk.FLAT, bd=3)
            entry.bind("<Return>", lambda e, w=which: self._submit_temp(w))
            entry.bind("<Escape>", lambda e: self._end_temp_edit())
            setattr(self, f"{which}_entry", entry)
            for widget in (card, *card.winfo_children()):
                widget.bind("<Button-1>", lambda e, w=which: self._start_temp_edit(w))
        self.temp_cards = {"nozzle": nozzle_card, "bed": bed_card}

        # --- Filament einziehen / extrudieren ---
        self.extrude_frame = tk.Frame(content, bg=BG_DARK)
        self.extrude_frame.pack(fill=tk.X, pady=(8, 0))
        ex_card = tk.Frame(self.extrude_frame, bg=BG_CARD, padx=10, pady=8)
        ex_card.pack(fill=tk.X)
        ex_row = tk.Frame(ex_card, bg=BG_CARD)
        ex_row.pack(fill=tk.X)
        self._icons["dpad"] = self._make_icon("dpad", TEXT_LIGHT, BG_CARD, 18)
        axes_btn = tk.Label(ex_row, image=self._icons["dpad"], bg=BG_CARD_HOVER, cursor="hand2",
                            padx=5, pady=4)
        axes_btn.pack(side=tk.LEFT, padx=(0, 8))
        axes_btn.bind("<Button-1>", lambda e: self._open_axes())
        tk.Label(ex_row, text="Filament", fg=TEXT_GRAY, bg=BG_CARD,
                 font=("Segoe UI", 10)).pack(side=tk.LEFT)
        self.extrude_var = tk.StringVar(value="10")
        self.extrude_entry = tk.Entry(ex_row, textvariable=self.extrude_var, width=5,
                                      font=("Segoe UI", 10), bg=BG_DARK, fg=TEXT_WHITE,
                                      disabledbackground=BG_CARD_HOVER,
                                      disabledforeground=TEXT_DARK, insertbackground=TEXT_WHITE,
                                      relief=tk.FLAT, bd=3, justify="right")
        self.extrude_entry.pack(side=tk.LEFT, padx=(8, 2))
        tk.Label(ex_row, text="mm", fg=TEXT_GRAY, bg=BG_CARD,
                 font=("Segoe UI", 10)).pack(side=tk.LEFT)
        self.extrude_btn = tk.Label(ex_row, text="▼ Extrudieren", font=("Segoe UI Semibold", 9),
                                    padx=8, pady=4)
        self.extrude_btn.pack(side=tk.RIGHT)
        self.extrude_btn.bind("<Button-1>", lambda e: self._on_extrude(1))
        self.retract_btn = tk.Label(ex_row, text="▲ Einziehen", font=("Segoe UI Semibold", 9),
                                    padx=8, pady=4)
        self.retract_btn.pack(side=tk.RIGHT, padx=(0, 6))
        self.retract_btn.bind("<Button-1>", lambda e: self._on_extrude(-1))
        self.ctrl_msg = tk.Label(ex_card, text="", fg=TEXT_DARK, bg=BG_CARD,
                                 font=("Segoe UI", 8), anchor="w", wraplength=POPUP_WIDTH - 60,
                                 justify="left")
        self.ctrl_msg.pack(fill=tk.X, pady=(4, 0))
        self._msg_until = 0
        self._extrude_enabled = False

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

        self.pause_btn = tk.Label(ctrl_card, text="❚❚ Pause", fg=TEXT_WHITE,
                                   bg=ACCENT_BLUE, font=("Segoe UI Semibold", 10),
                                   cursor="hand2", pady=6, anchor="center")
        self.pause_btn.grid(row=0, column=0, sticky="ew", padx=(0, 3))
        self.pause_btn.bind("<Button-1>", lambda e: self._on_pause())

        self.resume_btn = tk.Label(ctrl_card, text="► Weiter", fg=TEXT_WHITE,
                                    bg=ACCENT_GREEN, font=("Segoe UI Semibold", 10),
                                    cursor="hand2", pady=6, anchor="center")
        self.resume_btn.grid(row=0, column=1, sticky="ew", padx=3)
        self.resume_btn.bind("<Button-1>", lambda e: self._on_resume())

        self.stop_btn = tk.Label(ctrl_card, text="■ Stopp", fg=TEXT_WHITE,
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
        self.speed_stat = self._mini_stat(info_card, "Ende", "--", 1)
        self.filament_lbl = self._mini_stat(info_card, "Filament", "--", 2)

        # Spoolman-Spule (nur sichtbar, wenn eine Spoolman-URL eingestellt ist)
        self.spool_row = tk.Frame(info_card, bg=BG_CARD)
        self.spool_canvas = tk.Canvas(self.spool_row, width=14, height=14, bg=BG_CARD,
                                      highlightthickness=0)
        self.spool_canvas.pack(side=tk.LEFT, padx=(0, 6))
        self.spool_lbl = tk.Label(self.spool_row, text="", fg=TEXT_GRAY, bg=BG_CARD,
                                  font=("Segoe UI", 9), anchor="w")
        self.spool_lbl.pack(side=tk.LEFT, fill=tk.X)

        # --- Senden-Button ---
        btn_frame = tk.Frame(p, bg=BG_DARK, padx=pad, pady=pad)
        btn_frame.pack(fill=tk.X, side=tk.BOTTOM)

        self.send_btn = tk.Label(btn_frame, text=SEND_TEXT, fg=TEXT_WHITE,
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

    # --- Manuelle Steuerung: Temperatur und Filament ---

    def _manual_allowed(self):
        s = self.state
        return s.connected and s.status not in (1, 2, 8)

    # ---------- Icons ----------
    @staticmethod
    def _make_icon(kind, color, bg, size=20):
        """Icon mit PIL zeichnen (4-fach ueberabgetastet, 24er-Raster wie die SVGs der Statusseite)."""
        big = size * 4
        k = big / 24
        img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        if kind == "dpad":   # Steuerkreuz
            for poly in ([(9, 2), (15, 2), (15, 8), (12, 11), (9, 8)],
                         [(2, 9), (8, 9), (11, 12), (8, 15), (2, 15)],
                         [(22, 9), (22, 15), (16, 15), (13, 12), (16, 9)],
                         [(9, 22), (9, 16), (12, 13), (15, 16), (15, 22)]):
                d.polygon([(x * k, y * k) for x, y in poly], fill=color)
        else:                # Kamera: Gehaeuse, Sucher-Buckel, Objektiv
            d.rounded_rectangle([2 * k, 7 * k, 22 * k, 20 * k], radius=3 * k, fill=color)
            d.rounded_rectangle([8 * k, 4 * k, 16 * k, 8 * k], radius=1 * k, fill=color)
            d.ellipse([7.5 * k, 9 * k, 16.5 * k, 18 * k], fill=bg)
            d.ellipse([10 * k, 11.5 * k, 14 * k, 15.5 * k], fill=color)
        return ImageTk.PhotoImage(img.resize((size, size), Image.LANCZOS))

    def _place_beside(self, win):
        """Zusatzfenster links neben das Tray-Popup setzen (bzw. mittig, wenn es zu ist)."""
        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        if self.popup and self.popup.winfo_exists():
            x = max(0, self.popup.winfo_rootx() - w - 16)
            y = max(0, self.popup.winfo_rooty() + 40)
        else:
            x = (win.winfo_screenwidth() - w) // 2
            y = (win.winfo_screenheight() - h) // 2
        win.geometry(f"+{x}+{y}")

    # ---------- Zusatzfenster: Achsen bewegen ----------
    def _open_axes(self):
        """Achsen-Steuerung wie das Achsen-Panel der Statusseite, als eigenes Fenster."""
        if self._axes_win and self._axes_win.winfo_exists():
            self._axes_win.lift()
            return
        win = tk.Toplevel(self.root)
        win.title(f"{APP_NAME} – Achsen bewegen")
        win.configure(bg=BG_DARK)
        win.resizable(False, False)
        win.attributes("-topmost", True)
        self._axes_win = win
        body = tk.Frame(win, bg=BG_DARK, padx=16, pady=14)
        body.pack(fill=tk.BOTH)

        top = tk.Frame(body, bg=BG_DARK)
        top.pack(fill=tk.X)
        tk.Label(top, text="Weite", fg=TEXT_GRAY, bg=BG_DARK, font=("Segoe UI", 10)).pack(side=tk.LEFT)
        self.axes_var = tk.StringVar(value="10")
        tk.Entry(top, textvariable=self.axes_var, width=6, font=("Segoe UI", 10), bg=BG_CARD,
                 fg=TEXT_WHITE, insertbackground=TEXT_WHITE, relief=tk.FLAT, bd=3,
                 justify="right").pack(side=tk.LEFT, padx=(8, 4))
        tk.Label(top, text="mm", fg=TEXT_GRAY, bg=BG_DARK, font=("Segoe UI", 10)).pack(side=tk.LEFT)

        pad = tk.Frame(body, bg=BG_DARK)
        pad.pack(pady=(12, 0))
        grid = tk.Frame(pad, bg=BG_DARK)
        grid.pack(side=tk.LEFT)
        self._axes_btns = {}

        def button(parent, key, text, cmd, sign):
            b = tk.Label(parent, text=text, font=("Segoe UI Semibold", 10), width=8, pady=8)
            b.bind("<Button-1>", lambda e: self._axes_click(key, cmd, sign))
            self._axes_btns[key] = b
            return b

        button(grid, "y+", "▲ Y+", "move_y", 1).grid(row=0, column=1, padx=3, pady=3)
        button(grid, "x-", "◀ X−", "move_x", -1).grid(row=1, column=0, padx=3, pady=3)
        button(grid, "home", "⌂ Home", "home", 0).grid(row=1, column=1, padx=3, pady=3)
        button(grid, "x+", "X+ ▶", "move_x", 1).grid(row=1, column=2, padx=3, pady=3)
        button(grid, "y-", "▼ Y−", "move_y", -1).grid(row=2, column=1, padx=3, pady=3)
        zcol = tk.Frame(pad, bg=BG_DARK)
        zcol.pack(side=tk.LEFT, padx=(14, 0))
        button(zcol, "z+", "▲ Z hoch", "move_z", 1).pack(pady=3)
        button(zcol, "z-", "▼ Z runter", "move_z", -1).pack(pady=3)

        self.axes_hint = tk.Label(body, text="", fg=TEXT_GRAY, bg=BG_DARK, font=("Segoe UI", 9),
                                  wraplength=330, justify="left", anchor="w")
        self.axes_hint.pack(fill=tk.X, pady=(12, 0))
        self.axes_msg = tk.Label(body, text="", fg=TEXT_GRAY, bg=BG_DARK, font=("Segoe UI", 9),
                                 wraplength=330, justify="left", anchor="w")
        self.axes_msg.pack(fill=tk.X, pady=(4, 0))
        self._axes_on = {}
        win.bind("<Escape>", lambda e: win.destroy())
        self._refresh_axes()
        self._place_beside(win)
        win.focus_force()

    def _refresh_axes(self):
        """Knoepfe je nach Zustand freigeben: X/Y erst nach abgeschlossener Referenzfahrt."""
        win = self._axes_win
        if not (win and win.winfo_exists()):
            return
        s = self.state
        manual = self._manual_allowed()
        for key, b in self._axes_btns.items():
            on = manual and not s.homing and not (key[0] in "xy" and not s.xy_homed)
            self._axes_on[key] = on
            if on:
                b.config(bg=ACCENT_BLUE if key == "home" else BG_CARD_HOVER, fg=TEXT_WHITE,
                         cursor="hand2")
            else:
                b.config(bg=BG_CARD, fg=TEXT_DARK, cursor="arrow")
        self.axes_hint.config(
            text="Keine Verbindung zum Drucker." if not s.connected else
            "Während eines Druckauftrags gesperrt." if not manual else
            "Referenzfahrt läuft …" if s.homing else
            "X und Y sind gesperrt, bis „Home“ ausgeführt wurde – ohne Referenzfahrt "
            "verweigert der Drucker diese Achsen. Z ist frei." if not s.xy_homed else
            "Achsen referenziert.")
        win.after(500, self._refresh_axes)

    def _axes_click(self, key, cmd, sign):
        if not self._axes_on.get(key):
            return
        win = self._axes_win
        if cmd == "home":
            if not tk.messagebox.askyesno(APP_NAME, "Alle Achsen referenzieren (Home)?", parent=win):
                return
            value, ok_text = None, "Referenzfahrt gestartet."
        else:
            try:
                dist = abs(float(self.axes_var.get().strip().replace(",", ".")))
            except ValueError:
                dist = 0
            if not 0 < dist <= MOVE_MAX_MM:
                self.axes_msg.config(text=f"Weite: 0,1 bis {MOVE_MAX_MM} mm.", fg=ACCENT_RED)
                return
            value = dist * sign
            ok_text = f"{cmd[-1].upper()} {'+' if sign > 0 else '−'}{dist:g} mm gesendet."
        self.axes_msg.config(text="Sende …", fg=TEXT_GRAY)

        result = {}

        def run():   # Bewegungen warten auf die Antwort des Druckers -> nicht im GUI-Thread
            result["err"] = self.on_command(cmd, value) if self.on_command else "Nicht verfügbar"

        def poll():  # Ergebnis im GUI-Thread anzeigen (Tk nicht aus dem Hintergrund-Thread)
            if not win.winfo_exists():
                return
            if "err" not in result:
                win.after(100, poll)
                return
            err = result["err"]
            self.axes_msg.config(text=err or ok_text, fg=ACCENT_RED if err else ACCENT_GREEN)
        threading.Thread(target=run, daemon=True).start()
        poll()

    # ---------- Zusatzfenster: Kamera ----------
    def _video_source(self):
        """URL, die das Kamera-Fenster liest: der MJPEG-Proxy der Bridge oder die URL selbst."""
        url = self.config.get("video_url", "")
        mode = video_mode(url, self.config.get("video_crop"))
        if mode == "proxy":
            host = self.config.get("octoprint_host", "127.0.0.1")
            if host in ("", "0.0.0.0", "::"):
                host = "127.0.0.1"
            return mode, f"http://{host}:{self.config.get('octoprint_port', 5000)}/bridge/video"
        return mode, url

    def _open_camera(self):
        if self._cam_win and self._cam_win.winfo_exists():
            self._cam_win.lift()
            return
        mode, src = self._video_source()
        win = tk.Toplevel(self.root)
        win.title(f"{APP_NAME} – Kamera")
        win.configure(bg=BG_DARK)
        win.resizable(False, False)
        win.attributes("-topmost", True)
        self._cam_win = win
        stop = threading.Event()
        lbl = tk.Label(win, text="Verbinde …", fg=TEXT_GRAY, bg="#000000", font=("Segoe UI", 10),
                       width=60, height=18)
        lbl.pack(padx=10, pady=10)

        def close():
            stop.set()
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda e: close())

        if mode not in ("proxy", "img"):
            lbl.config(text="Dieser Stream lässt sich nur auf der Statusseite anzeigen."
                       if mode == "video" else "ffmpeg fehlt – der Stream ist nicht verfügbar.")
        else:
            frame = {}
            threading.Thread(target=self._camera_reader, args=(src, frame, stop),
                             daemon=True).start()

            def tick():
                if stop.is_set() or not win.winfo_exists():
                    return
                img = frame.pop("img", None)
                if img is not None:
                    photo = ImageTk.PhotoImage(img)
                    lbl.config(image=photo, text="", width=img.width, height=img.height)
                    lbl.image = photo
                elif frame.get("err") and not getattr(lbl, "image", None):
                    lbl.config(text=frame["err"])
                win.after(60, tick)
            tick()
        self._place_beside(win)

    @staticmethod
    def _camera_reader(src, frame, stop):
        """Liest MJPEG (multipart/x-mixed-replace) oder Einzelbilder; legt das neueste Bild
        verkleinert in frame["img"]. Endet der Stream (Einzelbild-URL), wird neu geladen."""
        while not stop.is_set():
            try:
                with urllib.request.urlopen(src, timeout=15) as r:
                    read = getattr(r, "read1", r.read)
                    buf = b""
                    while not stop.is_set():
                        chunk = read(65536)
                        if not chunk:
                            break
                        buf += chunk
                        while True:
                            a = buf.find(b"\xff\xd8")
                            b = buf.find(b"\xff\xd9", a + 2) if a >= 0 else -1
                            if b < 0:
                                break
                            jpg, buf = buf[a:b + 2], buf[b + 2:]
                            try:
                                img = Image.open(io.BytesIO(jpg))
                                img.load()
                            except OSError:
                                continue
                            img.thumbnail((CAMERA_MAX_W, CAMERA_MAX_W))
                            frame["img"] = img
                            frame.pop("err", None)
                        if len(buf) > 8_000_000:   # Schutz bei kaputtem Stream
                            buf = b""
            except Exception as e:
                frame["err"] = f"Kein Bild von der Kamera ({e})."
            stop.wait(1)

    def _show_msg(self, text, color=TEXT_GRAY, seconds=5):
        self.ctrl_msg.config(text=text, fg=color)
        self._msg_until = time.time() + seconds

    def _start_temp_edit(self, which):
        if not self._manual_allowed():
            self._show_msg("Temperatur ist während eines Druckauftrags nicht änderbar.",
                           ACCENT_ORANGE)
            return
        if self._temp_edit == which:
            return
        self._end_temp_edit()
        self._temp_edit = which
        target = self.state.nozzle_target if which == "nozzle" else self.state.bed_target
        lbl = self.nozzle_target_lbl if which == "nozzle" else self.bed_target_lbl
        entry = getattr(self, f"{which}_entry")
        lbl.pack_forget()
        entry.delete(0, tk.END)
        entry.insert(0, str(target // 100) if target > 0 else "")
        entry.pack(fill=tk.X, pady=(2, 0))
        entry.focus_force()
        entry.select_range(0, tk.END)
        limit = NOZZLE_MAX_TEMP if which == "nozzle" else BED_MAX_TEMP
        self._show_msg(f"Zieltemperatur eingeben (0–{limit} °C), Enter zum Senden, "
                       "Esc zum Abbrechen. 0 schaltet die Heizung aus.", TEXT_GRAY, 30)

    def _end_temp_edit(self):
        if not self._temp_edit:
            return
        which = self._temp_edit
        self._temp_edit = None
        getattr(self, f"{which}_entry").pack_forget()
        lbl = self.nozzle_target_lbl if which == "nozzle" else self.bed_target_lbl
        lbl.pack(fill=tk.X)
        self._show_msg("", seconds=0)

    def _submit_temp(self, which):
        value = getattr(self, f"{which}_entry").get().strip().replace(",", ".")
        cmd = "set_nozzle" if which == "nozzle" else "set_bed"
        err = self.on_command(cmd, value) if self.on_command else "Nicht verfügbar"
        if err:
            self._show_msg(err, ACCENT_RED, 30)
            return
        self._end_temp_edit()
        name = "Düse" if which == "nozzle" else "Heizbett"
        self._show_msg(f"{name}: Ziel {float(value):.0f} °C gesendet.", ACCENT_GREEN)

    def _on_extrude(self, direction):
        if not self._extrude_enabled:
            return
        value = self.extrude_var.get().strip().replace(",", ".")
        try:
            mm = abs(float(value)) * direction
        except ValueError:
            self._show_msg("Bitte eine Zahl in mm eingeben.", ACCENT_RED)
            return
        err = self.on_command("extrude", mm) if self.on_command else "Nicht verfügbar"
        if err:
            self._show_msg(err, ACCENT_RED)
        else:
            what = "eingezogen" if direction < 0 else "extrudiert"
            self._show_msg(f"{abs(mm):g} mm werden {what}.", ACCENT_GREEN)

    def _refresh_manual(self):
        """Temperaturkarten und Filament-Steuerung je nach Druckerzustand freigeben."""
        s = self.state
        allowed = self._manual_allowed()
        for card in self.temp_cards.values():
            cursor = "hand2" if allowed else "arrow"
            for widget in (card, *card.winfo_children()):
                widget.config(cursor=cursor)
        if not allowed and self._temp_edit:
            self._end_temp_edit()
        self._extrude_enabled = allowed and s.nozzle_temp >= EXTRUDE_MIN_TEMP * 100
        state = tk.NORMAL if self._extrude_enabled else tk.DISABLED
        self.extrude_entry.config(state=state)
        for btn, color in ((self.retract_btn, ACCENT_BLUE), (self.extrude_btn, ACCENT_GREEN)):
            if self._extrude_enabled:
                btn.config(bg=color, fg=TEXT_WHITE, cursor="hand2")
            else:
                btn.config(bg=BG_CARD_HOVER, fg=TEXT_DARK, cursor="arrow")
        if time.time() >= self._msg_until:
            if not s.connected:
                hint = "Keine Verbindung zum Drucker."
            elif not allowed:
                hint = "Während eines Druckauftrags gesperrt."
            elif not self._extrude_enabled:
                hint = (f"Einziehen/Extrudieren ab {EXTRUDE_MIN_TEMP} °C Düsentemperatur – "
                        "Düse anklicken zum Aufheizen.")
            else:
                hint = "Temperatur anklicken, um eine Zieltemperatur zu setzen."
            self.ctrl_msg.config(text=hint, fg=TEXT_DARK)

    def _on_pause(self):
        if self.on_command:
            self.on_command("pause", None)

    def _on_resume(self):
        if self.on_command:
            self.on_command("resume", None)

    def _on_stop(self):
        if self.on_command:
            self.on_command("stop", None)

    def _send_locked(self):
        """Senden gesperrt, solange der Drucker druckt, pausiert oder aufheizt."""
        return self.state.status in (1, 2, 8)

    def _refresh_send_btn(self):
        """Senden-Button grau/inaktiv waehrend eines Drucks (Transfer-Anzeigen nicht ueberschreiben)."""
        if not (hasattr(self, "send_btn") and self.send_btn.winfo_exists()):
            return
        if self.send_btn.cget("text") not in (SEND_TEXT, SEND_LOCKED_TEXT):
            return   # Transfer-Status ("Sende: 42%", "Gesendet!" …) bleibt stehen
        if self._send_locked():
            self.send_btn.config(text=SEND_LOCKED_TEXT, bg=BG_CARD, fg=TEXT_DARK, cursor="arrow")
        else:
            self.send_btn.config(text=SEND_TEXT, bg=ACCENT_GREEN, fg=TEXT_WHITE, cursor="hand2")

    def _on_send(self):
        if self._send_locked():
            return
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
            self.send_btn.config(text=text, bg=color, fg=TEXT_WHITE)
            self._refresh_send_btn()

    def _schedule_update(self):
        if self.popup and self.popup.winfo_exists():
            self._refresh()
            self._update_job = self.popup.after(1000, self._schedule_update)

    def _refresh(self):
        """Aktualisiert alle Anzeigeelemente."""
        s = self.state

        has_cam = bool(self.config.get("video_url"))
        if has_cam != self._cam_shown:
            if has_cam:
                self.cam_btn.pack(side=tk.RIGHT)
            else:
                self.cam_btn.pack_forget()
            self._cam_shown = has_cam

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

        self._refresh_send_btn()

        # Druck-Info + Steuerung
        is_printing = s.status in (1, 2, 8)
        if is_printing:
            self.print_name_lbl.config(text=s.print_name or "Unbekannt")
            pct = s.progress_pct()
            self.progress_bar.place(relwidth=max(0.01, pct / 100))
            self.progress_lbl.config(text=f"{pct:.1f}%")

            elapsed = s.time_fmt(s.print_time)
            remaining = s.time_fmt(s.print_remaining)
            self.time_lbl.config(text=f"Rest: {remaining}  ·  Dauer: {elapsed}  ·  Ende: {s.end_str()}")

            if s.print_total_layers > 0:
                self.layer_lbl.config(text=f"Layer: {s.print_layer} / {s.print_total_layers}")
            else:
                self.layer_lbl.config(text="")

            # Filament/Ende stehen in der Info-Leiste; hier nur der Shutdown-Hinweis
            armed = self.shutdown_info() if self.shutdown_info else False
            self.speed_lbl.config(text="⏻ PC wird nach diesem Druck heruntergefahren" if armed else "",
                                  fg=ACCENT_ORANGE)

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

        self._refresh_manual()

        # Mini-Stats
        fan_pct = f"{s.fan}%" if s.fan > 0 else "Aus"
        self.fan_lbl.config(text=fan_pct)

        # 1006 "value" ist keine mm/s-Angabe -> statt Tempo das Druckende zeigen
        self.speed_stat.config(text=s.end_str() if s.status in (1, 2, 8) else "--")

        filament = s.filament_str() if s.filament_used > 0 else "--"
        self.filament_lbl.config(text=filament)
        self._refresh_spool()

    def _refresh_spool(self):
        """Spoolman-Zeile: Farbe(n), Spulenname und Restmenge."""
        sp = self.spoolman.current() if self.spoolman else None
        if sp is None:
            self.spool_row.grid_remove()
            return
        self.spool_row.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.spool_canvas.delete("all")
        colors = sp.get("colors") or ["#444444"]
        width = 14 / len(colors)
        for i, color in enumerate(colors):
            self.spool_canvas.create_rectangle(i * width, 0, (i + 1) * width, 14,
                                               fill=color, outline="")
        if sp.get("id") is None:
            text = sp.get("error") or ("Lade Spulen …" if sp.get("loading")
                                       else "Spoolman: keine passende Spule")
        else:
            name = f"{sp.get('vendor', '')} {sp.get('name', '')}".strip()
            if len(name) > 30:
                name = name[:29] + "…"
            rest = f" · {sp['remaining']} g" if sp.get("remaining") is not None else ""
            pct = f" ({sp['pct']} %)" if sp.get("pct") is not None else ""
            mark = "" if sp.get("sure") or sp.get("source") == "manuell" else " ?"
            text = f"{name}{rest}{pct}{mark}"
        self.spool_lbl.config(text=text)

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
        self.spoolman = Spoolman(self)
        self.shutdown_armed = False   # "PC nach aktuellem Druck herunterfahren" (nicht gespeichert)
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
        win.title(f"{APP_NAME} {APP_VERSION} – Einstellungen")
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
            if key == "finish_url":
                # Feld + Haken "aktiv" in einer Zeile
                row_frame = tk.Frame(win, bg=BG_DARK)
                row_frame.grid(row=i, column=1, sticky="we", padx=(0, 20), pady=3)
                entry.configure(width=38)
                entry.pack(in_=row_frame, side=tk.LEFT, fill=tk.X, expand=True)
                entry.lift(row_frame)  # Feld wurde vor dem Rahmen erzeugt -> nach vorn holen
                finish_var = tk.BooleanVar(value=bool(self.config.get("finish_url_active")))
                tk.Checkbutton(row_frame, text="aktiv", variable=finish_var, fg=TEXT_GRAY,
                               bg=BG_DARK, selectcolor=BG_CARD, activebackground=BG_DARK,
                               activeforeground=TEXT_WHITE, font=("Segoe UI", 9)
                               ).pack(side=tk.LEFT, padx=(8, 0))
            else:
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

        report_var = tk.BooleanVar(value=bool(self.config.get("spoolman_report")))
        tk.Checkbutton(win, text="Verbrauch nach jedem Druck an Spoolman melden", variable=report_var,
                       fg=TEXT_GRAY, bg=BG_DARK, selectcolor=BG_CARD, activebackground=BG_DARK,
                       activeforeground=TEXT_WHITE, font=("Segoe UI", 9)
                       ).grid(row=row + 1, column=1, sticky="w")
        row += 1
        autostart_var = tk.BooleanVar(value=autostart_enabled())
        tk.Checkbutton(win, text="Mit Windows starten", variable=autostart_var,
                       fg=TEXT_GRAY, bg=BG_DARK, selectcolor=BG_CARD, activebackground=BG_DARK,
                       activeforeground=TEXT_WHITE, font=("Segoe UI", 9)
                       ).grid(row=row + 1, column=1, sticky="w")
        row += 1

        status_lbl.grid(row=row + 1, column=0, columnspan=2, sticky="w", padx=20)
        error_lbl = tk.Label(win, text="", fg=ACCENT_RED, bg=BG_DARK,
                             font=("Segoe UI", 9), wraplength=520, justify="left")
        error_lbl.grid(row=row + 2, column=0, columnspan=2, sticky="w", padx=20)

        def save():
            new = {k: v.get().strip() for k, v in vars_.items()}
            new["spoolman_report"] = report_var.get()
            new["finish_url_active"] = finish_var.get()
            err = self._validate_config(new)
            if err:
                error_lbl.configure(text=err)
                return
            if autostart_var.get() != autostart_enabled():
                try:
                    set_autostart(autostart_var.get())
                    logging.info(f"Autostart {'aktiviert' if autostart_var.get() else 'deaktiviert'}")
                except OSError as e:
                    error_lbl.configure(text=f"Autostart konnte nicht geändert werden: {e}")
                    return
            new["octoprint_port"] = int(new["octoprint_port"])
            self._apply_config(new)
            win.destroy()

        btns = tk.Frame(win, bg=BG_DARK)
        btns.grid(row=row + 3, column=0, columnspan=2, sticky="we", padx=20, pady=(8, 16))

        def shutdown_text():
            return ("Herunterfahren nach Druck aufheben" if self.shutdown_armed
                    else "PC nach aktuellem Druck herunterfahren")

        def toggle_shutdown():
            """Nur fuer den laufenden Druck; wird nicht gespeichert."""
            if not self.shutdown_armed and not self.is_busy():
                error_lbl.configure(text="Es läuft gerade kein Druck.")
                return
            self.shutdown_armed = not self.shutdown_armed
            logging.info(f"PC nach aktuellem Druck herunterfahren: {self.shutdown_armed}")
            shutdown_btn.configure(text=shutdown_text(),
                                   bg=ACCENT_ORANGE if self.shutdown_armed else BG_CARD)
            error_lbl.configure(text="")
            if self.popup:
                self.popup.update_from_mqtt()

        shutdown_btn = tk.Button(btns, text=shutdown_text(), command=toggle_shutdown,
                                 bg=ACCENT_ORANGE if self.shutdown_armed else BG_CARD,
                                 fg=TEXT_WHITE, font=("Segoe UI", 10), relief=tk.FLAT,
                                 cursor="hand2", padx=14, pady=4)
        shutdown_btn.pack(side=tk.LEFT)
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
        if new.get("video_url") and not re.fullmatch(r"(https?|rtsps?|rtmp)://\S+", new["video_url"]):
            return "Videostream-URL muss mit http://, https:// oder rtsp:// beginnen."
        if new.get("spoolman_url") and not re.fullmatch(r"https?://\S+", new["spoolman_url"]):
            return "Spoolman-URL muss mit http:// oder https:// beginnen (z. B. http://192.168.1.20:7912)."
        if new.get("finish_url") and not re.fullmatch(r"https?://\S+", new["finish_url"]):
            return "Webhook-URL muss mit http:// oder https:// beginnen."
        if new.get("finish_url_active") and not new.get("finish_url"):
            return "Zum Aktivieren des Webhooks bitte eine URL eintragen."
        if new.get("spoolman_report") and not new.get("spoolman_url"):
            return "Zum Melden des Verbrauchs bitte eine Spoolman-URL eintragen."
        return None

    def _apply_config(self, new):
        """Speichern und MQTT/OctoPrint mit den neuen Werten neu starten."""
        old = dict(self.config)
        # Im selben dict aendern: Popup und Server halten eine Referenz darauf
        self.config.clear()
        self.config.update(new)
        # Manuell gewaehlte Spule gilt nur fuer dieselbe Spoolman-Instanz
        if old.get("spoolman_url") == new.get("spoolman_url") and old.get("spool_id"):
            self.config["spool_id"] = old["spool_id"]
        self.spoolman.refresh()
        # Bildausschnitt gilt nur fuer dieselbe Kamera-URL
        if old.get("video_url") == new.get("video_url"):
            for key in ("video_crop", "video_aspect"):
                if key in old:
                    self.config[key] = old[key]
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

    def _on_mqtt_update(self):
        """MQTT-Update: Popup aktualisieren, Druck fuer die Spoolman-Meldung verfolgen."""
        if self.popup:
            self.popup.update_from_mqtt()
        try:
            self.spoolman.track()
        except Exception as e:  # Spoolman darf MQTT nie stoeren
            logging.error(f"Spoolman-Verfolgung: {e}")
        try:
            self._track_print_end()
        except Exception as e:
            logging.error(f"Druckende-Verfolgung: {e}")

    def _track_print_end(self):
        """Laufenden Druck merken; beim Ende (fertig oder abgebrochen) ggf. Webhook-Popup zeigen."""
        st = self.state
        printing = st.status in (1, 2, 8)
        job = getattr(self, "_end_job", None)
        if printing and st.print_name:
            if not job or job["file"] != st.print_name:
                job = {"file": st.print_name, "progress": 0.0, "elapsed": 0}
                self._end_job = job
            job["progress"] = max(job["progress"], st.progress_pct())
            job["elapsed"] = max(job["elapsed"], int(st.print_time or 0))
            return
        if job and not printing:
            self._end_job = None
            finished = st.status == 4 or job["progress"] >= 99
            if self.shutdown_armed:
                self.shutdown_armed = False   # gilt nur fuer diesen einen Druck
                logging.info("Druckende: PC wird nach Countdown heruntergefahren")
                if self.root:
                    self.root.after(0, lambda: self._show_shutdown_popup(job["file"], finished))
            url = str(self.config.get("finish_url", "") or "").strip()
            if not (url and self.config.get("finish_url_active")):
                return
            grams = self.spoolman.job_grams() if self.spoolman else 0
            payload = {
                "event": "print_finished" if finished else "print_cancelled",
                "result": "finished" if finished else "cancelled",
                "printer": self.config.get("printer_name", ""),
                "file": job["file"],
                "progress": round(100.0 if finished else job["progress"], 1),
                "duration": st.time_fmt(job["elapsed"]),
                "duration_s": job["elapsed"],
                "filament_g": round(grams * (1 if finished else job["progress"] / 100), 1),
                "bridge": f"{APP_NAME} {APP_VERSION}",
            }
            if self.root:
                self.root.after(0, lambda: self._show_finish_popup(url, payload))

    def _show_shutdown_popup(self, file_name, finished, delay=SHUTDOWN_DELAY_S):
        """Countdown-Fenster; danach wird der PC hart heruntergefahren, Abbrechen verhindert es."""
        win = tk.Toplevel(self.root)
        win.title(f"{APP_NAME} – PC herunterfahren")
        win.configure(bg=BG_DARK)
        win.resizable(False, False)
        win.attributes("-topmost", True)
        tk.Label(win, text="PC wird heruntergefahren", fg=ACCENT_ORANGE, bg=BG_DARK,
                 font=("Segoe UI Semibold", 14)).pack(anchor="w", padx=20, pady=(16, 2))
        tk.Label(win, text=f"{'Druck beendet' if finished else 'Druck abgebrochen'}: {file_name}",
                 fg=TEXT_GRAY, bg=BG_DARK, font=("Segoe UI", 9), wraplength=440,
                 justify="left").pack(anchor="w", padx=20)
        count_lbl = tk.Label(win, text="", fg=TEXT_WHITE, bg=BG_DARK, font=("Segoe UI", 11))
        count_lbl.pack(anchor="w", padx=20, pady=(12, 2))
        tk.Label(win, text="Offene Programme werden ohne Rückfrage geschlossen – "
                           "nicht gespeicherte Daten gehen verloren.",
                 fg=TEXT_GRAY, bg=BG_DARK, font=("Segoe UI", 9), wraplength=440,
                 justify="left").pack(anchor="w", padx=20)
        btns = tk.Frame(win, bg=BG_DARK)
        btns.pack(fill=tk.X, padx=20, pady=(14, 16))
        state = {"left": delay, "job": None, "done": False}

        def close():
            if state["job"]:
                win.after_cancel(state["job"])
            state["done"] = True
            win.destroy()

        def fire():
            if state["done"]:
                return
            close()
            logging.info("PC wird jetzt heruntergefahren")
            try:
                shutdown_pc()
            except (OSError, subprocess.CalledProcessError) as e:
                logging.error(f"Herunterfahren fehlgeschlagen: {e}")
                self.notify(f"Herunterfahren fehlgeschlagen: {e}")

        def cancel():
            logging.info("Herunterfahren nach Druckende abgebrochen")
            close()

        def tick():
            if state["left"] <= 0:
                fire()
                return
            count_lbl.configure(text=f"Herunterfahren in {state['left']} Sekunden")
            state["left"] -= 1
            state["job"] = win.after(1000, tick)

        tk.Button(btns, text="Abbrechen", command=cancel, bg=ACCENT_GREEN, fg=TEXT_WHITE,
                  font=("Segoe UI Semibold", 10), relief=tk.FLAT, cursor="hand2",
                  padx=14, pady=4).pack(side=tk.RIGHT, padx=(8, 0))
        tk.Button(btns, text="Jetzt herunterfahren", command=fire, bg=BG_CARD, fg=TEXT_LIGHT,
                  font=("Segoe UI", 10), relief=tk.FLAT, cursor="hand2",
                  padx=14, pady=4).pack(side=tk.RIGHT)
        win.protocol("WM_DELETE_WINDOW", cancel)
        win.bind("<Escape>", lambda e: cancel())
        tick()
        win.update_idletasks()
        x = (win.winfo_screenwidth() - win.winfo_width()) // 2
        y = (win.winfo_screenheight() - win.winfo_height()) // 2 + 60   # unter dem Webhook-Fenster
        win.geometry(f"+{x}+{y}")
        win.lift()
        win.focus_force()
        return win

    def _show_finish_popup(self, url, payload, delay=FINISH_DELAY_S):
        """Popup "Druck beendet" mit Countdown; danach Webhook aufrufen, Abbrechen verhindert es."""
        win = tk.Toplevel(self.root)
        win.title(f"{APP_NAME} – Druck beendet")
        win.configure(bg=BG_DARK)
        win.resizable(False, False)
        win.attributes("-topmost", True)
        finished = payload["result"] == "finished"
        tk.Label(win, text="Druck beendet" if finished else "Druck abgebrochen",
                 fg=ACCENT_GREEN if finished else ACCENT_ORANGE, bg=BG_DARK,
                 font=("Segoe UI Semibold", 14)).pack(anchor="w", padx=20, pady=(16, 2))
        tk.Label(win, text=payload["file"], fg=TEXT_GRAY, bg=BG_DARK, font=("Segoe UI", 9),
                 wraplength=440, justify="left").pack(anchor="w", padx=20)
        count_lbl = tk.Label(win, text="", fg=TEXT_WHITE, bg=BG_DARK, font=("Segoe UI", 11))
        count_lbl.pack(anchor="w", padx=20, pady=(12, 2))
        shown = url if len(url) <= 70 else url[:67] + "…"
        tk.Label(win, text=shown, fg=TEXT_LIGHT, bg=BG_CARD, font=("Consolas", 9),
                 padx=8, pady=4, anchor="w").pack(fill=tk.X, padx=20)
        btns = tk.Frame(win, bg=BG_DARK)
        btns.pack(fill=tk.X, padx=20, pady=(14, 16))
        state = {"left": delay, "job": None, "done": False}

        def close():
            if state["job"]:
                win.after_cancel(state["job"])
            state["done"] = True
            win.destroy()

        def fire():
            if state["done"]:
                return
            close()

            def work():
                try:
                    code = call_webhook(url, payload)
                    logging.info(f"Webhook nach Druckende aufgerufen: HTTP {code}")
                    self.notify(f"Webhook aufgerufen (HTTP {code})")
                except (OSError, ValueError) as e:
                    logging.error(f"Webhook fehlgeschlagen: {e}")
                    self.notify(f"Webhook fehlgeschlagen: {e}")
            threading.Thread(target=work, daemon=True).start()

        def cancel():
            logging.info("Webhook nach Druckende abgebrochen")
            close()

        def tick():
            if state["left"] <= 0:
                fire()
                return
            count_lbl.configure(text=f"Rufe in {state['left']} Sekunden folgenden Link auf:")
            state["left"] -= 1
            state["job"] = win.after(1000, tick)

        tk.Button(btns, text="Abbrechen", command=cancel, bg=BG_CARD, fg=TEXT_LIGHT,
                  font=("Segoe UI", 10), relief=tk.FLAT, cursor="hand2",
                  padx=14, pady=4).pack(side=tk.RIGHT, padx=(8, 0))
        tk.Button(btns, text="Jetzt aufrufen", command=fire, bg=ACCENT_GREEN, fg=TEXT_WHITE,
                  font=("Segoe UI Semibold", 10), relief=tk.FLAT, cursor="hand2",
                  padx=14, pady=4).pack(side=tk.RIGHT)
        win.protocol("WM_DELETE_WINDOW", cancel)
        win.bind("<Escape>", lambda e: cancel())
        tick()
        win.update_idletasks()
        x = (win.winfo_screenwidth() - win.winfo_width()) // 2
        y = (win.winfo_screenheight() - win.winfo_height()) // 3
        win.geometry(f"+{x}+{y}")
        win.lift()
        win.focus_force()
        return win

    def notify(self, text):
        """Tray-Benachrichtigung (falls das Tray-Icon laeuft)."""
        if self.tray_icon:
            try:
                self.tray_icon.notify(text[:250], APP_NAME)
            except Exception:
                pass

    def _start_mqtt(self):
        self.mqtt_client = AnkerMQTT(
            self.config, self.state,
            on_update=self._on_mqtt_update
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
            if self.state.status in (1, 2, 8):
                logging.warning("Senden abgelehnt: Drucker druckt gerade")
                return
            threading.Thread(target=self._send_file, args=(arg,), daemon=True).start()
        elif cmd in ("set_nozzle", "set_bed", "extrude", "move_x", "move_y", "move_z", "home"):
            err = self.manual_control_error(cmd, arg)
            if err:
                logging.warning(f"Befehl {cmd} {arg} abgelehnt: {err}")
                return err
            if cmd == "extrude":
                self.mqtt_client.extrude(float(arg))
            elif cmd.startswith("move_"):
                err = self.mqtt_client.move(cmd[-1].upper(), float(arg))
                if err:
                    logging.warning(f"Befehl {cmd} {arg}: {err}")
                    return err
            elif cmd == "home":
                self.state.homing = True   # sofort sichtbar, bevor der Thread startet
                threading.Thread(target=self.mqtt_client.home, daemon=True).start()
            else:
                self.mqtt_client.set_temperature("nozzle" if cmd == "set_nozzle" else "bed", arg)
        return None

    def manual_control_error(self, cmd, value):
        """Prueft Temperatur-, Extrusions- und Achsbefehle. Rueckgabe: Fehlertext oder None."""
        s = self.state
        if not self.mqtt_client or not s.connected:
            return "Keine Verbindung zum Drucker."
        if self.is_busy() or s.status in (1, 2, 8):
            return "Während eines Druckauftrags nicht möglich."
        if s.homing and cmd in ("home", "move_x", "move_y", "move_z"):
            return "Referenzfahrt läuft – bitte warten."
        if cmd == "home":
            return None
        if cmd in ("move_x", "move_y") and not s.xy_homed:
            return "X/Y erst nach „Home“ möglich."
        try:
            value = float(value)
        except (TypeError, ValueError):
            return "Bitte eine Zahl eingeben."
        if cmd == "set_nozzle" and not 0 <= value <= NOZZLE_MAX_TEMP:
            return f"Düse: 0 bis {NOZZLE_MAX_TEMP} °C."
        if cmd == "set_bed" and not 0 <= value <= BED_MAX_TEMP:
            return f"Heizbett: 0 bis {BED_MAX_TEMP} °C."
        if cmd in ("move_x", "move_y", "move_z") and not 0 < abs(value) <= MOVE_MAX_MM:
            return f"Weite: 0,1 bis {MOVE_MAX_MM} mm."
        if cmd == "extrude":
            if not 0 < abs(value) <= EXTRUDE_MAX_MM:
                return f"Länge: 1 bis {EXTRUDE_MAX_MM} mm."
            if s.nozzle_temp < EXTRUDE_MIN_TEMP * 100:
                return f"Düse erst auf mindestens {EXTRUDE_MIN_TEMP} °C aufheizen."
        return None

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
            self.popup.show_transfer_status(SEND_TEXT, ACCENT_GREEN)
        except Exception as e:
            logging.error("Dateitransfer fehlgeschlagen: %r", e)
            self.popup.show_transfer_status(f"Fehler: {e}", ACCENT_RED)
            time.sleep(5)
            self.popup.show_transfer_status(SEND_TEXT, ACCENT_GREEN)

    def _quit(self, icon, item):
        if self.octoprint_server:
            self.octoprint_server.shutdown()
        if self.mqtt_client:
            self.mqtt_client.stop()
        icon.stop()
        self.root.after(0, self.root.destroy)

    def run(self):
        refresh_autostart()
        self.root = tk.Tk()
        self.root.withdraw()

        # Fenster-Icon fuer Popup und Einstellungen (Referenz halten, sonst verschwindet es)
        icon_img = self._create_tray_icon()
        self._window_icon = ImageTk.PhotoImage(icon_img.resize((64, 64), Image.LANCZOS))
        self.root.iconphoto(True, self._window_icon)

        self.popup = BridgePopup(self.root, self.state, self.config,
                                  on_command=self._handle_command, spoolman=self.spoolman)
        self.popup.shutdown_info = lambda: self.shutdown_armed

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
