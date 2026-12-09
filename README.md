<p align="center"><img src="icon.png" alt="M5C Print Bridge Logo" width="160"></p>

# M5C Print Bridge – für AnkerMake M5C

Kleines Windows-Tray-Programm, das Druckaufträge aus einem Slicer (z. B. PrusaSlicer, OrcaSlicer)
**direkt im LAN** an einen AnkerMake M5C schickt und den Drucker überwacht – ohne AnkerMake/eufyMake Studio.

> **Inoffizielles Projekt.** Nicht von Anker Innovations / AnkerMake / eufyMake unterstützt, geprüft
> oder mit ihnen verbunden. „AnkerMake“ und „eufyMake“ sind Marken ihrer jeweiligen Inhaber und werden
> hier nur beschreibend verwendet, um anzugeben, mit welchem Gerät das Programm zusammenarbeitet.

## Funktionen

- **OctoPrint-kompatible Upload-Schnittstelle** (`http://127.0.0.1:5000`): Der Slicer sendet die
  G-Code-Datei an die Bridge, die Bridge überträgt sie per P2P (UDP, LAN) an den Drucker und startet den Druck.
- **Überwachung per MQTT**: Status, Fortschritt, Temperaturen im Dashboard (Linksklick aufs Tray-Icon)
  und als Statusseite im Geräte-Tab des Slicers bzw. im Browser.
- **Drucksteuerung**: Pause, Fortsetzen, Abbrechen.
- **Temperatur setzen** (außerhalb von Druckaufträgen): Düse oder Heizbett anklicken, Zielwert
  eingeben, Enter – der Drucker heizt auf diesen Wert (0 schaltet die Heizung aus).
- **Filament einziehen / extrudieren** um eine frei wählbare Länge in mm – erst ab 80 °C
  Düsentemperatur und nicht während eines Druckauftrags.
- **Kamera auf der Statusseite** (optional): Eine Videostream-URL in den Einstellungen eintragen –
  der Stream erscheint rechts neben der Statusseite und startet erst per Play-Knopf.
  RTSP/RTMP/HLS wandelt die Bridge mit dem mitgelieferten ffmpeg um, MJPEG und MP4/WebM laufen direkt.
  Über **✂ Ausschnitt** lässt sich auf einem Standbild ein Bildbereich aufziehen –
  danach zeigt die Statusseite nur noch diesen Ausschnitt (z. B. nur das Druckbett).
- **Einstellungen** (Rechtsklick aufs Tray-Icon → Einstellungen) mit automatischem Ausfüllen:
  - *Vom Anker-Konto abrufen* – Anmeldung mit E-Mail und Passwort; holt User-ID, MQTT-Schlüssel,
    Seriennummer, Druckername, P2P-DUID und IP. **Das Passwort wird nicht gespeichert.**
  - *Im LAN suchen* – findet Drucker-IP und P2P-DUID per Broadcast.
  - *Aus Studio übernehmen* – liest User-ID und Seriennummer aus einer vorhandenen Studio-Installation.

## Installation

**Fertige exe:** `M5C-Print-Bridge.exe` starten – keine Installation nötig. Beim ersten Start öffnet
sich das Einstellungsfenster.

**Aus dem Quellcode:**

```
pip install paho-mqtt pystray pillow pycryptodome imageio-ffmpeg
python bridge_tool.pyw
```

**exe selbst bauen:**

```
pip install pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name M5C-Print-Bridge --icon icon.ico --add-data "icon.png;." --hidden-import pystray._win32 --collect-all Crypto --collect-all imageio_ffmpeg bridge_tool.pyw
```

## Slicer einrichten

**OrcaSlicer:** Drucker bearbeiten → *Hochladen zum Druck-Host*:

| Feld | Wert |
|---|---|
| Host-Typ | Octo/Klipper |
| Hostname, IP oder URL | `http://127.0.0.1:5000` |
| Gerät | `http://127.0.0.1:5000` – zeigt die Statusseite der Bridge im Tab **Gerät** |
| API-Schlüssel | leer (oder der in den Einstellungen gesetzte Wert) |

Mit „Test“ prüfen, danach **„Hochladen und Drucken“**. „Hochladen“ allein speichert die Datei nur
in der Bridge und startet keinen Druck.

**PrusaSlicer:** Physischen Drucker hinzufügen → Typ **OctoPrint** → Host `127.0.0.1:5000` →
API-Key leer lassen. Danach „Senden und drucken“.

Die Statusseite (Status, Fortschritt, Temperaturen, Pause/Fortsetzen/Stopp) ist auch im Browser
unter `http://127.0.0.1:5000/` erreichbar.

## Hinweis zu den Nutzungsbedingungen von Anker

Die Bridge meldet sich mit **deinem eigenen** Konto an der Anker-Cloud an und spricht mit
**deinem eigenen** Drucker – aber eben nicht über die offizielle App. Die Nutzungsbedingungen von
Anker/eufyMake untersagen u. a. automatisierte Datenerhebung sowie Reverse Engineering („soweit nicht
gesetzlich erlaubt“) und behalten sich vor, Konten bei Verstößen zu sperren. Ob ein privates Tool für
das eigene Gerät darunter fällt, ist nicht geklärt.

- Die Protokolle wurden zur Herstellung der Interoperabilität ermittelt (in der EU zulässig nach
  Art. 6 der Richtlinie 2009/24/EG bzw. § 69e UrhG).
- Die Cloud wird nur beim Abrufen der Einstellungen (Login, Geräteliste) und für MQTT genutzt,
  der Dateitransfer läuft lokal im LAN.
- **Nutzung auf eigenes Risiko.** Im ungünstigsten Fall kann Anker das Konto einschränken oder sperren.

## Verwendete Bibliotheken

| Bibliothek | Zweck | Lizenz |
|---|---|---|
| [paho-mqtt](https://github.com/eclipse-paho/paho.mqtt.python) | MQTT-Verbindung | EPL-2.0 / EDL-1.0 |
| [pystray](https://github.com/moses-palmer/pystray) | Tray-Icon | LGPL-3.0 |
| [Pillow](https://python-pillow.org) | Bilder, Icon | MIT-CMU (HPND) |
| [pycryptodome](https://www.pycryptodome.org) | AES, ECDH | BSD-2-Clause / Public Domain |
| [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) | liefert ffmpeg für den Videostream | BSD-2-Clause |
| [FFmpeg](https://ffmpeg.org) (Build von [gyan.dev](https://www.gyan.dev/ffmpeg/builds/), in der exe enthalten) | RTSP → MJPEG | GPL-3.0 – Quellcode: ffmpeg.org |
| [PyInstaller](https://pyinstaller.org) | exe bauen | GPL-2.0 mit Bootloader-Ausnahme |
| Python / tkinter | Laufzeit, Oberfläche | PSF-Lizenz |

## Danksagung

Die Grundlagen des P2P- und MQTT-Protokolls stammen aus dem Community-Projekt
[ankermake-m5-protocol](https://github.com/Ankermgmt/ankermake-m5-protocol) (GPL-3.0).

## Lizenz

GPL-3.0 – siehe [LICENSE](LICENSE).
