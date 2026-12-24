from __future__ import annotations

import base64
import hashlib
import json
import math
import struct
import subprocess
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from youtube_cli.transcripts import (
    TranscriptError,
    cookie_options,
    import_extra,
    require_media_tools,
    target_url,
    with_yt_dlp,
)

FRAME_COUNT = 12
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@dataclass(frozen=True)
class FrameSheet:
    path: Path
    duration: float
    times: tuple[float, ...]


class FrameSource(Protocol):
    def create(
        self,
        target: str,
        *,
        media_id: str,
        at: tuple[float, ...],
        cache_dir: Path,
    ) -> FrameSheet: ...


def sample_times(duration: float, at: tuple[float, ...]) -> tuple[float, ...]:
    if duration <= 0:
        raise TranscriptError("media duration must be positive")
    if any(not math.isfinite(time) or time < 0 or time > duration for time in at):
        raise TranscriptError("--at must be within the media duration")
    sampled = {round(duration * index / FRAME_COUNT, 3) for index in range(FRAME_COUNT)}
    sampled.update(round(time, 3) for time in at)
    return tuple(sorted(sampled))


@dataclass
class InMemoryFrameSource:
    duration: float = 60.0
    fails: bool = False
    calls: list[tuple[str, str, tuple[float, ...]]] = field(
        default_factory=list[tuple[str, str, tuple[float, ...]]]
    )

    def create(
        self,
        target: str,
        *,
        media_id: str,
        at: tuple[float, ...],
        cache_dir: Path,
    ) -> FrameSheet:
        self.calls.append((target, media_id, at))
        if self.fails:
            raise TranscriptError("yt-dlp failed: unsupported URL")
        directory = cache_dir / "frames"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "frame-sheet.png"
        path.write_bytes(_PNG)
        return FrameSheet(
            path=path,
            duration=self.duration,
            times=sample_times(self.duration, at),
        )


class LiveFrameSource:
    def __init__(
        self,
        *,
        cookie_file: Path | None = None,
        cookies_from_browser: str | None = None,
    ) -> None:
        require_media_tools()
        self._yt_dlp: Any = None
        self._cookies = cookie_options(cookie_file, cookies_from_browser)

    def create(
        self,
        target: str,
        *,
        media_id: str,
        at: tuple[float, ...],
        cache_dir: Path,
    ) -> FrameSheet:
        with tempfile.TemporaryDirectory(prefix="youtube-cli-") as directory:
            media = self._download(target, Path(directory))
            duration = self._duration(media)
            times = sample_times(duration, at)
            output_dir = cache_dir / "frames"
            output_dir.mkdir(parents=True, exist_ok=True)
            key = f"{media_id}\0{','.join(map(str, times))}"
            final = output_dir / f"{hashlib.sha256(key.encode()).hexdigest()[:24]}.png"
            with tempfile.TemporaryDirectory(
                prefix=".sheet-", dir=output_dir
            ) as sheet_directory:
                candidate = Path(sheet_directory) / "sheet.png"
                self._render(media, candidate, times)
                if not candidate.is_file():
                    raise TranscriptError("ffmpeg did not create the frame contact sheet")
                candidate.replace(final)
        return FrameSheet(path=final, duration=duration, times=times)

    def _download(self, target: str, directory: Path) -> Path:
        local = Path(target).expanduser()
        if local.is_file():
            return local
        if self._yt_dlp is None:
            self._yt_dlp = import_extra("yt_dlp")

        def fetch(ydl: Any) -> str:
            info = ydl.extract_info(target_url(target), download=True)
            return ydl.prepare_filename(info)

        options: dict[str, object] = {
            "format": "best[ext=mp4]/best[ext=webm]/best",
            "outtmpl": str(directory / "%(id)s.%(ext)s"),
            **self._cookies,
        }
        return Path(with_yt_dlp(self._yt_dlp, target, options, fetch))

    def _duration(self, media: Path) -> float:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(media),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise TranscriptError("ffprobe could not read the media duration")
        try:
            value = json.loads(result.stdout)["format"]["duration"]
            duration = float(value)
        except (KeyError, TypeError, ValueError) as exc:
            raise TranscriptError("ffprobe returned an invalid media duration") from exc
        if duration <= 0:
            raise TranscriptError("ffprobe returned an invalid media duration")
        return duration

    def _render(self, media: Path, output: Path, times: tuple[float, ...]) -> None:
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        for time in times:
            command.extend(("-ss", f"{time:.3f}", "-i", str(media)))
        for index, time in enumerate(times):
            label_path = output.parent / f"label-{index}.png"
            _write_label_png(_frame_timestamp(time), label_path)
            command.extend(("-i", str(label_path)))
        filters: list[str] = []
        labels: list[str] = []
        for index in range(len(times)):
            filters.append(
                f"[{index}:v]scale=320:180:force_original_aspect_ratio=decrease,"
                f"pad=320:200:0:20:black[base{index}];"
                f"[base{index}][{len(times) + index}:v]overlay=8:2[v{index}]"
            )
            labels.append(f"[v{index}]")
        columns = 4
        cells: list[str] = []
        for index in range(len(times)):
            x = index % columns * 320
            y = index // columns * 200
            cells.append(f"{x}_{y}")
        filters.append(
            "".join(labels)
            + f"xstack=inputs={len(times)}:layout={'|'.join(cells)}:fill=black[sheet]"
        )
        command.extend(
            (
                "-filter_complex",
                ";".join(filters),
                "-map",
                "[sheet]",
                "-frames:v",
                "1",
                "-update",
                "1",
                str(output),
            )
        )
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            detail = result.stderr.strip()
            raise TranscriptError(
                f"ffmpeg could not create the frame contact sheet: {detail}"
            )


def _frame_timestamp(seconds: float) -> str:
    total_ms = int(round(seconds * 1000))
    whole, milliseconds = divmod(total_ms, 1000)
    hours, remainder = divmod(whole, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{milliseconds:03d}"


_BITMAP_FONT = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "010", "010", "010"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
    ":": ("0", "1", "0", "1", "0"),
    ".": ("0", "0", "0", "0", "1"),
}


def _write_label_png(text: str, path: Path) -> None:
    scale = 3
    glyphs = [_BITMAP_FONT[character] for character in text]
    width = sum(len(glyph[0]) * scale for glyph in glyphs) + (len(glyphs) - 1) * scale
    height = 5 * scale
    pixels = bytearray(width * height * 4)
    x_offset = 0
    for glyph in glyphs:
        for row, pattern in enumerate(glyph):
            for column, bit in enumerate(pattern):
                if bit != "1":
                    continue
                for y in range(row * scale, (row + 1) * scale):
                    for x in range(column * scale, (column + 1) * scale):
                        offset = (y * width + x_offset + x) * 4
                        pixels[offset : offset + 4] = b"\xff\xff\xff\xff"
        x_offset += (len(glyph[0]) + 1) * scale
    scanlines = b"".join(
        b"\x00" + bytes(pixels[y * width * 4 : (y + 1) * width * 4])
        for y in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)
