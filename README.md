# youtube-cli

Personal local-first YouTube CLI. The console script is `youtube`.

## Setup

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone <this-repo>
cd youtube-cli
uv sync
```

`uv sync` installs the `youtube` script into `.venv`. Use `uv run youtube …`, or put `.venv/bin` on your `PATH`.

### 1. Google Cloud project

1. Open the [Google Cloud Console](https://console.cloud.google.com/) and create a project (or pick an existing one).
2. Enable **YouTube Data API v3** for that project: [API library](https://console.cloud.google.com/apis/library/youtube.googleapis.com).

### 2. OAuth consent screen

1. Go to [APIs & Services → OAuth consent screen](https://console.cloud.google.com/apis/credentials/consent).
2. User type: **External**.
3. Leave the app in **Testing**. Do not publish it.
4. Add your Google account under **Test users**. Only listed accounts can sign in.
5. Scopes: you do not need to pre-register them; `youtube auth login` requests `youtube.readonly` at runtime.

A Testing client expires the refresh token about weekly. That is expected — see [Weekly Testing-app re-login](#weekly-testing-app-re-login).

### 3. Desktop OAuth client

1. Go to [APIs & Services → Credentials](https://console.cloud.google.com/apis/credentials).
2. **Create credentials → OAuth client ID**.
3. Application type: **Desktop app**.
4. Download the JSON. Google names it something like `client_secret_….apps.googleusercontent.com.json`.

Do not commit this file. It is a client secret for an installed app, not a token, but it still stays off git.

### 4. Put the client secret on disk

Default path:

```bash
mkdir -p ~/.config/youtube-cli
mv ~/Downloads/client_secret_*.json ~/.config/youtube-cli/client_secret.json
```

Or point at the downloaded file / paste the values:

| Source | How |
| --- | --- |
| `~/.config/youtube-cli/client_secret.json` | Default. GCP “Desktop app” JSON (`installed.client_id` / `installed.client_secret`). |
| `YOUTUBE_CLIENT_SECRET_FILE` | Absolute path to that same JSON. |
| `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` | The two string values from the JSON, no file. |

The CLI checks them in that order: env file, then env vars, then the default path.

### 5. Log in

```bash
uv run youtube auth login
```

This opens the system browser, listens on `http://127.0.0.1:<port>`, and completes Google's desktop loopback. Sign in with the test user you added. No other command opens a browser.

Tokens are stored in the macOS Keychain under service `youtube-cli`. Confirm with:

```bash
uv run youtube auth status
```

`auth status` prints channel title, `token_ok`, and `expires_at`. It never prints the token.

## Auth

```
youtube auth login
youtube auth status
youtube auth logout
youtube auth logout --wipe
```

`auth logout` deletes Keychain tokens only. `auth logout --wipe` also deletes the SQLite cache. Neither removes `client_secret.json`.

### Weekly Testing-app re-login

Access tokens expire in about an hour and are refreshed automatically from the Keychain refresh token. This project stays on a GCP OAuth client in **Testing**, so Google expires that refresh token about weekly. `auth status` reporting `token_ok: false` after a week is expected — run `youtube auth login` again. That is not a product bug.

## Cache

Library cache: `~/.cache/youtube-cli/library.sqlite` (override with `YOUTUBE_CACHE_DIR`).

```
youtube cache status
youtube cache clear
```

`cache clear` deletes the SQLite file only. `auth logout --wipe` deletes tokens and the cache. Neither removes `client_secret.json`.

## Transcripts and frame sheets

```
youtube video transcript <id-url-or-local-file>
youtube video transcript <target> --lang fr
youtube video transcript <target> --table
youtube video transcript <target> --text
youtube video transcript <target> --generate
youtube video frames <id-url-or-local-file>
youtube video frames <target> --at 42.5
```

`video transcript` returns a video's Transcript from site-supplied subtitles or local Speech Recognition. It needs no `auth login` and accepts a bare YouTube ID, a YouTube URL, any URL `yt-dlp` resolves, or a local media file. Local files are read directly without network access or a caption lookup. `youtube video get` still accepts only the YouTube forms.

These media commands use `yt-dlp`; Speech Recognition also uses `mlx-whisper`. Install the optional extra for remote media and generated Transcripts (see `docs/adr/0001-unofficial-download-path-for-transcripts.md`):

```bash
uv sync --extra transcripts
```

Without the extra the command exits with `transcripts_extra_missing` and prints that line. No library command depends on it.

- Uploader-written YouTube Captions are preferred (`source: captions`), then YouTube's automatic ones (`source: auto-captions`). Other sites use `subtitles` and `auto-subtitles`. Machine-translated tracks are never used.
- `--lang <code>` picks the language. Without it, the media's original language is used when known.
- Media without a suitable subtitle track gets a Transcript from Speech Recognition (`source: generated`). `--generate` skips subtitle tracks.
- Transcripts are cached one per media and language. YouTube uses its video ID, other remote media uses its resolved extractor and media ID, and local files use a SHA-256 content hash. URLs resolving to the same media share an entry. `--fresh` refetches and `--offline` never fetches or generates. `cache status` reports a `transcripts` count.
- Output is JSON by default: `data` holds `video_id`, `language`, `source` and `segments`, each Segment with `start`, `end` (seconds) and `text`. Recognition with a repeated four-token sequence three or more times adds `uncertain: true`; a Segment beyond the probed audio duration is rejected. `--table` prints one Segment per row; `--text` prints only the text.
- Site authentication is off by default. `--cookies <file>` passes a cookie file to `yt-dlp`; it must be outside the repository and have owner-only permissions (`chmod 600`). `--cookies-from-browser <browser>` reads an existing browser profile's cookies without launching a browser. The two flags cannot be combined, and cookie values are never logged.
- Restricted videos (age-gated, members-only, private) fail with `video_restricted`.

`video frames` downloads remote video when necessary, samples 12 cells evenly across its duration, and writes one PNG contact sheet with a timestamp label on every cell. Repeat `--at <seconds>` to add specific cells. Output JSON has `data.path`, `data.duration` and `data.times`; it is independent of transcript output. Sheets are written under `~/.cache/youtube-cli/frames` (or `YOUTUBE_CACHE_DIR/frames`), and failed downloads or renders leave no partial PNG.

Both media commands need `ffmpeg` and `ffprobe` on `PATH` when they probe or render media. Install them with `brew install ffmpeg`.

| Error code | Exit | Meaning |
| --- | --- | --- |
| `no_captions` | 7 | The media has no subtitles in the requested language, and that language is not the one spoken, so Speech Recognition cannot produce it either. |
| `transcripts_extra_missing` | 8 | The `transcripts` extra is not installed. |
| `video_restricted` | 9 | The video is age-gated, members-only or private. |
| `media_tools_missing` | 10 | `ffmpeg` or `ffprobe` is missing. |

### Speech Recognition

Speech Recognition runs locally with `mlx-whisper`, so it needs an Apple Silicon Mac. Nothing is sent to a cloud service.

- The model defaults to large-v3 (`mlx-community/whisper-large-v3-mlx`). Set `YOUTUBE_WHISPER_MODEL` to another Hugging Face repo or a local model directory to change it, for example `YOUTUBE_WHISPER_MODEL=mlx-community/whisper-large-v3-turbo`.
- The model is downloaded on first use (about 3 GB for large-v3) into the Hugging Face cache, with a notice on stderr. Later runs reuse it.
- Remote audio is downloaded with `yt-dlp` to a temporary directory and deleted when the run ends, whether it succeeds or fails.
- `--lang` is passed to the engine; without it the engine detects the spoken language. Chinese is prompted towards Simplified script with punctuation.
- Progress goes to stderr; stdout holds only the result.
