# WhatDaClip Live v2

> Record a YouTube livestream, catch the moments chat explodes, and turn them into captioned vertical reels — all on your own machine.

![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey)
![Local first](https://img.shields.io/badge/Processing-100%25%20local-green)
![License](https://img.shields.io/badge/License-MIT-yellow)

Paste a live URL, hit **Start**, and the app records the stream while watching live chat. When chat spikes — or when you hit the big **CLIP** button — it saves that moment as a clip. Then the built-in editor transcribes it locally with Whisper, suggests a hook and a 45–60 second segment, and exports a 1080×1920 reel with word-pop captions.

## At a glance

| | |
|---|---|
| **Clip window** | 20s before + 40s after a moment (up to 60s) |
| **Spike rule** | ≥ 50 messages / 10s **and** ≥ 1.5× the 5-minute median, after a 5-minute baseline |
| **Auto-clip cooldown** | 90 seconds between spike clips |
| **Reel export** | 1080 × 1920 · 60 fps · H.264 CRF 17 · 15 Mbps (18 cap) · 192 kbps AAC |
| **Captions** | Local Whisper, timed word-pop, white text with black outline |
| **Audio delay** | −1.0s to +2.5s, default +0.5s |
| **Code** | ~2,500 lines of Python + ~1,100 lines of web UI |
| **Server** | Python standard library, loopback only (`localhost:8000`) |

## Screenshots

![Live clipper — record a stream, watch chat, hit CLIP](docs/screenshots/01-live-clipper.png)
*Live clipper — recording controls, live chat rate, and the CLIP button.*

![Editor — transcribe, pick a hook, export a reel](docs/screenshots/02-editor.png)
*Editor — clip inbox, reel preview, hook and trim controls, export.*

> Screenshots show the app idle (no stream running). The UI is the real app, captured locally.

## How it works

```text
YouTube live ──► yt-dlp + ffmpeg ──► recording (stream copy)
                     │
                     ▼
              live chat (10s windows)
                     │ spike ≥ 50 msgs & ≥ 1.5× median
                     ▼
              clip: 20s before + 40s after
                     │
                     ▼
              editor: Whisper transcript → hook + segment
                     │
                     ▼
              reel: 1080×1920, blurred background, captions
```

1. **Record** — yt-dlp resolves the H.264/AAC source and ffmpeg copies it into `CLIPS\<streamer>\live-yt.ts`. A dropped recorder retries up to 10 times with fresh URLs.
2. **Detect** — chat is counted in 10-second windows. After a 5-minute baseline, a window with at least 50 messages and 1.5× the preceding median is a spike (2× or more is strong). Every spike is saved, even during the 90-second auto-clip cooldown.
3. **Clip** — manual clips work the same way: press CLIP and the moment is journaled immediately, then cut once 40 seconds of following video exists.
4. **Edit** — pick a clip, analyse it with local Whisper, review the suggested hook (shown for the first 3.5s) and segment, adjust the trim and audio delay, then export.
5. **Export** — one ffmpeg encode: full source frame over a blurred background, slow zoom and reaction punch-in, word-pop captions in the space below. A matching JSON timeline is saved beside each export.

## Quick start (Windows)

You need Python 3.11+, ffmpeg, ffprobe, yt-dlp and Brave. `py -3 app.py --check` prints the exact recovery command for anything missing.

```powershell
py -3 -m venv --system-site-packages .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py --prepare-whisper
.\start.bat
```

That opens the app at http://localhost:8000. Keep its terminal running while recording or exporting.

- Video storage defaults to `D:\WhatDaClip\whatdaclip-live-v2`. Use `WDC_DATA_DIR` or `--data-dir "D:\another-folder"` to change it.
- To use a different local Whisper model, set `WDC_WHISPER_MODEL` to its directory.
- The optional Brave extension (`extension/`) adds one button that sends the current tab's YouTube URL to the app. Load it unpacked from `brave://extensions` with Developer mode on.

## Project structure

```text
app.py            Local HTTP server (stdlib only, loopback)
clipper.py        Recording, chat monitoring, spike detection, cutting
editor.py         Whisper analysis, edit plans, reel export
media.py          Tool checks, paths, ffmpeg helpers
selftest.py       End-to-end self-test (synthetic chat + video)
static/           Web UI (HTML/CSS/JS, local fonts)
extension/        Brave extension — sends a stream URL to the app
docs/screenshots/ README screenshots
```

## Self-test

```powershell
.\.venv\Scripts\python.exe selftest.py
```

It simulates five quiet minutes and a chat spike, verifies recorder restarts and file preservation, generates a labelled 60-second test stream, transcribes it, exports through the HTTP API, and checks the media, markers, captions and original checksum. Test files stay in `.work\selftest\`.

## Privacy & responsible use

- Everything runs locally. No stream, chat log, clip or transcript leaves your machine.
- The app never touches your browser cookies. If YouTube rate-limits a stream (bot-check / 429), you may place your own `cookies.txt` in the project folder — it is used only by yt-dlp on your machine and is ignored by git. **Never commit it.**
- Only record streams you have the right to record, and respect each creator's and platform's rules before reposting clips.

## Built with

Built with [Codex](https://openai.com/codex/) (gpt-6.1-sol) under my direction, then tested and fixed by hand on real streams — muted-audio fix, YouTube bot-check handling, and audio-sync correction. Tested live on 20 Nov 2026; live recording should still be re-verified for each new stream, since YouTube's bot-checks and stream formats change.

## License

MIT — see [LICENSE](LICENSE).
