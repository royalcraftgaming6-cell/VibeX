"""Validate Discord uploads and prepare them for voice playback."""
import asyncio
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import discord

FORMATS = {
    ".mp3": "mp3", ".wav": "wav", ".flac": "flac",
    ".ogg": "ogg", ".opus": "ogg", ".m4a": "mov", ".aac": "aac",
}
MAX_BYTES = 20 * 1024 * 1024
MAX_SECONDS = 1200
EFFECTS = {
    "Studio": "anull",
    "Deep Bass": "bass=g=7:f=95",
    "Night Drive": "atempo=1.15,treble=g=3",
    "Orbital": "aecho=0.8:0.65:70|140:0.25|0.12",
    "Voice Focus": "highpass=f=160,lowpass=f=4800,acompressor",
}


class MusicError(Exception):
    """An actionable error safe to send to Discord."""


@dataclass(frozen=True)
class Track:
    title: str
    path: Path
    requester: int


async def prepare(file: discord.Attachment, directory: Path, requester: int) -> Track:
    suffix = Path(file.filename).suffix.lower()
    if suffix not in FORMATS or not 0 < file.size <= MAX_BYTES:
        raise MusicError("Upload an MP3, WAV, FLAC, OGG, Opus, M4A, or AAC up to 20 MiB.")

    target = directory / f"{uuid4().hex}.opus"
    proc = None
    ready = False
    try:
        async with asyncio.timeout(45):
            data = await file.read()
            if len(data) > MAX_BYTES:
                raise MusicError("This upload exceeds 20 MiB.")
            # A seekable descriptor supports M4A files whose metadata is at the end.
            with tempfile.TemporaryFile(dir=directory) as upload:
                upload.write(data)
                upload.seek(0)
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-xerror",
                    "-protocol_whitelist", "fd", "-f", FORMATS[suffix],
                    "-i", "fd:", "-map", "0:a:0", "-map_metadata", "-1",
                    "-t", str(MAX_SECONDS), "-ac", "2", "-ar", "48000",
                    "-c:a", "libopus", "-b:a", "128k", str(target),
                    stdin=upload, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
        if proc.returncode or not target.exists() or target.stat().st_size < 200:
            raise MusicError("FFmpeg could not decode this upload. Try another audio file.")
        ready = True
        return Track(Path(file.filename).stem[:100] or "Untitled", target, requester)
    except TimeoutError as exc:
        raise MusicError("Preparing the audio timed out. Try a smaller upload.") from exc
    except discord.HTTPException as exc:
        raise MusicError("The attachment could not be downloaded. Upload it again.") from exc
    finally:
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        if not ready:
            target.unlink(missing_ok=True)


def source(track: Track, effect: str, volume: int) -> discord.PCMVolumeTransformer:
    decoded = discord.FFmpegPCMAudio(
        str(track.path),
        before_options="-nostdin -protocol_whitelist file",
        options=f'-af "{EFFECTS[effect]}" -loglevel error',
    )
    return discord.PCMVolumeTransformer(decoded, volume / 100)
