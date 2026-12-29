"""Custom voice profiles: stored as JSON plus a copy of the reference clip.

Location:  ~/Library/Application Support/pappagei/voices/
"""
from __future__ import annotations

import json
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

APP_SUPPORT = Path.home() / "Library" / "Application Support" / "pappagei"
VOICES_DIR = APP_SUPPORT / "voices"
INDEX = VOICES_DIR / "index.json"


@dataclass(frozen=True)
class Voice:
    """A voice cloned from a reference clip; the transcript is optional."""
    name: str
    ref_audio: str
    ref_text: Optional[str] = None


class VoiceStore:
    def __init__(self) -> None:
        VOICES_DIR.mkdir(parents=True, exist_ok=True)
        self._index: Dict[str, dict] = self._load()

    def _load(self) -> Dict[str, dict]:
        if INDEX.exists():
            return json.loads(INDEX.read_text(encoding="utf-8"))
        return {}

    def _save(self) -> None:
        INDEX.write_text(
            json.dumps(self._index, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def list(self) -> List[dict]:
        return [{"id": vid, **meta} for vid, meta in self._index.items()]

    def import_voice(
        self,
        name: str,
        audio_path: str,
        transcript: Optional[str] = None,
    ) -> dict:
        vid = uuid.uuid4().hex[:8]
        dest = VOICES_DIR / f"{vid}{Path(audio_path).suffix.lower()}"
        shutil.copyfile(audio_path, dest)
        meta = {
            "name": name,
            "ref_audio": str(dest),
            "ref_text": transcript,
        }
        self._index[vid] = meta
        self._save()
        return {"id": vid, **meta}

    def delete(self, vid: str) -> bool:
        meta = self._index.pop(vid, None)
        if not meta:
            return False
        try:
            Path(meta["ref_audio"]).unlink(missing_ok=True)
        except OSError:
            pass
        self._save()
        return True

    def resolve(self, key: Optional[str]) -> Optional[Voice]:
        """Find a voice by id or name; without a key the first one speaks."""
        if not key:
            return next((self._to_voice(m) for m in self._index.values()), None)
        if key in self._index:
            return self._to_voice(self._index[key])
        for meta in self._index.values():
            if meta["name"] == key:
                return self._to_voice(meta)
        return None

    @staticmethod
    def _to_voice(meta: dict) -> Voice:
        return Voice(
            name=meta["name"],
            ref_audio=meta["ref_audio"],
            ref_text=meta.get("ref_text"),
        )
