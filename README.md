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
  Im Tray-Dashboard öffnet das **Kamera-Symbol** neben dem Druckernamen den Stream in einem
  eigenen Fenster (nur sichtbar, wenn eine Videostream-URL eingerichtet ist).
- **Achsen bewegen** (außerhalb eines Druckauftrags): Das Steuerkreuz-Symbol öffnet auf der Statusseite
  ein Bedienfeld, im Tray-Dashboard ein eigenes Fenster – jeweils mit Weite in mm, X/Y/Z-Tasten und
  Home. X und Y sind gesperrt, bis „Home“ ausgeführt und abgeschlossen ist: Ohne Referenzfahrt
  verweigert der Drucker diese Achsen. Z ist jederzeit frei.
- **Webhook nach Druckende** (optional): ruft nach dem Druck eine URL auf – z. B. Home Assistant,
  mit 15-Sekunden-Countdown zum Abbrechen (siehe unten).
- **Mit Windows starten** (Einstellungen): Autostart für den angemeldeten Benutzer.
- **PC nach aktuellem Druck herunterfahren** (Knopf in den Einstellungen): gilt nur für den laufenden
  Druck und ist nach jedem Programmstart wieder aus. Die Statusseite zeigt den Hinweis mit
  „Aufheben“-Knopf. Nach Druckende folgt ein 60-Sekunden-Countdown (abbrechbar), dann fährt der
  PC **hart** herunter – offene Programme werden ohne Rückfrage geschlossen.
- **Spoolman-Anbindung** (optional): Mit eingetragener [Spoolman](https://github.com/Donkie/Spoolman)-URL
  zeigt die Statusseite die Spule des aktuellen Drucks mit Farbe und Füllstand – und wie viel nach dem Druck
  übrig bleibt. Die Spule wird anhand von Material, Hersteller und Farbe aus dem G-Code erkannt
  (nur bei über die Bridge gesendeten Drucken) oder lässt sich auf der Statusseite manuell wählen.
  Optional (Einstellungen → „Verbrauch nach jedem Druck an Spoolman melden“) bucht die Bridge nach
  Druckende den Verbrauch laut G-Code ab – bei Abbruch anteilig. Gemeldet wird nur bei sicher zugeordneter
  oder manuell gewählter Spule; die Bridge muss während des Druckendes laufen.
- **Einstellungen** (Rechtsklick aufs Tray-Icon → Einstellungen) mit automatischem Ausfüllen:
  - *Vom Anker-Konto abrufen* – Anmeldung mit E-Mail und Passwort; holt User-ID, MQTT-Schlüssel,
    Seriennummer, Druckername, P2P-DUID und IP. **Das Passwort wird nicht gespeichert.**
  - *Im LAN suchen* – findet Drucker-IP und P2P-DUID per Broadcast.
  - *Aus Studio übernehmen* – liest User-ID und Seriennummer aus einer vorhandenen Studio-Installation.

## Screenshots

<p align="center"><img src="screenshots/statusseite.png" alt="Statusseite im Browser bzw. im Geräte-Tab des Slicers" width="900"><br>
<sub>Statusseite (Browser bzw. Tab „Gerät“ im Slicer) – Fortschritt, Temperaturen, Spoolman-Spule, Kamera, Steuerung</sub></p>

<table>
<tr>
<td align="center" valign="top"><img src="screenshots/tray-dashboard.png" alt="Tray-Dashboard während eines Drucks" width="260"><br>
<sub>Tray-Dashboard (Linksklick aufs Tray-Icon)</sub></td>
<td align="center" valign="top"><img src="screenshots/achsen-fenster.png" alt="Fenster Achsen bewegen" width="300"><br>
<sub>Achsen bewegen (Steuerkreuz-Symbol) – während eines Drucks gesperrt</sub></td>
<td align="center" valign="top"><img src="screenshots/einstellungen.png" alt="Einstellungen der Bridge" width="380"><br>
<sub>Einstellungen (Rechtsklick aufs Tray-Icon; Beispieldaten)</sub></td>
</tr>
</table>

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

### Statusseite im Netzwerk (Handy, Tablet)

Standardmäßig ist die Bridge nur auf diesem PC erreichbar (**OctoPrint-Endpunkt** `127.0.0.1`).
Für den Zugriff von anderen Geräten im Heimnetz:

1. Rechtsklick aufs Tray-Icon → **Einstellungen** → **OctoPrint-Endpunkt** auf `0.0.0.0` setzen
   (= auf allen Netzwerkkarten) und speichern.
2. Fragt die Windows-Firewall nach, den Zugriff nur für **private Netzwerke** erlauben.
3. Auf dem Handy `http://<IP-des-PCs>:5000/` öffnen – die IP zeigt `ipconfig` unter „IPv4-Adresse“.
   Am besten im Router eine feste IP für den PC vergeben.

Der Slicer auf dem PC kann weiter `http://127.0.0.1:5000` verwenden.

> **Hinweis:** Die Statusseite hat keine Anmeldung. Jedes Gerät im Netzwerk kann damit den Druck
> pausieren/stoppen, heizen und die Achsen bewegen und sieht die Kamera – inklusive einer in der
> Videostream-URL enthaltenen Benutzer-/Passwort-Angabe. Der OctoPrint-API-Key schützt nur Upload
> und Druckstart. `0.0.0.0` daher nur im eigenen, vertrauenswürdigen Heimnetz verwenden und den Port
> nie im Router freigeben.

## Webhook nach Druckende (z. B. Home Assistant)

In den Einstellungen unter **„Webhook nach Druckende“** eine URL eintragen und **„aktiv“** anhaken.
Endet ein Druck (fertig oder abgebrochen), erscheint ein Fenster mit 15-Sekunden-Countdown:
**„Abbrechen“** verhindert den Aufruf, **„Jetzt aufrufen“** löst ihn sofort aus. Die Bridge sendet
einen `POST` mit JSON:

```json
{
  "event": "print_finished",
  "result": "finished",
  "printer": "AnkerMake M5C",
  "file": "benchy.gcode",
  "progress": 100.0,
  "duration": "02:14:05",
  "duration_s": 8045,
  "filament_g": 72.6,
  "bridge": "M5C Print Bridge 1.0.6"
}
```

Bei einem Abbruch ist `event` = `print_cancelled`, `result` = `cancelled`, `progress` der erreichte
Fortschritt und `filament_g` der anteilige Verbrauch. Die Bridge muss beim Druckende laufen.

**Beispiel Home Assistant** – Webhook-URL in der Bridge:
`http://homeassistant.local:8123/api/webhook/m5cbridge`

<details>
<summary>Beispielcode</summary>

**Was der Beispielcode macht:** Er schaltet den Drucker nach dem Druck automatisch aus –
mit 5 Minuten Abkühlzeit, die man jederzeit abbrechen kann.

1. **Auslöser:** Die Bridge ruft nach dem Druck den Webhook `m5cbridge` auf. Nur Aufrufe aus dem
   Heimnetz werden angenommen.
2. **Einstellungen** stehen oben unter `variables`: Abkühlzeit (`minuten`), die Steckdose des
   Druckers (`steckdose`), das Handy für Push-Nachrichten (`handy`) sowie Titel und Text der Meldung
   aus den Daten der Bridge
   (Datei, Dauer, Filament; „fertig“ oder „abgebrochen“).
3. **Countdown:** Jede Minute wird die Meldung überschrieben –
   „Drucker wird in 5 … 4 … 1 Minute(n) automatisch ausgeschaltet“ – in der Home-Assistant-
   Oberfläche unter **Benachrichtigungen** und, falls eingerichtet, als Push-Nachricht aufs Handy.
4. **Abbrechen** ist während des Countdowns jederzeit möglich:
   - in der Home-Assistant-Oberfläche: die Meldung schließen (✕)
   - auf dem Handy (Home-Assistant-App): Knopf **„Abbrechen“** in der Push-Nachricht

   Dann werden die Meldungen entfernt, es erscheint „Automatisches Ausschalten abgebrochen“
   und der Drucker bleibt an.
5. **Nach Ablauf** werden die Meldungen entfernt und die Steckdose ausgeschaltet.
6. Kommt während des Countdowns ein neuer Aufruf (`mode: restart`), beginnt der Countdown von vorn.

```yaml
# Einstellungen → Automatisierungen → Neue Automatisierung → ⋮ → In YAML bearbeiten → einfügen
alias: "M5C – Druck beendet"
mode: restart          # neuer Aufruf während des Countdowns startet ihn neu
triggers:
  - trigger: webhook
    webhook_id: m5cbridge
    allowed_methods: [POST]
    local_only: true
variables:
  minuten: 5                                 # Abkühlzeit bis zum Ausschalten
  steckdose: switch.drucker_steckdose        # Steckdose/Schalter des Druckers
  handy: notify.mobile_app_dein_handy        # Push aufs Handy; "" = kein Handy
  titel: >-
    3D-Druck {{ 'fertig' if trigger.json.result == 'finished' else 'abgebrochen' }}
  info: >-
    {{ trigger.json.file }} – Dauer {{ trigger.json.duration }},
    {{ trigger.json.filament_g }} g Filament.
actions:
  - repeat:
      count: "{{ minuten }}"
      sequence:
        - variables:
            rest: "{{ minuten - repeat.index + 1 }}"
            text: >-
              Drucker wird in {{ rest }} {{ 'Minute' if rest == 1 else 'Minuten' }}
              automatisch ausgeschaltet.
        # Meldung in der HA-Oberfläche (gleiche ID = wird überschrieben)
        - action: persistent_notification.create
          data:
            notification_id: m5c_abschalten
            title: "{{ titel }}"
            message: "{{ info }}\n\n{{ text }} Zum Abbrechen diese Meldung schließen."
        # Push aufs Handy mit Abbrechen-Knopf (nur wenn "handy" gesetzt ist)
        - if: "{{ handy != '' }}"
          then:
            - action: "{{ handy }}"
              data:
                title: "{{ titel }}"
                message: "{{ text }}"
                data:
                  tag: m5c_abschalten     # ersetzt die vorige Push-Nachricht
                  alert_once: true        # Android: nur beim ersten Mal Ton/Vibration
                  actions:
                    - action: M5C_ABBRECHEN
                      title: "Abbrechen"
        # Eine Minute warten – oder bis abgebrochen wird
        - wait_for_trigger:
            - trigger: persistent_notification
              notification_id: m5c_abschalten
              update_type: removed
            - trigger: event
              event_type: mobile_app_notification_action
              event_data:
                action: M5C_ABBRECHEN
          timeout: "00:01:00"
          continue_on_timeout: true
        - if: "{{ wait.trigger is not none }}"
          then:
            - action: persistent_notification.dismiss
              data:
                notification_id: m5c_abschalten
            - if: "{{ handy != '' }}"
              then:
                - action: "{{ handy }}"
                  data:
                    message: clear_notification
                    data:
                      tag: m5c_abschalten
            - action: persistent_notification.create
              data:
                notification_id: m5c_info
                title: "{{ titel }}"
                message: "Automatisches Ausschalten abgebrochen."
            - stop: "Abgebrochen"
  # Countdown abgelaufen: Meldungen entfernen, Drucker ausschalten
  - action: persistent_notification.dismiss
    data:
      notification_id: m5c_abschalten
  - if: "{{ handy != '' }}"
    then:
      - action: "{{ handy }}"
        data:
          message: clear_notification
          data:
            tag: m5c_abschalten
  - action: homeassistant.turn_off   # funktioniert für switch.*, light.*, input_boolean.* …
    target:
      entity_id: "{{ steckdose }}"
```

Anpassen – nur oben unter `variables`:

- `steckdose`: die eigene Steckdose bzw. den Schalter des Druckers (z. B. `switch.…` oder `light.…`).
- `handy`: den Benachrichtigungsdienst des eigenen Handys – Name unter Entwicklerwerkzeuge → Aktionen,
  „notify.mobile_app“ eingeben (z. B. `notify.mobile_app_pixel_8`). Ohne Home-Assistant-App `""`
  eintragen – dann gibt es nur die Meldung in der Oberfläche. Steht hier ein falscher Name,
  bricht die Automatisierung ab und schaltet nicht aus (Fehler im Trace).
- iPhone: statt `alert_once` im `data`-Block `push: {interruption-level: passive}` verwenden,
  damit nicht jede Aktualisierung einen Ton auslöst.
- Zum Testen `minuten: 2` setzen.

</details>

- Der Countdown startet erst nach dem 15-Sekunden-Countdown der Bridge. Startet Home Assistant
  währenddessen neu, entfällt das Ausschalten.

Die Webhook-ID wirkt wie ein Passwort: Wer sie kennt, kann die Automatisierung auslösen.
`local_only: true` erlaubt den Aufruf nur aus dem Heimnetz.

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
