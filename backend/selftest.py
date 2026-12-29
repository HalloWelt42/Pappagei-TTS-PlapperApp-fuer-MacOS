"""Self-test: speak a German sentence with the first own voice.

Run from the backend directory:
    .venv/bin/python selftest.py
Writes selftest.wav and prints the time to the first audio and overall.
"""
from __future__ import annotations

import asyncio
import time
import wave
from pathlib import Path

from leitstelle import SAMPLE_RATE, Leitstelle
from voices import VoiceStore

TEXT = "Hallo! Pappagei ist startklar und liest Text vor."


async def main() -> None:
    leitstelle = Leitstelle()
    await leitstelle.check()
    if not leitstelle.available:
        raise SystemExit(leitstelle.detail)
    voice = VoiceStore().resolve(None)
    if voice is None:
        raise SystemExit("Noch keine eigene Stimme angelegt")

    start = time.perf_counter()
    first = None
    pcm = b""
    async for chunk in leitstelle.speak(TEXT, voice):
        first = first or time.perf_counter() - start
        pcm += chunk
    if first is None:
        raise SystemExit("Kein Ton erzeugt")

    out = Path(__file__).with_name("selftest.wav")
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    print(f"Stimme {voice.name}: erster Ton nach {first:.2f} s, "
          f"{len(pcm) / 2 / SAMPLE_RATE:.2f} s Audio in {time.perf_counter() - start:.2f} s; geschrieben: {out.name}")


if __name__ == "__main__":
    asyncio.run(main())
