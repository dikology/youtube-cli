# youtube-cli

A personal, local-first command line for one person's YouTube library and the videos in it.

## Language

**Library Cache**:
The local, disposable copy of everything the CLI has learned from YouTube. Anything in it can be rebuilt, at the cost of time or quota.
_Avoid_: Database, store

**Captions**:
Timed text for a video that YouTube itself holds, whether written by the uploader or produced by YouTube automatically.
_Avoid_: Subtitles, transcription

**Transcript**:
The timed text of a video's speech as held by the CLI: an ordered list of Segments in one language, with a Source.
_Avoid_: Transcription, subtitles, captions (when meaning the CLI's copy)

**Segment**:
One stretch of a Transcript: a start time, an end time, and the text spoken between them.
_Avoid_: Line, cue, chunk

**Source**:
Where a Transcript came from: `captions` when taken from uploader-written Captions, `auto-captions` when taken from Captions YouTube produced automatically, `subtitles` or `auto-subtitles` when supplied by another site, and `generated` when produced by Speech Recognition. Media has at most one Transcript per language, whatever its Source.
_Avoid_: Origin, provider

**Media Identity**:
The stable cache identity of media: a YouTube video ID, another site's extractor and media ID resolved by `yt-dlp`, a canonical-URL hash when an extractor has no media ID, or a SHA-256 content hash for a local file. Different URLs that resolve to the same media share a Media Identity. The legacy `video_id` field in Transcript JSON and the cache schema holds this identity for compatibility.
_Avoid_: Filename, cache key

**Frame Sheet**:
One PNG containing video frames sampled evenly across the media's duration, with any explicitly requested times added and a timestamp label on every cell.
_Avoid_: Storyboard, thumbnail, contact sheet (when used as the artifact's formal name)

**Uncertain**:
A flag on a generated Transcript when its text repeats the same four-token sequence three or more times in one Segment. Recognition that returns a Segment beyond the audio duration is rejected instead.
_Avoid_: Confident, accurate

**Speech Recognition**:
Producing a Transcript from a video's audio on this machine, without YouTube's involvement.
_Avoid_: ASR, transcription, STT
