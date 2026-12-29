"""Speech via the Leitstelle: the cloning service it manages does all the work.

pappagei loads no model itself. A read request goes to the Leitstelle, which
starts the cloning service when needed, queues the job and streams the audio
back while it is still being generated:

    POST /v1/dienste/<service>/tts/clone/strom   text + reference clip -> job id
    GET  /v1/dienste/<service>/tts/strom/<id>    WAV stream (PCM16 mono, open length)

Both calls must reach the same service instance; the Leitstelle names it in the
header X-Leitstelle-Instanz of the first answer.

Settings: ~/Library/Application Support/pappagei/leitstelle.json (see README).
"""
from __future__ import annotations

import asyncio
import json
import ssl
from pathlib import Path
from typing import AsyncIterator, Optional
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, ValidationError

from voices import APP_SUPPORT, Voice

SETTINGS = APP_SUPPORT / "leitstelle.json"
SAMPLE_RATE = 24000
WAV_HEADER_BYTES = 44
CHECK_INTERVAL_S = 10.0
RETRY_INTERVAL_S = 2.0       # while unavailable; macOS rejects the first LAN access after a new build
# No read timeout: the Leitstelle answers once it is the job's turn and the
# service is loaded, which can take a while.
TIMEOUTS = httpx.Timeout(None, connect=10.0)
CHECK_TIMEOUTS = httpx.Timeout(8.0)


class Settings(BaseModel):
    adresse: str = Field(description="Base address, e.g. https://leitstelle.example.lan")
    schluessel_datei: str = Field(description="File holding this app's access key")
    zertifikat: Optional[str] = Field(default=None, description="CA file for a private certificate authority")
    dienst: str = Field(default="klangwerk-klonen-8bit", description="Cloning service to use")
    sprache: str = Field(default="auto", description="'auto' or a language name such as 'german'")
    halten_s: int = Field(default=600, ge=0, description="Keep the service loaded this long after a read")


class SpeechError(Exception):
    """Speech is not possible right now; the message is shown to the user."""

    def __init__(self, message: str, status: int = 503) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def load_settings() -> Settings:
    try:
        return Settings.model_validate_json(SETTINGS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SpeechError(f"Leitstelle nicht eingerichtet: {SETTINGS} fehlt") from None
    except ValidationError as exc:
        fields = ", ".join(str(e["loc"][0]) if e["loc"] else "Aufbau" for e in exc.errors())
        raise SpeechError(f"Einstellungen der Leitstelle fehlerhaft: {fields}") from None


def _connect(settings: Settings) -> httpx.AsyncClient:
    try:
        key = Path(settings.schluessel_datei).expanduser().read_text(encoding="utf-8").strip()
        verify = (ssl.create_default_context(cafile=str(Path(settings.zertifikat).expanduser()))
                  if settings.zertifikat else True)
    except OSError as exc:
        raise SpeechError(f"Leitstelle: {exc.filename or 'Zertifikat'} nicht lesbar") from None
    return httpx.AsyncClient(base_url=settings.adresse.rstrip("/"), verify=verify, timeout=TIMEOUTS,
                             headers={"Authorization": f"Bearer {key}"})


def _error_text(body: bytes, status: int) -> str:
    """The message out of an error answer of the Leitstelle or of the service."""
    try:
        data = json.loads(body)
        error = data.get("error", data.get("detail"))
        message = error.get("message") if isinstance(error, dict) else error
        if isinstance(message, str) and message:
            return message
    except (ValueError, AttributeError):
        pass
    return f"Leitstelle meldet Status {status}"


class Leitstelle:
    """Availability check plus streaming synthesis."""

    def __init__(self) -> None:
        self.available = False
        self.detail = "Leitstelle noch nicht geprüft"
        self.service = Settings.model_fields["dienst"].default

    async def check(self) -> None:
        """Is the Leitstelle reachable, our key valid and the service known?"""
        try:
            settings = load_settings()
            self.service = settings.dienst
            async with _connect(settings) as client:
                answer = await client.get("/v1/models", timeout=CHECK_TIMEOUTS)
            if answer.status_code != 200:
                raise SpeechError(_error_text(answer.content, answer.status_code))
            if settings.dienst not in {m.get("id") for m in answer.json().get("data", [])}:
                raise SpeechError(f"Die Leitstelle kennt den Dienst {settings.dienst} nicht")
        except SpeechError as exc:
            self.available, self.detail = False, exc.message
        except (httpx.HTTPError, ValueError):
            self.available, self.detail = False, "Leitstelle nicht erreichbar"
        else:
            self.available, self.detail = True, ""

    async def watch(self) -> None:
        while True:
            await self.check()
            await asyncio.sleep(CHECK_INTERVAL_S if self.available else RETRY_INTERVAL_S)

    async def speak(self, text: str, voice: Voice) -> AsyncIterator[bytes]:
        """Yield PCM16 mono at SAMPLE_RATE while the service is still generating."""
        settings = load_settings()
        base = f"/v1/dienste/{settings.dienst}"
        headers = {"X-Leitstelle-Titel": quote("pappagei: Vorlesen", safe=""),
                   "X-Leitstelle-Halten": str(settings.halten_s)}
        reference = Path(voice.ref_audio)
        try:
            clip = await asyncio.to_thread(reference.read_bytes)
        except OSError:
            raise SpeechError(f"Aufnahme der Stimme {voice.name} fehlt", 404) from None
        form = {"text": text, "ref_text": voice.ref_text or "", "language": settings.sprache, "speed": "1.0"}
        try:
            async with _connect(settings) as client:
                job = await client.post(f"{base}/tts/clone/strom", data=form, headers=headers,
                                        files={"ref_audio": (reference.name, clip)})
                if job.status_code != 200:
                    raise SpeechError(_error_text(job.content, job.status_code), job.status_code)
                if instance := job.headers.get("X-Leitstelle-Instanz"):
                    headers["X-Leitstelle-Instanz"] = instance
                async with client.stream("GET", f"{base}/tts/strom/{job.json()['strom']}", headers=headers) as answer:
                    if answer.status_code != 200:
                        raise SpeechError(_error_text(await answer.aread(), answer.status_code), answer.status_code)
                    async for pcm in _pcm(answer.aiter_bytes()):
                        yield pcm
        except httpx.HTTPError as exc:
            raise SpeechError(f"Leitstelle nicht erreichbar ({type(exc).__name__})") from None


async def _pcm(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Strip the WAV header and pass on whole 16-bit samples only."""
    rest, header = b"", True
    async for chunk in chunks:
        rest += chunk
        if header:
            if len(rest) < WAV_HEADER_BYTES:
                continue
            if rest[:4] != b"RIFF" or int.from_bytes(rest[24:28], "little") != SAMPLE_RATE or rest[22:24] != b"\x01\x00":
                raise SpeechError("Der Sprechdienst liefert ein unbekanntes Tonformat", 502)
            rest, header = rest[WAV_HEADER_BYTES:], False
        whole = len(rest) - len(rest) % 2
        if whole:
            yield rest[:whole]
            rest = rest[whole:]
