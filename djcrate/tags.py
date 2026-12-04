"""Tags and audio info for MP3, AIFF and WAV, with mutagen.

All three keep their tags in an ID3 block (inside the file for AIFF and WAV), written as
ID3v2.3, which Rekordbox and CDJs read most reliably. The comment frame is never touched,
so Rekordbox's Comments field stays yours (your DJ Crate notes live in DJ Crate only).
"""

import logging
from pathlib import Path

from mutagen.aiff import AIFF
from mutagen.id3 import APIC, ID3, TALB, TDRC, TIT2, TPE1, TPE4, TSRC, ID3NoHeaderError
from mutagen.mp3 import MP3
from mutagen.wave import WAVE

log = logging.getLogger("djcrate.tags")

# File types DJ Crate can hold. Downloads are always MP3; AIFF and WAV come from imports and edits.
AUDIO_EXTS = {".mp3": "mp3", ".aiff": "aiff", ".aif": "aiff", ".wav": "wav"}
KINDS = {"mp3": "MP3 File", "aiff": "AIFF File", "wav": "WAV File"}          # Rekordbox XML "Kind"
MEDIA_TYPES = {"mp3": "audio/mpeg", "aiff": "audio/aiff", "wav": "audio/wav"}
LOSSLESS = {"aiff", "wav"}


def kind_of(path) -> str | None:
    """'mp3', 'aiff' or 'wav' from the file name, or None if DJ Crate can't hold it."""
    return AUDIO_EXTS.get(Path(path).suffix.lower())


def is_audio(path) -> bool:
    return kind_of(path) is not None


def _open(path: Path):
    """The mutagen file object for this format (raises on unreadable files)."""
    kind = kind_of(path)
    if kind == "aiff":
        return AIFF(path)
    if kind == "wav":
        return WAVE(path)
    return MP3(path)


def _tags_for_writing(path: Path):
    """(tags, save) for any supported format, adding an empty ID3 block if there is none."""
    if kind_of(path) in ("aiff", "wav"):
        audio = _open(path)
        if audio.tags is None:
            audio.add_tags()
        return audio.tags, lambda: audio.save(v2_version=3)
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    return tags, lambda: tags.save(path, v2_version=3)


def write_tags(path: Path, track: dict, cover: bytes | None = None, cover_mime: str = "image/jpeg") -> None:
    """Write our metadata, keeping any other frames already in the file.
    If `cover` is None, existing artwork is left alone."""
    tags, save = _tags_for_writing(path)
    tags.setall("TIT2", [TIT2(encoding=3, text=track.get("title") or "")])
    tags.setall("TPE1", [TPE1(encoding=3, text=track.get("artists") or "")])
    tags.setall("TALB", [TALB(encoding=3, text=track.get("album") or "")])
    year = (track.get("release_date") or "")[:4]
    if year.isdigit():
        tags.setall("TDRC", [TDRC(encoding=3, text=year)])
    else:
        tags.delall("TDRC")
    if track.get("isrc"):
        tags.setall("TSRC", [TSRC(encoding=3, text=track["isrc"])])
    # "Remixed or modified by": who made an edit or remix. Rekordbox shows it as Remixer.
    if track.get("remixer"):
        tags.setall("TPE4", [TPE4(encoding=3, text=track["remixer"])])
    elif "remixer" in track:
        tags.delall("TPE4")
    if cover:
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime=cover_mime, type=3, desc="Cover", data=cover))
    save()


def read_tags(path: Path) -> dict:
    """Metadata for folder import. Raises on unreadable/corrupt files."""
    audio = _open(path)
    tags = audio.tags or {}

    def text(frame):
        f = tags.get(frame) if hasattr(tags, "get") else None
        return str(f.text[0]).strip() if f and getattr(f, "text", None) else ""

    title = text("TIT2")
    artists = text("TPE1")
    if not title:
        # Fall back to our own filename convention: "Title - Artist.mp3"
        stem = path.stem
        if " - " in stem:
            title, _, guess = stem.partition(" - ")
            artists = artists or guess
        else:
            title = stem
    return {
        "title": title,
        "artists": artists,
        "album": text("TALB"),
        "release_date": text("TDRC")[:10],
        "isrc": text("TSRC") or None,
        "remixer": text("TPE4") or None,
        "file_duration_ms": int(audio.info.length * 1000),
        "audio_format": audio_format(path, audio),
    }


def audio_format(path: Path, audio=None) -> str | None:
    """What the file is, for the quality tag: 'mp3 192', 'mp3 320', 'aiff', 'wav'. None if unreadable."""
    kind = kind_of(path)
    if not kind:
        return None
    if kind in LOSSLESS:
        return kind
    try:
        audio = audio or _open(path)
        kbps = round((getattr(audio.info, "bitrate", 0) or 0) / 1000)
    except Exception:
        return None
    return f"mp3 {kbps}" if kbps else "mp3"


def quality_label(fmt: str | None) -> str:
    """'MP3 192', 'AIFF', 'WAV' (what the song list shows)."""
    return (fmt or "").upper()


def duration_ms(path: Path) -> int | None:
    try:
        return int(_open(path).info.length * 1000)
    except Exception:
        log.warning("Couldn't read duration of %s", path)
        return None
