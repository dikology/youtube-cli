from __future__ import annotations

import hashlib
import html
import importlib
import json
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, TextIO, cast
from urllib.parse import parse_qs, urlparse

from youtube_cli.youtube import NetworkError, NotFoundError, parse_video_id

Source = Literal[
    "captions", "auto-captions", "subtitles", "auto-subtitles", "generated"
]

INSTALL_HINT = "uv sync --extra transcripts"
_SOURCE_PREFERENCE: tuple[Source, ...] = (
    "captions",
    "subtitles",
    "auto-captions",
    "auto-subtitles",
)
_CAPTION_FORMAT = "json3"
_SUBTITLE_FORMATS = ("json3", "vtt", "ttml", "srt")
# yt-dlp's language_preference for the original audio track; its "default"
# track ranks lower and may be a dub picked for the viewer's locale.
_ORIGINAL_AUDIO = 10
DEFAULT_WHISPER_MODEL = "mlx-community/whisper-large-v3-mlx"
# Biases Speech Recognition towards Simplified script with punctuation.
CHINESE_PROMPT = "以下是普通话的句子，使用简体中文，并加上标点符号。"


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class Transcript:
    video_id: str
    language: str
    source: Source
    segments: tuple[Segment, ...]
    uncertain: bool = False


@dataclass(frozen=True)
class CaptionTrack:
    language: str
    source: Source
    translated: bool = False
    ref: str = ""
    format: str = _CAPTION_FORMAT


@dataclass(frozen=True)
class VideoCaptions:
    original_language: str | None
    tracks: tuple[CaptionTrack, ...]


class CaptionSource(Protocol):
    def list_captions(self, target: str) -> VideoCaptions: ...

    def fetch_segments(
        self, target: str, track: CaptionTrack
    ) -> tuple[Segment, ...]: ...


@dataclass(frozen=True)
class ResolvedMedia:
    video_id: str
    captions: VideoCaptions


class MediaSource(CaptionSource, Protocol):
    def resolve(self, target: str) -> ResolvedMedia: ...


class AudioSource(Protocol):
    def download(self, target: str, directory: Path) -> Path: ...


class AudioInspector(Protocol):
    def duration(self, audio: Path) -> float: ...


class SpeechRecognizer(Protocol):
    def detect_language(self, audio: Path, *, model: str) -> str: ...

    def recognize(
        self, audio: Path, *, model: str, language: str, prompt: str | None
    ) -> tuple[Segment, ...]: ...


class TranscriptError(Exception):
    pass


class NoCaptionsError(TranscriptError):
    pass


class VideoRestrictedError(TranscriptError):
    pass


class TranscriptsExtraMissingError(TranscriptError):
    pass


class MediaToolsMissingError(TranscriptError):
    pass


def require_media_tools() -> None:
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        raise MediaToolsMissingError(
            f"missing {' and '.join(missing)}; install them with: brew install ffmpeg"
        )


def language_matches(wanted: str, language: str) -> bool:
    wanted, language = wanted.lower(), language.lower()
    return (
        wanted == language
        or wanted.split("-")[0] == language
        or language.split("-")[0] == wanted
    )


def best_language_match[T](
    wanted: str, candidates: Iterable[T], *, language: Callable[[T], str]
) -> T | None:
    """The candidate in exactly the wanted language, else a regional variant."""
    pool = tuple(candidates)
    return next(
        (item for item in pool if language(item).lower() == wanted.lower()), None
    ) or next((item for item in pool if language_matches(wanted, language(item))), None)


def choose_track(captions: VideoCaptions, *, language: str | None) -> CaptionTrack:
    usable = tuple(track for track in captions.tracks if not track.translated)
    if not usable:
        raise NoCaptionsError("video has no Captions")
    available = sorted({track.language for track in usable})
    wanted = language or captions.original_language
    if wanted is None:
        if len(available) > 1:
            raise TranscriptError(
                "original language is unknown; pass --lang "
                f"(available: {', '.join(available)})"
            )
        wanted = available[0]
    for source in _SOURCE_PREFERENCE:
        track = best_language_match(
            wanted,
            (track for track in usable if track.source == source),
            language=lambda track: track.language,
        )
        if track is not None:
            return track
    raise NoCaptionsError(
        f"video has no Captions in {wanted} (available: {', '.join(available)})"
    )


def generate_transcript(
    video_id: str,
    *,
    language: str | None,
    model: str,
    audio: AudioSource,
    recognizer: SpeechRecognizer,
    inspector: AudioInspector,
    target: str,
    progress: Callable[[str], None],
) -> Transcript:
    """Speech Recognition over the video's audio, which is deleted afterwards."""
    with tempfile.TemporaryDirectory(prefix="youtube-cli-") as directory:
        progress(f"downloading audio for {video_id}")
        path = audio.download(target, Path(directory))
        spoken = (
            _engine_language(language)
            if language is not None
            else recognizer.detect_language(path, model=model)
        )
        progress(f"recognizing speech ({spoken}) with {model}")
        segments = recognizer.recognize(
            path,
            model=model,
            language=spoken,
            prompt=CHINESE_PROMPT if spoken == "zh" else None,
        )
        duration = inspector.duration(path)
        if any(segment.end > duration for segment in segments):
            raise TranscriptError(
                "Speech Recognition returned a segment beyond the audio duration"
            )
    return Transcript(
        video_id=video_id,
        language=language or spoken,
        source="generated",
        segments=segments,
        uncertain=any(_has_repeated_sequence(segment.text) for segment in segments),
    )


def _has_repeated_sequence(text: str) -> bool:
    tokens = text.casefold().split()
    counts: dict[tuple[str, ...], int] = {}
    for index in range(max(0, len(tokens) - 3)):
        sequence = tuple(tokens[index : index + 4])
        counts[sequence] = counts.get(sequence, 0) + 1
        if counts[sequence] >= 3:
            return True
    return False


def _engine_language(language: str) -> str:
    return language.split("-")[0].lower()


@dataclass(frozen=True)
class FakeTrack:
    language: str
    source: Source
    segments: tuple[Segment, ...]
    translated: bool = False


@dataclass(frozen=True)
class FakeVideo:
    original_language: str | None
    tracks: tuple[FakeTrack, ...]


class InMemoryCaptionSource:
    def __init__(
        self,
        videos: dict[str, FakeVideo] | None = None,
        *,
        restricted: bool = False,
        network_error: bool = False,
    ) -> None:
        self.videos = videos or {}
        self.restricted = restricted
        self.network_error = network_error
        self.list_calls: list[str] = []

    def list_captions(self, target: str) -> VideoCaptions:
        self.list_calls.append(target)
        if self.network_error:
            raise NetworkError("network failure")
        if self.restricted:
            raise VideoRestrictedError(f"video {target} is restricted")
        video = self.videos.get(target)
        if video is None:
            raise NotFoundError(f"video {target} not found")
        return VideoCaptions(
            original_language=video.original_language,
            tracks=tuple(
                CaptionTrack(
                    language=track.language,
                    source=track.source,
                    translated=track.translated,
                    ref=str(index),
                )
                for index, track in enumerate(video.tracks)
            ),
        )

    def fetch_segments(
        self, target: str, track: CaptionTrack
    ) -> tuple[Segment, ...]:
        return self.videos[target].tracks[int(track.ref)].segments


class InMemoryMediaSource(InMemoryCaptionSource):
    def __init__(self, media: dict[str, tuple[str, FakeVideo]]) -> None:
        super().__init__({target: video for target, (_, video) in media.items()})
        self._media = media
        self.resolutions: list[str] = []

    def resolve(self, target: str) -> ResolvedMedia:
        self.resolutions.append(target)
        video_id, _ = self._media[target]
        return ResolvedMedia(video_id=video_id, captions=self.list_captions(target))


class InMemoryAudioSource:
    def __init__(self, *, network_error: bool = False) -> None:
        self.network_error = network_error
        self.downloads: list[str] = []
        self.paths: list[Path] = []

    def download(self, target: str, directory: Path) -> Path:
        self.downloads.append(target)
        name = parse_video_id(target) or hashlib.sha256(target.encode()).hexdigest()
        path = directory / f"{name}.m4a"
        path.write_bytes(b"audio")
        self.paths.append(path)
        if self.network_error:
            raise NetworkError("network failure")
        return path


@dataclass
class InMemoryAudioInspector:
    duration_seconds: float = 60.0

    def __init__(self, *, duration: float = 60.0) -> None:
        self.duration_seconds = duration

    def duration(self, audio: Path) -> float:
        return self.duration_seconds


@dataclass(frozen=True)
class RecognitionCall:
    model: str
    language: str
    prompt: str | None


@dataclass
class InMemorySpeechRecognizer:
    language: str = "en"
    segments: tuple[Segment, ...] = ()
    fails: bool = False
    detections: int = 0
    runs: list[RecognitionCall] = field(default_factory=list[RecognitionCall])

    def detect_language(self, audio: Path, *, model: str) -> str:
        self.detections += 1
        return self.language

    def recognize(
        self, audio: Path, *, model: str, language: str, prompt: str | None
    ) -> tuple[Segment, ...]:
        if not audio.exists():
            raise AssertionError(f"audio is missing: {audio}")
        self.runs.append(RecognitionCall(model=model, language=language, prompt=prompt))
        if self.fails:
            raise TranscriptError("Speech Recognition failed")
        return self.segments


_RESTRICTED_MARKERS = (
    "private video",
    "members-only",
    "members only",
    "join this channel",
    "age-restricted",
    "confirm your age",
    "inappropriate for some users",
)
_NOT_FOUND_MARKERS = (
    "video unavailable",
    "video is unavailable",
    "has been removed",
    "does not exist",
    "incomplete youtube id",
    "truncated",
)


class _SilentLogger:
    """Keeps yt-dlp off stdout and stderr; failures surface as exceptions."""

    def debug(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        pass

    def error(self, message: str) -> None:
        pass


def import_extra(module: str) -> Any:
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise TranscriptsExtraMissingError(
            f"transcripts need the optional extra; run: {INSTALL_HINT}"
        ) from exc


def with_yt_dlp(
    yt_dlp: Any, video_id: str, options: dict[str, object], action: Callable[[Any], Any]
) -> Any:
    options = {
        "quiet": True,
        "no_warnings": True,
        "logger": _SilentLogger(),
        "noplaylist": True,
        **options,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            return action(ydl)
    except Exception as exc:
        raise _translate_error(video_id, exc) from exc


def target_url(target: str) -> str:
    video_id = parse_video_id(target)
    return f"https://www.youtube.com/watch?v={video_id}" if video_id else target


def _captions_from(info: dict[str, object], target: str) -> VideoCaptions:
    parsed = urlparse(target)
    host = (parsed.hostname or "").lower()
    youtube = (
        parse_video_id(target) is not None
        or host == "youtu.be"
        or host == "youtube.com"
        or host.endswith(".youtube.com")
    )
    tracks = (
        *_tracks_from(info.get("subtitles"), source="captions" if youtube else "subtitles"),
        *_tracks_from(
            info.get("automatic_captions"),
            source="auto-captions" if youtube else "auto-subtitles",
        ),
    )
    return VideoCaptions(
        original_language=_original_language(info, tracks), tracks=tracks
    )


def _resolved_media_id(info: dict[str, object], target: str) -> str:
    site = _as_str(info.get("extractor_key") or info.get("extractor"))
    media_id = _as_str(info.get("id"))
    if site and media_id:
        return f"{site}:{media_id}"
    canonical = _as_str(info.get("webpage_url")) or target
    return f"url:{hashlib.sha256(canonical.encode()).hexdigest()}"


def validate_cookie_file(cookie_file: Path) -> Path:
    path = cookie_file.expanduser().resolve()
    repository = Path(__file__).resolve().parents[2]
    if (
        not path.is_file()
        or path.is_relative_to(repository)
        or path.stat().st_mode & 0o077
    ):
        raise TranscriptError(
            "cookie file must be outside the repository and have owner-only "
            "permissions (chmod 600)"
        )
    return path


def cookie_options(
    cookie_file: Path | None, cookies_from_browser: str | None
) -> dict[str, object]:
    if cookie_file is not None:
        return {"cookiefile": str(validate_cookie_file(cookie_file))}
    if cookies_from_browser is not None:
        return {"cookiesfrombrowser": (cookies_from_browser,)}
    return {}


class LiveCaptionSource:
    """Captions via yt-dlp. Browser cookies are used only when explicitly requested."""

    def __init__(
        self,
        *,
        cookie_file: Path | None = None,
        cookies_from_browser: str | None = None,
    ) -> None:
        self._yt_dlp = import_extra("yt_dlp")
        self._cookies = cookie_options(cookie_file, cookies_from_browser)

    def resolve(self, target: str) -> ResolvedMedia:
        info = self._info(target)
        return ResolvedMedia(
            video_id=_resolved_media_id(info, target), captions=_captions_from(info, target)
        )

    def list_captions(self, target: str) -> VideoCaptions:
        return _captions_from(self._info(target), target)

    def _info(self, target: str) -> dict[str, object]:
        return _object_map(
            self._call(
                target,
                lambda ydl: ydl.extract_info(
                    target_url(target), download=False, process=False
                ),
            )
        )

    def fetch_segments(
        self, target: str, track: CaptionTrack
    ) -> tuple[Segment, ...]:
        body = self._call(target, lambda ydl: ydl.urlopen(track.ref).read())
        try:
            if track.format in {"vtt", "srt"}:
                return segments_from_timed_text(body.decode("utf-8-sig"))
            if track.format == "ttml":
                return segments_from_ttml(body)
            payload = json.loads(body)
        except (ET.ParseError, UnicodeDecodeError, ValueError) as exc:
            raise TranscriptError("yt-dlp returned unreadable subtitles") from exc
        return segments_from_json3(payload)

    def _call(self, video_id: str, action: Callable[[Any], Any]) -> Any:
        return with_yt_dlp(
            self._yt_dlp, video_id, {"skip_download": True, **self._cookies}, action
        )


class LiveAudioInspector:
    def __init__(self) -> None:
        require_media_tools()

    def duration(self, audio: Path) -> float:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(audio),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise TranscriptError("ffprobe could not read the audio duration")
        value = _object_map(
            _object_map(json.loads(result.stdout)).get("format")
        ).get("duration")
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise TranscriptError("ffprobe returned an invalid audio duration")
        try:
            duration = float(value)
        except ValueError as exc:
            raise TranscriptError("ffprobe returned an invalid audio duration") from exc
        if duration <= 0:
            raise TranscriptError("ffprobe returned an invalid audio duration")
        return duration


class LiveAudioSource:
    """A video's audio via yt-dlp, with explicitly requested site authentication."""

    def __init__(
        self,
        *,
        cookie_file: Path | None = None,
        cookies_from_browser: str | None = None,
    ) -> None:
        self._yt_dlp: Any = None
        self._cookies = cookie_options(cookie_file, cookies_from_browser)

    def download(self, target: str, directory: Path) -> Path:
        local = Path(target).expanduser()
        if local.is_file():
            return local
        if self._yt_dlp is None:
            self._yt_dlp = import_extra("yt_dlp")

        def fetch(ydl: Any) -> str:
            info = ydl.extract_info(target_url(target), download=True)
            return ydl.prepare_filename(info)

        options: dict[str, object] = {
            "format": "bestaudio/best",
            "outtmpl": str(directory / "%(id)s.%(ext)s"),
            **self._cookies,
        }
        return Path(with_yt_dlp(self._yt_dlp, target, options, fetch))


class LiveSpeechRecognizer:
    """Speech Recognition via mlx-whisper; everything it prints goes to stderr."""

    def __init__(self, stderr: TextIO) -> None:
        try:
            self._whisper = import_extra("mlx_whisper")
        except TranscriptsExtraMissingError:
            if (sys.platform, platform.machine()) != ("darwin", "arm64"):
                raise TranscriptError(
                    "Speech Recognition needs an Apple Silicon Mac"
                ) from None
            raise
        self._stderr = stderr

    def detect_language(self, audio: Path, *, model: str) -> str:
        whisper: Any = importlib.import_module("mlx_whisper.transcribe")
        with self._engine(model):
            loaded = whisper.ModelHolder.get_model(model, whisper.mx.float16)
            if not loaded.is_multilingual:
                return "en"
            mel = whisper.log_mel_spectrogram(
                str(audio), n_mels=loaded.dims.n_mels, padding=whisper.N_SAMPLES
            )
            window = whisper.pad_or_trim(mel, whisper.N_FRAMES, axis=-2)
            _, probabilities = loaded.detect_language(window.astype(whisper.mx.float16))
        return str(max(probabilities, key=probabilities.get))

    def recognize(
        self, audio: Path, *, model: str, language: str, prompt: str | None
    ) -> tuple[Segment, ...]:
        with self._engine(model):
            result = self._whisper.transcribe(
                str(audio),
                path_or_hf_repo=model,
                language=language,
                initial_prompt=prompt,
                verbose=False,
            )
        return segments_from_whisper(result)

    @contextmanager
    def _engine(self, model: str) -> Generator[None]:
        if not Path(model).exists() and not self._downloaded(model):
            print(
                f"downloading Speech Recognition model {model} (first use only)",
                file=self._stderr,
                flush=True,
            )
        try:
            with redirect_stdout(self._stderr):
                yield
        except Exception as exc:
            raise TranscriptError(f"Speech Recognition failed: {exc}") from exc

    def _downloaded(self, model: str) -> bool:
        try:
            hub: Any = importlib.import_module("huggingface_hub")
            return isinstance(hub.try_to_load_from_cache(model, "config.json"), str)
        except Exception:
            return False


def segments_from_whisper(result: object) -> tuple[Segment, ...]:
    return tuple(
        Segment(start=_as_float(entry.get("start")), end=_as_float(entry.get("end")), text=text)
        for entry in map(_object_map, _object_list(_object_map(result).get("segments")))
        if (text := _as_str(entry.get("text")).strip())
    )


def _translate_error(video_id: str, exc: Exception) -> Exception:
    message = str(exc)
    lowered = message.lower()
    if any(marker in lowered for marker in _RESTRICTED_MARKERS):
        return VideoRestrictedError(
            f"video {video_id} is restricted (age-gated, members-only or private); "
            "transcripts only work for public videos"
        )
    if any(marker in lowered for marker in _NOT_FOUND_MARKERS):
        return NotFoundError(f"video {video_id} not found")
    if type(exc).__name__ in {"DownloadError", "ExtractorError"}:
        return TranscriptError(f"yt-dlp failed: {message}")
    return NetworkError(f"network failure: {message}")


def _original_language(
    info: dict[str, object], tracks: tuple[CaptionTrack, ...]
) -> str | None:
    language = info.get("language")
    if isinstance(language, str) and language:
        return language
    audio = [
        (_as_int(entry.get("language_preference")), language)
        for entry in map(_object_map, _object_list(info.get("formats")))
        if isinstance(language := entry.get("language"), str) and language
    ]
    marked = next(
        (language for preference, language in audio if preference >= _ORIGINAL_AUDIO),
        None,
    )
    if marked is not None:
        return marked
    spoken = next(
        (
            track.language
            for track in tracks
            if track.source in {"auto-captions", "auto-subtitles"} and not track.translated
        ),
        None,
    )
    if spoken is not None:
        return spoken
    languages = {language for _, language in audio}
    return next(iter(languages)) if len(languages) == 1 else None


def _tracks_from(value: object, *, source: Source) -> tuple[CaptionTrack, ...]:
    tracks: dict[str, CaptionTrack] = {}
    for key, formats in _object_map(value).items():
        entries = tuple(map(_object_map, _object_list(formats)))
        entry = next(
            (
                entry
                for extension in _SUBTITLE_FORMATS
                for entry in entries
                if entry.get("ext") == extension and entry.get("url")
            ),
            None,
        )
        if entry is None:
            continue
        url = _as_str(entry.get("url"))
        track = CaptionTrack(
            language=key.removesuffix("-orig"),
            source=source,
            translated="tlang" in parse_qs(urlparse(url).query),
            ref=url,
            format=_as_str(entry.get("ext")),
        )
        known = tracks.get(track.language)
        if known is None or (known.translated and not track.translated):
            tracks[track.language] = track
    return tuple(tracks.values())


def segments_from_json3(payload: object) -> tuple[Segment, ...]:
    timed: list[tuple[int, int, str]] = []
    for event in map(_object_map, _object_list(_object_map(payload).get("events"))):
        text = " ".join(
            "".join(
                _as_str(seg.get("utf8"))
                for seg in map(_object_map, _object_list(event.get("segs")))
            ).split()
        )
        if not text:
            continue
        start = _as_int(event.get("tStartMs"))
        timed.append((start, start + _as_int(event.get("dDurationMs")), text))
    segments: list[Segment] = []
    for index, (start, end, text) in enumerate(timed):
        # Automatic Captions overlap the next Segment while it scrolls in.
        following = timed[index + 1][0] if index + 1 < len(timed) else None
        if following is not None and (start < following < end or end == start):
            end = max(start, following)
        segments.append(Segment(start=start / 1000, end=end / 1000, text=text))
    return tuple(segments)


def segments_from_ttml(payload: bytes) -> tuple[Segment, ...]:
    root = ET.fromstring(payload)
    segments: list[Segment] = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "p":
            continue
        begin = element.get("begin")
        if begin is None:
            continue
        start = _subtitle_seconds(begin)
        end_value = element.get("end")
        duration = element.get("dur")
        end = (
            _subtitle_seconds(end_value)
            if end_value is not None
            else start + _subtitle_seconds(duration)
            if duration is not None
            else start
        )
        text = " ".join("".join(element.itertext()).split())
        if text:
            segments.append(Segment(start=start, end=end, text=text))
    return tuple(segments)


def _subtitle_seconds(value: str) -> float:
    units = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
    for suffix, multiplier in units.items():
        if value.endswith(suffix):
            return float(value[: -len(suffix)]) * multiplier
    return _timestamp_seconds(value)


_TIMED_LINE = re.compile(
    r"(?P<start>(?:\d+:)?\d{2}:\d{2}[.,]\d{3})\s+-->\s+"
    r"(?P<end>(?:\d+:)?\d{2}:\d{2}[.,]\d{3})"
)


def segments_from_timed_text(value: str) -> tuple[Segment, ...]:
    lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments: list[Segment] = []
    index = 0
    while index < len(lines):
        match = _TIMED_LINE.match(lines[index])
        if match is None:
            index += 1
            continue
        index += 1
        text_lines: list[str] = []
        while index < len(lines) and lines[index].strip():
            text_lines.append(lines[index])
            index += 1
        text = " ".join(
            html.unescape(re.sub(r"<[^>]+>", "", line)).strip() for line in text_lines
        ).strip()
        if text:
            segments.append(
                Segment(
                    start=_timestamp_seconds(match.group("start")),
                    end=_timestamp_seconds(match.group("end")),
                    text=text,
                )
            )
    return tuple(segments)


def _timestamp_seconds(value: str) -> float:
    parts = value.replace(",", ".").split(":")
    hours = int(parts[0]) if len(parts) == 3 else 0
    minutes = int(parts[-2])
    seconds = float(parts[-1])
    return hours * 3600 + minutes * 60 + seconds


def _object_map(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    typed = cast(dict[object, object], value)
    return {str(key): item for key, item in typed.items()}


def _object_list(value: object) -> list[object]:
    if not isinstance(value, list):
        return []
    return cast(list[object], value)


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def _as_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)
