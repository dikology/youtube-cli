import hashlib
import sys
import types
from pathlib import Path

from youtube_cli.transcripts import (
    FakeTrack,
    FakeVideo,
    InMemoryAudioSource,
    InMemoryCaptionSource,
    InMemoryAudioInspector,
    InMemoryMediaSource,
    InMemorySpeechRecognizer,
    LiveAudioSource,
    LiveCaptionSource,
    Segment,
)

URL = "https://www.instagram.com/reel/abc123/"
HELLO = (Segment(start=0.0, end=2.5, text="Hello from Instagram."),)


def _media_source(*urls: str) -> InMemoryMediaSource:
    return InMemoryMediaSource(
        {
            url: (
                "instagram:abc123",
                FakeVideo(
                    original_language="en",
                    tracks=(FakeTrack("en", "subtitles", HELLO),),
                ),
            )
            for url in urls
        }
    )


def test_non_youtube_url_returns_site_subtitles(invoke) -> None:
    media = _media_source(URL)

    result = invoke(["video", "transcript", URL], media=media)

    assert result.exit_code == 0
    assert result.json()["data"] == {
        "video_id": "instagram:abc123",
        "language": "en",
        "source": "subtitles",
        "segments": [{"start": 0.0, "end": 2.5, "text": "Hello from Instagram."}],
    }
    assert media.resolutions == [URL]


def test_urls_resolving_to_the_same_media_share_a_cache_entry(invoke) -> None:
    other_url = "https://instagram.com/reel/abc123/?utm_source=share"
    media = _media_source(URL, other_url)
    invoke(["video", "transcript", URL], media=media)

    second = invoke(["video", "transcript", other_url], media=media)

    assert second.exit_code == 0
    assert second.json()["meta"]["from_cache"] is True
    assert media.resolutions == [URL, other_url]


def test_local_media_is_transcribed_without_caption_lookup_or_network(
    invoke, tmp_path: Path
) -> None:
    media_path = tmp_path / "clip.mp4"
    media_path.write_bytes(b"local media")
    captions = InMemoryCaptionSource()
    audio = InMemoryAudioSource()
    recognizer = InMemorySpeechRecognizer(language="en", segments=HELLO)

    result = invoke(
        ["video", "transcript", str(media_path)],
        captions=captions,
        audio=audio,
        recognizer=recognizer,
    )

    assert result.exit_code == 0
    assert result.json()["data"] == {
        "video_id": f"sha256:{hashlib.sha256(b'local media').hexdigest()}",
        "language": "en",
        "source": "generated",
        "segments": [{"start": 0.0, "end": 2.5, "text": "Hello from Instagram."}],
    }
    assert captions.list_calls == []
    assert audio.downloads == [str(media_path)]


def test_extensionless_relative_local_file_is_not_a_youtube_id(
    invoke, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("clip").write_bytes(b"local media")
    captions = InMemoryCaptionSource()
    audio = InMemoryAudioSource()

    result = invoke(
        ["video", "transcript", "clip"],
        captions=captions,
        audio=audio,
        recognizer=InMemorySpeechRecognizer(segments=HELLO),
    )

    assert result.exit_code == 0
    assert result.json()["data"]["video_id"].startswith("sha256:")
    assert captions.list_calls == []
    assert audio.downloads == ["clip"]


def test_recognition_beyond_audio_duration_is_rejected(invoke) -> None:
    recognizer = InMemorySpeechRecognizer(language="en", segments=HELLO)

    result = invoke(
        ["video", "transcript", "vidTalk1", "--generate"],
        audio=InMemoryAudioSource(),
        recognizer=recognizer,
        inspector=InMemoryAudioInspector(duration=2.0),
    )

    assert result.exit_code == 1
    assert "duration" in result.json()["error"]["message"]
    assert invoke(["video", "transcript", "vidTalk1", "--offline"]).exit_code == 1


def test_repeated_four_token_sequence_is_flagged_uncertain(invoke) -> None:
    repeated = Segment(
        start=0.0,
        end=2.0,
        text="one two three four one two three four one two three four",
    )

    result = invoke(
        ["video", "transcript", "vidTalk1", "--generate"],
        audio=InMemoryAudioSource(),
        recognizer=InMemorySpeechRecognizer(segments=(repeated,)),
    )

    assert result.exit_code == 0
    assert result.json()["data"]["uncertain"] is True


def test_missing_ffmpeg_fails_before_downloading(invoke, monkeypatch) -> None:
    monkeypatch.setattr(
        "youtube_cli.transcripts.shutil.which",
        lambda tool: None if tool == "ffmpeg" else "/usr/bin/ffprobe",
    )
    audio = InMemoryAudioSource()

    result = invoke(
        ["video", "transcript", "vidTalk1", "--generate"],
        audio=audio,
        recognizer=InMemorySpeechRecognizer(segments=HELLO),
        inspector=None,
    )

    assert result.exit_code == 10
    assert result.json()["error"]["code"] == "media_tools_missing"
    assert "brew install ffmpeg" in result.json()["error"]["message"]
    assert audio.downloads == []


def test_audio_download_passes_an_explicit_cookie_file_to_yt_dlp(
    monkeypatch, tmp_path: Path
) -> None:
    seen: dict[str, object] = {}

    class _Downloader:
        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def extract_info(self, url: str, **kwargs: object) -> dict[str, object]:
            seen["url"] = url
            return {"id": "abc123"}

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / "abc123.m4a")

    def youtube_dl(options: dict[str, object]) -> _Downloader:
        seen.update(options)
        return _Downloader()

    monkeypatch.setitem(
        sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=youtube_dl)
    )
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("cookies")
    cookies.chmod(0o600)

    LiveAudioSource(cookie_file=cookies).download(URL, tmp_path)

    assert seen["url"] == URL
    assert seen["cookiefile"] == str(cookies)


def test_cookie_file_must_have_owner_only_permissions(
    invoke, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(
        sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=lambda options: None)
    )
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("secret")
    cookies.chmod(0o644)
    media = _media_source(URL)

    result = invoke(
        ["video", "transcript", URL, "--cookies", str(cookies)], media=media
    )

    assert result.exit_code == 1
    assert "chmod 600" in result.json()["error"]["message"]
    assert str(cookies) not in result.stdout
    assert media.resolutions == []


def test_youtube_shorts_url_is_resolved_by_yt_dlp(invoke) -> None:
    shorts = "https://www.youtube.com/shorts/dQw4w9WgXcQ"
    media = InMemoryMediaSource(
        {
            shorts: (
                "youtube:dQw4w9WgXcQ",
                FakeVideo(
                    original_language="en",
                    tracks=(FakeTrack("en", "captions", HELLO),),
                ),
            )
        }
    )

    result = invoke(["video", "transcript", shorts], media=media)

    assert result.exit_code == 0
    assert result.json()["data"]["video_id"] == "youtube:dQw4w9WgXcQ"
    assert result.json()["data"]["source"] == "captions"


def test_cached_remote_media_can_fetch_another_language(invoke) -> None:
    media = InMemoryMediaSource(
        {
            URL: (
                "instagram:abc123",
                FakeVideo(
                    original_language="en",
                    tracks=(
                        FakeTrack("en", "subtitles", HELLO),
                        FakeTrack(
                            "fr",
                            "subtitles",
                            (Segment(start=0.0, end=2.5, text="Bonjour."),),
                        ),
                    ),
                ),
            )
        }
    )
    invoke(["video", "transcript", URL], media=media)

    result = invoke(["video", "transcript", URL, "--lang", "fr"], media=media)

    assert result.exit_code == 0
    assert result.json()["data"]["language"] == "fr"
    assert result.json()["data"]["segments"][0]["text"] == "Bonjour."


def test_non_youtube_generation_is_cached_by_resolved_media(invoke) -> None:
    media = _media_source(URL)
    audio = InMemoryAudioSource()
    recognizer = InMemorySpeechRecognizer(language="en", segments=HELLO)
    argv = ["video", "transcript", URL, "--generate"]

    first = invoke(argv, media=media, audio=audio, recognizer=recognizer)
    second = invoke(argv, media=media, audio=audio, recognizer=recognizer)

    assert first.json()["data"]["source"] == "generated"
    assert second.json()["meta"]["from_cache"] is True
    assert audio.downloads == [URL]
    assert media.resolutions == [URL]


def test_live_resolver_uses_site_and_media_id_for_cache_identity(
    monkeypatch,
) -> None:
    info = {
        "id": "abc123",
        "extractor_key": "Instagram",
        "language": "en",
        "subtitles": {
            "en": [{"ext": "json3", "url": "https://example.com/subtitles.json3"}]
        },
    }

    class _Downloader:
        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def extract_info(self, url: str, **kwargs: object) -> dict[str, object]:
            return info

    monkeypatch.setitem(
        sys.modules,
        "yt_dlp",
        types.SimpleNamespace(YoutubeDL=lambda options: _Downloader()),
    )
    resolved = LiveCaptionSource().resolve(URL)

    assert resolved.video_id == "Instagram:abc123"
    assert resolved.captions.tracks[0].source == "subtitles"


def test_live_source_reads_site_webvtt_subtitles(monkeypatch) -> None:
    vtt = (
        b"WEBVTT\n\n"
        b"00:00:00.000 --> 00:00:02.500\nHello from a site.\n\n"
        b"00:00:02.500 --> 00:00:04.000\nSecond line.\n"
    )

    class _Response:
        def read(self) -> bytes:
            return vtt

    class _Downloader:
        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def extract_info(self, url: str, **kwargs: object) -> dict[str, object]:
            return {
                "id": "abc123",
                "extractor": "example",
                "subtitles": {
                    "en": [{"ext": "vtt", "url": "https://example.com/subtitles.vtt"}]
                },
            }

        def urlopen(self, url: str) -> _Response:
            return _Response()

    monkeypatch.setitem(
        sys.modules,
        "yt_dlp",
        types.SimpleNamespace(YoutubeDL=lambda options: _Downloader()),
    )
    source = LiveCaptionSource()
    resolved = source.resolve(URL)
    (track,) = resolved.captions.tracks

    assert track.source == "subtitles"
    assert source.fetch_segments(URL, track) == (
        Segment(start=0.0, end=2.5, text="Hello from a site."),
        Segment(start=2.5, end=4.0, text="Second line."),
    )


def test_live_source_reads_site_ttml_subtitles(monkeypatch) -> None:
    ttml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <tt xmlns="http://www.w3.org/ns/ttml"><body><div>
      <p begin="00:00:00.000" end="00:00:02.500">Hello <span>TTML</span>.</p>
      <p begin="00:00:02.500" dur="1.500s">Second line.</p>
    </div></body></tt>"""

    class _Response:
        def read(self) -> bytes:
            return ttml

    class _Downloader:
        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def extract_info(self, url: str, **kwargs: object) -> dict[str, object]:
            return {
                "id": "abc123",
                "extractor": "example",
                "subtitles": {
                    "en": [{"ext": "ttml", "url": "https://example.com/subtitles.ttml"}]
                },
            }

        def urlopen(self, url: str) -> _Response:
            return _Response()

    monkeypatch.setitem(
        sys.modules,
        "yt_dlp",
        types.SimpleNamespace(YoutubeDL=lambda options: _Downloader()),
    )
    source = LiveCaptionSource()
    resolved = source.resolve(URL)
    (track,) = resolved.captions.tracks

    assert source.fetch_segments(URL, track) == (
        Segment(start=0.0, end=2.5, text="Hello TTML."),
        Segment(start=2.5, end=4.0, text="Second line."),
    )
