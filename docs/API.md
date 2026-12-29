# pappagei TTS API

Lokale HTTP-Schnittstelle des pappagei-Backends. Sie wird von der App selbst
und von der Browser-Erweiterung genutzt und steht jedem lokalen Werkzeug
offen - etwa für Skripte, Editor-Integrationen oder Automatisierung.

- **Basis-URL:** `http://127.0.0.1:8765`
- **Erreichbarkeit:** nur auf diesem Rechner (das Backend bindet ausschließlich
  an die Loopback-Adresse). Es gibt keine Anmeldung; jede lokale Anwendung
  darf die Schnittstelle nutzen.
- **Formate:** Anfragen und Antworten als JSON (`Content-Type: application/json`),
  außer `/synthesize`, das einen Audio-Rohdaten-Stream liefert.
- **Interaktiv:** unter [`/docs`](http://127.0.0.1:8765/docs) liegt die
  eingebaute Oberfläche zum Ausprobieren, unter
  [`/openapi.json`](http://127.0.0.1:8765/openapi.json) die maschinenlesbare
  Spezifikation. Dieselbe Spezifikation liegt versioniert als
  [`docs/api.yaml`](api.yaml) im Repo; nach Schnittstellen-Änderungen mit
  `(cd backend && .venv/bin/python export_openapi.py)` neu erzeugen.

Das Backend läuft, sobald die App gestartet ist; eigenständig startet es
`scripts/run_backend.sh`.

## Überblick

| Methode | Pfad | Zweck |
|---|---|---|
| GET | `/health` | Zustand des Dienstes und der Leitstelle |
| GET | `/voices` | Eigene Stimmen auflisten |
| POST | `/voices/import` | Eigene Stimme aus Aufnahme anlegen |
| DELETE | `/voices/{vid}` | Eigene Stimme löschen |
| POST | `/synthesize` | Text in Audio umwandeln (Stream) |
| POST | `/export` | Gesamttext als fertige Audiodatei (WAV oder MP3) |
| POST | `/title` | Kurzen Titel für den Text bilden |
| POST | `/speak` | Text von der App vorlesen lassen |
| POST | `/speak/stop` | Wiedergabe der App stoppen |
| GET | `/speak/next` | Kommando abholen (intern, Long-Poll) |

## Status

### GET /health

Antwortet sofort mit dem Ergebnis der letzten Prüfung (alle 10 Sekunden).

```bash
curl -s http://127.0.0.1:8765/health
```

```json
{
  "status": "ok",
  "model": "klangwerk-klonen-8bit",
  "loaded": true,
  "detail": "",
  "sample_rate": 24000
}
```

- `model`: der Sprechdienst der Leitstelle.
- `loaded`: die Leitstelle ist erreichbar und bietet den Dienst an. Er startet
  erst beim Vorlesen, die erste Ausgabe kann deshalb etwas dauern.
- `detail`: warum gerade nicht gesprochen werden kann, sonst leer.

## Stimmen

### GET /voices

```bash
curl -s http://127.0.0.1:8765/voices
```

```json
{
  "custom": [
    {
      "id": "9f7305e1",
      "name": "Meine Stimme",
      "ref_audio": "/Users/.../pappagei/voices/9f7305e1.wav",
      "ref_text": null
    }
  ]
}
```

In `/synthesize` werden Stimmen über `id` oder `name` angesprochen; ohne Angabe
spricht die erste.

### POST /voices/import

Klont eine Stimme aus einer Referenz-Aufnahme (WAV oder mp3, etwa 5 bis 10
Sekunden, ein Sprecher, wenig Störgeräusch). Ein Transkript ist nicht nötig.
Die Aufnahme wird kopiert und dauerhaft hinterlegt.

```bash
curl -s -X POST http://127.0.0.1:8765/voices/import \
  -H 'Content-Type: application/json' \
  -d '{"name": "Meine Stimme", "audio_path": "/Users/ich/aufnahme.wav"}'
```

Antwort: das angelegte Stimmen-Objekt (siehe oben), inklusive vergebener `id`.

### DELETE /voices/{vid}

Entfernt die Stimme samt hinterlegter Aufnahme. `404`, wenn es die Id nicht
gibt. Antwort: `{"deleted": "9f7305e1"}`.

## Synthese

### POST /synthesize

Wandelt Text in Audio um und **streamt** die Rohdaten, noch während der
Dienst rechnet: Ist er geladen, kommen erste Bytes nach etwa einer halben
Sekunde.

Body (nur `text` ist Pflicht):

| Feld | Typ | Bedeutung |
|---|---|---|
| `text` | string | Der zu sprechende Text. |
| `voice` | string | Id oder Name einer eigenen Stimme. |

**Audio-Format der Antwort:** PCM, 16 Bit signed little-endian, mono,
Abtastrate laut `/health` (Standard 24000 Hz); `Content-Type:
audio/L16; rate=24000; channels=1`. Es gibt keinen Datei-Kopf - zum
Weiterverarbeiten Abtastrate und Format selbst angeben:

```bash
curl -s -X POST http://127.0.0.1:8765/synthesize \
  -H 'Content-Type: application/json' \
  -d '{"text": "Hallo, das ist ein Test.", "voice": "Meine Stimme"}' \
  | ffmpeg -loglevel error -f s16le -ar 24000 -ac 1 -i - hallo.wav
```

Fehler: `400` bei leerem Text, `404` bei unbekannter Stimme, `503` ohne
erreichbare Leitstelle; andere Fehler der Leitstelle kommen mit ihrem Status und
Text. Bis zum ersten Ton kommt ein Fehler immer als Antwort, nie als leerer
Stream. Bricht der Client die Verbindung ab, endet auch der Auftrag.

## Export

### POST /export

Wandelt den kompletten Text in eine **fertige Audiodatei** um und gibt sie als
Ganzes zurück (kein Stream, kein Nachbearbeiten nötig). Anders als `/synthesize`
liefert dieser Endpunkt eine abspiel- und speicherbare Datei mit Kopf.

Body (nur `text` ist Pflicht):

| Feld | Typ | Bedeutung |
|---|---|---|
| `text` | string | Der Gesamttext. |
| `voice` | string | Id oder Name einer eigenen Stimme. |
| `format` | string | `mp3` oder `wav`. Ohne Angabe MP3, wenn ffmpeg vorhanden ist, sonst WAV. |

Die Ausgabe ist in natürlichem Tempo; das Tempo der App ist eine reine
Wiedergabe-Streckung und wird bewusst nicht in die Datei geschrieben.

MP3 entsteht über ffmpeg. Fehlt ffmpeg trotz `format=mp3`, wird still auf WAV
zurückgestuft - das tatsächliche Format steht im Antwort-Header.

**Antwort-Header:**

- `Content-Type`: `audio/mpeg` oder `audio/wav`.
- `X-Audio-Format`: `mp3` oder `wav` (das tatsächlich gelieferte Format).
- `X-Audio-Duration-Seconds`: Länge in Sekunden.
- `X-Audio-Sample-Rate`: Abtastrate in Hz.

```bash
curl -s -X POST http://127.0.0.1:8765/export \
  -H 'Content-Type: application/json' \
  -d '{"text": "Ein längerer Text.", "voice": "Meine Stimme", "format": "mp3"}' \
  -o gesamttext.mp3
```

Fehler: wie bei `/synthesize`, dazu `400` bei unbekanntem Format und `413` ab
50000 Zeichen.

## Titel

### POST /title

Nimmt die ersten Wörter des ersten Satzes als Titel, die App schlägt ihn als
Dateinamen vor. Bei leerem Text kommt `title: null`.

```bash
curl -s -X POST http://127.0.0.1:8765/title \
  -H 'Content-Type: application/json' \
  -d '{"text": "Katzen schlafen viel. Sie jagen nachts."}'
```

```json
{"title": "Katzen schlafen viel"}
```

## Vorlese-Brücke

Über die Brücke lassen lokale Werkzeuge (etwa die Browser-Erweiterung) die
**App** sprechen - mit der dort gewählten Stimme, dem eingestellten Tempo,
satzweise gestreamt und über Menü wie Hotkeys steuerbar. Wer rohes Audio
selbst verarbeiten will, nutzt stattdessen `/synthesize`.

### POST /speak

```bash
curl -s -X POST http://127.0.0.1:8765/speak \
  -H 'Content-Type: application/json' \
  -d '{"text": "Diesen Absatz bitte vorlesen."}'
```

Antwort: `{"queued": true}`. Der neueste Auftrag gewinnt: ein weiterer
Aufruf ersetzt einen noch nicht abgeholten Auftrag, und sobald die App ihn
übernimmt, unterbricht er eine laufende Wiedergabe. `400` bei leerem Text,
`413` ab 50000 Zeichen.

Läuft die App nicht (nur das Backend), wird der Auftrag nicht gesprochen -
er wartet, bis eine App ihn abholt, oder wird vom nächsten ersetzt.

### POST /speak/stop

Verwirft wartende Aufträge und stoppt die laufende Wiedergabe der App.
Antwort: `{"queued": true}`.

### GET /speak/next

Long-Poll-Gegenstück für die App; eigene Werkzeuge brauchen es nicht. Hängt
bis zu `timeout` Sekunden (Standard 25, Maximum 60) und liefert dann das
nächste Kommando oder `{"action": "none"}`:

```json
{"action": "speak", "text": "Diesen Absatz bitte vorlesen."}
{"action": "stop", "text": null}
{"action": "none", "text": null}
```

Da genau eine App-Instanz abholt, ist die Warteschlange bewusst flach
gehalten (neuester Auftrag gewinnt).

## Fehlerformat

Fehler kommen als JSON im FastAPI-Format:

```json
{"detail": "unbekannte Stimme 'xl'"}
```

Validierungsfehler (falscher Body-Aufbau) liefern `422` mit einer
Detail-Liste je Feld.
