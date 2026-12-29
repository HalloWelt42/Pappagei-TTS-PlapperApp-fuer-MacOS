"""pappagei local speech sidecar (FastAPI).

Run:  scripts/run_backend.sh   (uvicorn on 127.0.0.1:8765)

The sidecar holds the voices and the bridge for local tools; the speech itself
comes from the Leitstelle (see leitstelle.py). No model is loaded here.
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import wave
from contextlib import aclosing, asynccontextmanager
from typing import AsyncIterator, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from starlette.responses import Response, StreamingResponse

from leitstelle import SAMPLE_RATE, Leitstelle, SpeechError
from voices import Voice, VoiceStore

leitstelle = Leitstelle()
store = VoiceStore()

# Encoding to MP3 needs ffmpeg; without it export falls back to WAV (always
# available via the standard library). Resolved once at startup.
FFMPEG = shutil.which("ffmpeg")

_PARENT_PID = os.getppid()


def _watch_parent() -> None:
    """Exit when the parent process (the app) dies.

    The app launches uvicorn directly, so our parent is the app; once it is
    gone we get reparented (ppid changes) and must not linger on port 8765.
    Started manually from a shell, the parent is that shell -- same deal.
    """
    while os.getppid() == _PARENT_PID:
        time.sleep(2.0)
    os.kill(os.getpid(), signal.SIGTERM)   # let uvicorn shut down cleanly
    time.sleep(5.0)
    os._exit(0)                            # emergency stop if a stream hangs


@asynccontextmanager
async def lifespan(_: FastAPI):
    threading.Thread(target=_watch_parent, daemon=True, name="parent-watchdog").start()
    watch = asyncio.create_task(leitstelle.watch())   # /health reports the latest result
    yield
    watch.cancel()


# Keep in sync with VERSION in scripts/make_app.sh.
API_VERSION = "0.5.0"

API_DESCRIPTION = """\
Lokale Schnittstelle der pappagei-App: Text-zu-Sprache mit eigenen Stimmen,
geklont aus einer Referenz-Aufnahme. Gerechnet wird über die Leitstelle.

- Erreichbar nur auf diesem Rechner (`127.0.0.1:8765`), keine Anmeldung.
- `/synthesize` liefert Audio als Rohdaten-Stream (PCM, siehe dort).
- Die Vorlese-Brücke (`/speak`) nimmt Text von lokalen Werkzeugen wie der
  Browser-Erweiterung an; gesprochen wird in der App selbst.

Interaktive Oberfläche: [/docs](/docs) - maschinenlesbar: [/openapi.json](/openapi.json),
im Repo als `docs/api.yaml`.
"""

OPENAPI_TAGS = [
    {"name": "Status", "description": "Zustand des Dienstes und der Verbindung zur Leitstelle."},
    {"name": "Stimmen", "description": "Eigene, geklonte Stimmen."},
    {"name": "Synthese", "description": "Text in Audio umwandeln (Streaming)."},
    {"name": "Export", "description": "Text als fertige Audiodatei erzeugen "
                                      "(WAV oder MP3) und optional einen Titel dazu."},
    {"name": "Vorlese-Brücke", "description": "Text zum Vorlesen an die App übergeben "
                                              "(genutzt von der Browser-Erweiterung)."},
]

app = FastAPI(
    title="pappagei TTS API",
    version=API_VERSION,
    description=API_DESCRIPTION,
    openapi_tags=OPENAPI_TAGS,
    lifespan=lifespan,
)


class SynthRequest(BaseModel):
    text: str = Field(description="Der zu sprechende Text.",
                      json_schema_extra={"example": "Hallo, das ist ein Test."})
    voice: Optional[str] = Field(default=None,
                                 description="Id oder Name einer eigenen Stimme (siehe GET "
                                             "/voices). Ohne Angabe spricht die erste.")


class SpeakRequest(BaseModel):
    text: str = Field(description="Der Text, den die App vorlesen soll.",
                      json_schema_extra={"example": "Diesen Absatz bitte vorlesen."})


class ExportRequest(BaseModel):
    text: str = Field(description="Der Gesamttext, der als Audiodatei erzeugt werden soll.",
                      json_schema_extra={"example": "Ein längerer Text, der als Datei gesichert wird."})
    voice: Optional[str] = Field(default=None,
                                 description="Id oder Name einer eigenen Stimme (siehe GET "
                                             "/voices). Ohne Angabe spricht die erste.")
    format: Optional[str] = Field(default=None,
                                  description="'mp3' oder 'wav'. Ohne Angabe MP3, wenn ffmpeg "
                                              "vorhanden ist, sonst WAV. Fehlt ffmpeg, wird "
                                              "MP3 automatisch auf WAV zurückgestuft; das "
                                              "tatsächliche Format steht im Header X-Audio-Format.")


class TitleRequest(BaseModel):
    text: str = Field(description="Text, für den ein kurzer Titel erzeugt werden soll.",
                      json_schema_extra={"example": "Ein Text über Katzen und ihre Gewohnheiten."})


class ImportRequest(BaseModel):
    name: str = Field(description="Anzeigename der neuen Stimme.")
    audio_path: str = Field(description="Absoluter Pfad zur Referenz-Aufnahme (WAV oder mp3, "
                                        "etwa 5 bis 10 Sekunden, ein Sprecher).")
    transcript: Optional[str] = Field(default=None,
                                      description="Optionales Transkript der Aufnahme; für das "
                                                  "Cloning nicht erforderlich.")


# --- response models ---------------------------------------------------------

class HealthResponse(BaseModel):
    status: str = Field(description="'ok', sobald der Dienst antwortet.")
    model: str = Field(description="Sprechdienst der Leitstelle.")
    loaded: bool = Field(description="True, wenn die Leitstelle erreichbar ist und den Dienst anbietet.")
    detail: str = Field(description="Warum gerade nicht gesprochen werden kann, sonst leer.")
    sample_rate: int = Field(description="Abtastrate des Audio-Streams in Hz.")


class VoiceInfo(BaseModel):
    id: str = Field(description="Kurze Id der Stimme (für 'voice' in /synthesize).")
    name: str = Field(description="Anzeigename.")
    ref_audio: str = Field(description="Lokaler Pfad der hinterlegten Referenz-Aufnahme.")
    ref_text: Optional[str] = Field(default=None, description="Hinterlegtes Transkript, falls vorhanden.")


class VoicesListResponse(BaseModel):
    custom: list[VoiceInfo] = Field(description="Eigene, geklonte Stimmen.")


class DeleteVoiceResponse(BaseModel):
    deleted: str = Field(description="Id der entfernten Stimme.")


class QueuedResponse(BaseModel):
    queued: bool = Field(description="True: das Kommando liegt für die App bereit.")


class SpeakCommandResponse(BaseModel):
    action: str = Field(description="'speak' (Text vorlesen), 'stop' (Wiedergabe stoppen) "
                                    "oder 'none' (Zeitfenster ohne Kommando abgelaufen).")
    text: Optional[str] = Field(default=None, description="Der Text bei action='speak'.")


class TitleResponse(BaseModel):
    title: Optional[str] = Field(description="Der Titel, oder null bei leerem Text.")


@app.get("/health", response_model=HealthResponse, tags=["Status"],
         summary="Zustand des Dienstes")
def health() -> dict:
    """Antwortet sofort mit dem Ergebnis der letzten Prüfung (alle 10 Sekunden).

    Der Sprechdienst selbst wird erst beim Vorlesen gestartet, wenn er nicht
    schon läuft; die erste Ausgabe kann deshalb etwas dauern.
    """
    return {
        "status": "ok",
        "model": leitstelle.service,
        "loaded": leitstelle.available,
        "detail": leitstelle.detail,
        "sample_rate": SAMPLE_RATE,
    }


@app.get("/voices", response_model=VoicesListResponse, tags=["Stimmen"],
         summary="Eigene Stimmen auflisten")
def list_voices() -> dict:
    """Alle importierten (geklonten) Stimmen, ansprechbar über `id` oder `name`."""
    return {"custom": store.list()}


@app.post("/voices/import", response_model=VoiceInfo, tags=["Stimmen"],
          summary="Eigene Stimme aus einer Aufnahme anlegen")
def import_voice(req: ImportRequest) -> dict:
    """Klont eine Stimme aus einer Referenz-Aufnahme (WAV oder mp3).

    Die Aufnahme wird kopiert und dauerhaft hinterlegt; ein Transkript ist
    nicht nötig, der Stimmabdruck kommt direkt aus dem Audio. Empfohlen: 5 bis 10 Sekunden, klar gesprochen, ein Sprecher.
    """
    return store.import_voice(req.name, req.audio_path, req.transcript)


@app.delete("/voices/{vid}", response_model=DeleteVoiceResponse, tags=["Stimmen"],
            summary="Eigene Stimme löschen",
            responses={404: {"description": "Keine Stimme mit dieser Id."}})
def delete_voice(vid: str) -> dict:
    """Entfernt die Stimme samt hinterlegter Referenz-Aufnahme."""
    if not store.delete(vid):
        raise HTTPException(status_code=404, detail="voice not found")
    return {"deleted": vid}


# --- speak bridge ------------------------------------------------------------
# Local tools (the browser extension) hand text in via POST /speak; the app
# long-polls /speak/next and reads it through its normal pipeline, so voice,
# tempo, pause/stop and the menu status all behave exactly like everywhere else.

_SPEAK_TEXT_MAX = 50_000
_speak_queue: "asyncio.Queue[dict]" = asyncio.Queue(maxsize=4)


def _drain_speak_queue() -> None:
    try:
        while True:
            _speak_queue.get_nowait()
    except asyncio.QueueEmpty:
        pass


@app.post("/speak", response_model=QueuedResponse, tags=["Vorlese-Brücke"],
          summary="Text zum Vorlesen übergeben",
          responses={400: {"description": "Leerer Text."},
                     413: {"description": "Text länger als das Limit (50000 Zeichen)."}})
async def speak(req: SpeakRequest) -> dict:
    """Reicht Text an die App weiter, die ihn vorliest.

    Gesprochen wird mit der in der App gewählten Stimme und deren Tempo,
    satzweise gestreamt. Der neueste Auftrag gewinnt: ein weiterer Aufruf
    ersetzt einen noch nicht abgeholten und unterbricht laufende Wiedergabe.
    """
    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="empty text")
    if len(text) > _SPEAK_TEXT_MAX:
        raise HTTPException(status_code=413, detail=f"text too long (max {_SPEAK_TEXT_MAX})")
    _drain_speak_queue()          # newest request wins, like the clipboard mode
    await _speak_queue.put({"action": "speak", "text": text})
    return {"queued": True}


@app.post("/speak/stop", response_model=QueuedResponse, tags=["Vorlese-Brücke"],
          summary="Wiedergabe stoppen")
async def speak_stop() -> dict:
    """Verwirft wartende Aufträge und stoppt die laufende Wiedergabe der App."""
    _drain_speak_queue()
    await _speak_queue.put({"action": "stop"})
    return {"queued": True}


@app.get("/speak/next", response_model=SpeakCommandResponse, tags=["Vorlese-Brücke"],
         summary="Nächstes Kommando abholen (Long-Poll, intern)")
async def speak_next(
    timeout: float = Query(default=25.0, ge=0.0, le=60.0,
                           description="Wartezeit in Sekunden, bevor 'none' zurückkommt.")
) -> dict:
    """Long-Poll-Gegenstück für die App; Werkzeuge brauchen es nicht.

    Hängt, bis ein Kommando eintrifft oder das Zeitfenster abläuft
    (`action: none`). Die App ruft den Endpunkt in einer Endlosschleife.
    """
    try:
        return await asyncio.wait_for(_speak_queue.get(),
                                      timeout=timeout)
    except asyncio.TimeoutError:
        return {"action": "none"}


def _resolve_voice(key: Optional[str]) -> Voice:
    voice = store.resolve(key)
    if voice is None:
        detail = f"unbekannte Stimme {key!r}" if key else "noch keine eigene Stimme angelegt"
        raise HTTPException(status_code=404, detail=detail)
    return voice


@app.post("/synthesize", tags=["Synthese"],
          summary="Text in Audio umwandeln (PCM-Stream)",
          responses={
              200: {
                  "description": "Roh-Audio als Stream: PCM, 16 Bit signed little-endian, "
                                 "mono, Abtastrate laut `GET /health` (Standard 24000 Hz). "
                                 "Die Daten beginnen, sobald der Dienst erste Stücke liefert.",
                  "content": {"audio/L16; rate=24000; channels=1": {}},
              },
              400: {"description": "Leerer Text."},
              404: {"description": "Unbekannte Stimme."},
              503: {"description": "Leitstelle nicht erreichbar oder nicht bereit."},
          })
async def synthesize(req: SynthRequest) -> StreamingResponse:
    """Synthetisiert den Text und streamt das Audio noch während der Erzeugung.

    Wiedergabe-Beispiel (Stream nach WAV wandeln):
    `curl -s -X POST -H 'Content-Type: application/json' -d '{"text":"Hallo."}'
    http://127.0.0.1:8765/synthesize | ffmpeg -f s16le -ar 24000 -ac 1 -i - hallo.wav`
    """
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="empty text")
    chunks = leitstelle.speak(req.text, _resolve_voice(req.voice))
    # Wait for the first audio before answering: whatever fails up to here
    # reaches the client as a proper error instead of an empty 200.
    try:
        first = await anext(chunks, None)
    except SpeechError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    if first is None:
        raise HTTPException(status_code=502, detail="kein Ton erzeugt")

    async def stream() -> AsyncIterator[bytes]:
        async with aclosing(chunks):       # a client that leaves ends the job
            yield first
            async for chunk in chunks:
                yield chunk

    return StreamingResponse(stream(), media_type=f"audio/L16; rate={SAMPLE_RATE}; channels=1")


# --- export: text to a finished audio file -----------------------------------
# Unlike /synthesize (a headerless PCM stream), /export renders the whole text
# and returns a ready-to-save file: WAV via the standard library, or MP3 when
# ffmpeg is present. The exported audio is at natural speed; the app's tempo is
# a playback-only time-stretch and intentionally not baked into the file.

_EXPORT_PART_MAX = 400     # characters per job; long single jobs drift
_EXPORT_PAUSE_S = 0.25


def _parts(text: str) -> list[str]:
    """Whole sentences, grouped into parts of at most _EXPORT_PART_MAX characters."""
    parts: list[str] = []
    for paragraph in filter(None, (p.strip() for p in text.splitlines())):
        current = ""
        for sentence in re.split(r"(?<=[.!?:;])\s+", paragraph):
            if current and len(current) + len(sentence) >= _EXPORT_PART_MAX:
                parts.append(current)
                current = sentence
            else:
                current = f"{current} {sentence}".strip()
        parts.append(current)
    return parts


async def _render_pcm(text: str, voice: Voice) -> bytes:
    pause = b"\0\0" * int(_EXPORT_PAUSE_S * SAMPLE_RATE)
    rendered = [b"".join([chunk async for chunk in leitstelle.speak(part, voice)]) for part in _parts(text)]
    return pause.join(rendered)


def _pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)         # 16-bit
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _pcm_to_mp3(pcm: bytes, rate: int) -> bytes:
    """Encode 16-bit mono PCM to MP3 via ffmpeg (stdin -> stdout)."""
    proc = subprocess.run(
        [FFMPEG, "-loglevel", "error", "-f", "s16le", "-ar", str(rate), "-ac", "1",
         "-i", "pipe:0", "-codec:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "pipe:1"],
        input=pcm, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    )
    return proc.stdout


@app.post("/export", tags=["Export"],
          summary="Gesamttext als Audiodatei erzeugen (WAV oder MP3)",
          responses={
              200: {
                  "description": "Fertige Audiodatei. Der Header X-Audio-Format nennt das "
                                 "tatsächliche Format ('mp3' oder 'wav'), X-Audio-Duration-Seconds "
                                 "die Länge in Sekunden, X-Audio-Sample-Rate die Abtastrate.",
                  "content": {"audio/mpeg": {}, "audio/wav": {}},
              },
              400: {"description": "Leerer Text oder unbekanntes Format."},
              413: {"description": "Text länger als das Limit (50000 Zeichen)."},
          })
async def export(req: ExportRequest) -> Response:
    """Synthetisiert den kompletten Text und gibt ihn als fertige Datei zurück.

    MP3 entsteht, wenn ffmpeg vorhanden ist; sonst (oder bei `format=wav`) WAV.
    Fehlt ffmpeg trotz `format=mp3`, wird still auf WAV zurückgestuft - das
    tatsächliche Format steht im Header `X-Audio-Format`.
    """
    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="empty text")
    if len(text) > _SPEAK_TEXT_MAX:
        raise HTTPException(status_code=413, detail=f"text too long (max {_SPEAK_TEXT_MAX})")
    fmt = (req.format or ("mp3" if FFMPEG else "wav")).lower()
    if fmt not in ("mp3", "wav"):
        raise HTTPException(status_code=400, detail="format must be 'mp3' or 'wav'")

    voice = _resolve_voice(req.voice)
    try:
        pcm = await _render_pcm(text, voice)
    except SpeechError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    if not pcm:
        raise HTTPException(status_code=502, detail="kein Ton erzeugt")
    rate = SAMPLE_RATE

    data = None
    if fmt == "mp3" and FFMPEG:
        try:
            data = await asyncio.to_thread(_pcm_to_mp3, pcm, rate)
        except Exception:  # noqa: BLE001 -- fall back to WAV if the encoder fails
            data = None
    if data is None:
        fmt = "wav"
        data = _pcm_to_wav(pcm, rate)

    duration = len(pcm) / 2 / rate       # 16-bit mono -> 2 bytes per sample
    headers = {
        "Content-Disposition": f'attachment; filename="pappagei.{fmt}"',
        "X-Audio-Format": fmt,
        "X-Audio-Duration-Seconds": f"{duration:.3f}",
        "X-Audio-Sample-Rate": str(rate),
    }
    media = "audio/mpeg" if fmt == "mp3" else "audio/wav"
    return Response(content=data, media_type=media, headers=headers)


# --- title: a short name for the saved file ----------------------------------

_TITLE_WORDS = 6


@app.post("/title", response_model=TitleResponse, tags=["Export"],
          summary="Kurzen Titel für den Text bilden")
def title(req: TitleRequest) -> dict:
    """Die ersten Wörter des ersten Satzes, als Name für die gesicherte Datei."""
    first = re.split(r"(?<=[.!?:;])\s|\n", req.text.strip(), maxsplit=1)[0]
    words = " ".join(first.split()[:_TITLE_WORDS]).strip("\"' .!?:;,-")
    return {"title": words[:80] or None}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8765)
