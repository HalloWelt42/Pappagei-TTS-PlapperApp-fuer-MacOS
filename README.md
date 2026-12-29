# pappagei

Natives macOS-Vorlese-Tool: kopierten oder markierten Text vorlesen - mit
eigener, geklonter Stimme. Gerechnet wird im eigenen Netz: Die Sprache kommt vom
Klondienst der Leitstelle, pappagei selbst lädt kein Modell.

## Voraussetzungen

- Apple Silicon (M1/M2/M3/...), macOS 14 oder neuer.
- Command Line Tools (liefern Swift):  `xcode-select --install`
- Python 3.10+  (z.B. `brew install python`)
- Eine erreichbare Leitstelle mit dem Sprechdienst `klangwerk-klonen-8bit` und
  ein Zugang mit der Fähigkeit `stimme_klonen` (siehe [Leitstelle](#leitstelle)).
- Optional: `ffmpeg` zum Sichern als MP3 (`brew install ffmpeg`); ohne ffmpeg
  wird als WAV gesichert.

## Installation (ein Befehl)

```bash
git clone git@github.com:HalloWelt42/Pappagei-TTS-PlapperApp-fuer-MacOS.git
cd Pappagei-TTS-PlapperApp-fuer-MacOS
./install.sh
```

`install.sh` prüft die Voraussetzungen und den Zugang zur Leitstelle, legt
`backend/.venv` an, baut `pappagei.app` und installiert sie nach `/Applications`.

Eine defekte Python-Umgebung (etwa nach Rechnerwechsel oder Python-Update)
erkennt `install.sh` selbst und erneuert sie - bei Problemen einfach erneut
ausführen; die App zeigt in dem Fall einen entsprechenden Hinweis im Menü.

Starten:

```bash
open /Applications/pappagei.app
```

## Leitstelle

Die Einstellungen stehen in
`~/Library/Application Support/pappagei/leitstelle.json`:

```json
{
  "adresse": "https://leitstelle.example.lan",
  "schluessel_datei": "~/.config/leitstelle/pappagei.schluessel",
  "zertifikat": "/Pfad/zur/rootCA.pem",
  "dienst": "klangwerk-klonen-8bit",
  "sprache": "auto",
  "halten_s": 600
}
```

Pflicht sind nur `adresse` und `schluessel_datei` (die Datei enthält allein den
Schlüssel, Rechte 600). `zertifikat` braucht es bei einer eigenen
Zertifikatsstelle, `sprache` nimmt auch Namen wie `german`, und `halten_s` sagt,
wie lange der Dienst nach dem Vorlesen geladen bleiben soll. Änderungen gelten
ab dem nächsten Vorlesen.

Startet der Dienst erst, dauert der erste Satz einige Sekunden; danach beginnt
der Ton nach etwa einer halben Sekunde.

## Benutzung

- **Empfohlen - überall, ohne Sonderrechte:** im Menü (Vogel-Symbol oben rechts)
  "Aus Zwischenablage vorlesen" einschalten, dann irgendwo Text kopieren
  (Cmd+C oder Rechtsklick -> Kopieren) - pappagei liest ihn vor. Vertrauliche
  Kopien (z. B. aus Passwortmanagern) werden automatisch übersprungen. Der
  Knopf "Zwischenablage jetzt vorlesen" liest den aktuellen Inhalt sofort.
- **Hotkeys, systemweit:** **Ctrl+Shift+R** liest vor oder stoppt eine laufende
  Wiedergabe. Ohne Bedienungshilfen-Freigabe wird dabei die Zwischenablage
  gelesen, mit Freigabe der markierte Text (Systemeinstellungen -> Datenschutz
  & Sicherheit -> Bedienungshilfen; der Menü-Knopf "Berechtigung erteilen"
  führt hin). **Ctrl+Shift+P** pausiert und setzt fort. Manche Browser geben
  die Markierung nicht frei - dort den Zwischenablage-Weg nutzen.
- Im Menü: Stimme und Tempo (live, Tonhöhe bleibt). Eigene Stimme über "Stimme
  hinzufügen / verwalten" -> WAV/mp3 (~5-7s, klar gesprochen) importieren; dort
  gibt es je Stimme eine Hörprobe.
- **Als Audiodatei sichern:** Nach dem Vorlesen erzeugt das Sichern-Symbol
  (Pfeil nach unten) neben Pause/Stopp aus dem zuletzt gelesenen Text eine
  Datei - MP3, wenn ffmpeg vorhanden ist, sonst WAV, immer mit der aktuell
  gewählten Stimme. Ein Klick erzeugt die Aufnahme, danach zeigt der Mauszeiger
  auf dem Symbol Titel, Länge, Größe und Format; ein weiterer Klick öffnet den
  Speichern-Dialog. Als Titel dienen die ersten Wörter des
  Textes.

## Browser-Erweiterung

Vorlese-Knöpfe direkt auf Webseiten: `extension/` enthält eine Erweiterung
für Chromium-basierte Browser, die Text an die laufende pappagei-App schickt.

Einrichten (einmalig):

1. Erweiterungs-Seite des Browsers öffnen (`chrome://extensions` bzw.
   `brave://extensions`) und den **Entwicklermodus** einschalten.
2. **"Entpackte Erweiterung laden"** wählen und den Ordner `extension/`
   dieses Repos auswählen.

Benutzen (pappagei.app muss laufen):

- Beim Überfahren eines Textabschnitts erscheint ein Vorlese-Knopf:
  Klick liest den Abschnitt, **Shift-Klick ab dort bis zum Ende**.
- Markierter Text bekommt einen eigenen Knopf; alternativ Rechtsklick ->
  "Mit pappagei vorlesen".
- Das Symbol in der Werkzeugleiste zeigt den Verbindungs-Status, stoppt die
  Wiedergabe und schaltet die Seiten-Knöpfe ein und aus.

Gesprochen wird in der App - Stimme, Tempo, Pause/Stopp und Hotkeys wie
gewohnt; die Erweiterung übergibt nur den Text an die lokale Schnittstelle
(`127.0.0.1:8765/speak`, erreichbar nur auf diesem Rechner).

## Aufbau

- `backend/` - Python-Dienst (FastAPI): `leitstelle.py` (Verbindung zum
  Sprechdienst), `voices.py`, `server.py`, `requirements.txt`, `selftest.py`.
- `Sources/pappagei/` - native Swift-Menüleisten-App (SwiftPM-Paket).
- `extension/` - Browser-Erweiterung (Vorlese-Knöpfe, Brücke zur App).
- `scripts/` - `make_app.sh` (App bauen + nach /Applications installieren), `run_backend.sh`, `make_icon.py`.
- `install.sh` - Einrichtung in einem Schritt.

## Technik & Status

- **Voice-Cloning** aus einer Referenz-Aufnahme, ohne Transkript. Der Ton kommt
  mit 24 kHz und läuft schon, während der Dienst noch rechnet.
- Lange Texte werden satzweise synthetisiert und nahtlos gestreamt; das Menü
  zeigt den Fortschritt (Satz x von n). Pause und Stopp greifen während der
  gesamten Wiedergabe, ein Wechsel des Ausgabegeräts (z. B. Kopfhörer) wird
  überlebt und am Satzanfang fortgesetzt.
- Das Python-Backend wird überwacht: stirbt es, startet die App es automatisch
  neu; stirbt die App, beendet sich das Backend selbst. Ist die
  Leitstelle nicht erreichbar, steht der Grund im Menü.
- Tempo über `AVAudioUnitTimePitch` (Tonhöhe bleibt).
- Selbsttest:  `(cd backend && .venv/bin/python selftest.py)` -> schreibt `selftest.wav`.
- **API:** vollständige Referenz in [docs/API.md](docs/API.md), Spezifikation in
  [docs/api.yaml](docs/api.yaml); interaktiv unter `http://127.0.0.1:8765/docs`,
  sobald die App läuft.

## Hinweise

- Der Dev-Build ist ad-hoc signiert: nach einem Neubau muss eine
  Bedienungshilfen-Freigabe ggf. neu gesetzt werden - für den Zwischenablage-Modus
  ist keine Freigabe nötig.
- `.venv`, Build-Artefakte und erzeugte Audiodateien liegen nicht im Repo
  (siehe `.gitignore`); sie werden lokal von `install.sh` erzeugt.
