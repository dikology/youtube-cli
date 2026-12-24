# Unofficial download path, confined to media commands

The YouTube Data API cannot return a video's audio, nor Captions for videos the user does not own, so Transcripts are impossible on the official API alone. We accept `yt-dlp` for this, knowing it is outside YouTube's terms and breaks when YouTube changes, but confine it to the transcript and frame-sheet commands and ship it as an optional extra: every library command stays on the official API with the `youtube.readonly` scope, and a broken downloader can never take the rest of the CLI down with it.

The same download and recognition chain also handles other `yt-dlp` hosts and local media files. Broadening hosts does not broaden the trust boundary: site-specific extraction remains inside `yt-dlp`, no per-site scraper enters the CLI, and the official API library commands remain independent. Remote media is identified by its resolved extractor and media ID, or a canonical-URL hash when an extractor has no media ID; local media uses a content hash. The existing `video_id` JSON and cache field names retain these Media Identities for compatibility.

## Considered Options

- **Stay official-only, accept a user-supplied audio file.** Rejected for remote media: it moves the unofficial download to the user's shell without removing it, and loses subtitle fetching. Local files are nevertheless accepted directly when the user already has the media.
- **Make `yt-dlp` a core dependency.** Rejected: it would tie the stable, quota-bound library commands to a tool that needs frequent updates.
- **Add per-site extractors.** Rejected: host support belongs to `yt-dlp`; an unsupported target produces a clear error.
- **Always use browser cookies.** Rejected: site authentication is opt-in through an owner-only cookie file or an explicitly named browser profile, and never launches a browser.

## Consequences

Speech Recognition runs locally (`mlx-whisper`) and lives in the same optional extra, so the default install stays at `httpx` and `keyring`. Media commands must fail with clear install hints when the extra or required media tools are absent. `ffmpeg` and `ffprobe` are process-level dependencies only for recognition and frame sheets, not for library commands or subtitle-only Transcripts. Frame sheets are separate artifacts and never change Transcript JSON.
