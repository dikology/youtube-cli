from pathlib import Path

from youtube_cli.frames import InMemoryFrameSource, LiveFrameSource
from youtube_cli.transcripts import FakeTrack, FakeVideo, InMemoryMediaSource, Segment

URL = "https://www.instagram.com/reel/abc123/"


def _media_source() -> InMemoryMediaSource:
    return InMemoryMediaSource(
        {
            URL: (
                "instagram:abc123",
                FakeVideo(
                    original_language="en",
                    tracks=(
                        FakeTrack(
                            "en",
                            "subtitles",
                            (Segment(start=0.0, end=1.0, text="Hello"),),
                        ),
                    ),
                ),
            )
        }
    )


def test_frames_writes_a_png_and_reports_duration_and_sampled_times(invoke) -> None:
    frames = InMemoryFrameSource(duration=12.0)

    result = invoke(
        ["video", "frames", URL, "--at", "3.5"],
        media=_media_source(),
        frames=frames,
    )

    assert result.exit_code == 0
    body = result.json()
    assert body["data"]["duration"] == 12.0
    assert body["data"]["times"] == [
        0.0,
        1.0,
        2.0,
        3.0,
        3.5,
        4.0,
        5.0,
        6.0,
        7.0,
        8.0,
        9.0,
        10.0,
        11.0,
    ]
    path = Path(body["data"]["path"])
    assert path.is_file()
    assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert frames.calls == [(URL, "instagram:abc123", (3.5,))]


def test_live_frames_probes_duration_and_builds_a_labelled_contact_sheet(
    monkeypatch, tmp_path: Path
) -> None:
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"video")
    commands: list[list[str]] = []
    monkeypatch.setattr("youtube_cli.frames.require_media_tools", lambda: None)

    def run(command: list[str], **kwargs: object):
        commands.append(command)
        if command[0] == "ffprobe":
            return type(
                "Result",
                (),
                {"returncode": 0, "stdout": '{"format":{"duration":"120.0"}}'},
            )()
        Path(command[-1]).write_bytes(b"\x89PNG\r\n\x1a\nframe")
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr("youtube_cli.frames.subprocess.run", run)

    sheet = LiveFrameSource().create(
        str(media), media_id="local:test", at=(5.0,), cache_dir=tmp_path / "cache"
    )

    assert sheet.duration == 120.0
    assert sheet.times == (0.0, 5.0, 10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0, 110.0)
    assert sheet.path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert commands[0][0] == "ffprobe"
    ffmpeg = commands[1]
    filter_graph = ffmpeg[ffmpeg.index("-filter_complex") + 1]
    assert "overlay=8:2" in filter_graph
    assert "xstack=inputs=13" in filter_graph


def test_unsupported_target_fails_without_a_partial_sheet(
    invoke, cache_dir: Path
) -> None:
    result = invoke(
        ["video", "frames", URL],
        media=_media_source(),
        frames=InMemoryFrameSource(fails=True),
    )

    assert result.exit_code == 1
    assert "yt-dlp failed" in result.json()["error"]["message"]
    assert list(cache_dir.glob("frames/*.png")) == []


def test_frames_missing_ffmpeg_has_an_actionable_error(
    invoke, monkeypatch
) -> None:
    monkeypatch.setattr(
        "youtube_cli.transcripts.shutil.which",
        lambda tool: None if tool == "ffmpeg" else "/usr/bin/ffprobe",
    )
    media = _media_source()

    result = invoke(["video", "frames", URL], media=media)

    assert result.exit_code == 10
    assert result.json()["error"]["code"] == "media_tools_missing"
    assert "brew install ffmpeg" in result.json()["error"]["message"]
    assert media.resolutions == []
