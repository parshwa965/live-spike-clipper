# WhatDaClip Live v2

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

Python 3.11+ standard-library HTTP server, offline HTML/CSS/JavaScript, ffmpeg and yt-dlp. Local yt-chat-downloader and Whisper workers supply chat and speech analysis.

## Users

Parshwa captures livestream reactions for the WhatDaClip!! channel on a Windows laptop. The live interface prioritizes quick manual clipping, as confirmed in chat.

## Product Purpose

Record YouTube livestreams, save chat spikes and manual moments, retain source clips, and export captioned vertical videos for YouTube Shorts and Instagram Reels.

## Operating Context

Windows, Intel i5-12500H, 24 GB RAM, RTX 3050 with 4 GB VRAM. The app runs locally on port 8000 and opens in Brave. Video storage belongs on the D: drive under WhatDaClip. Clips contain the streamer's facecam and original audio.

## Capabilities and Constraints

- Recording uses yt-dlp URL resolution and ffmpeg stream copying.
- Original recordings and clips are preserved. Restarted recordings receive new filenames.
- Chat windows last 10 seconds. Spikes require at least 50 messages and 1.5 times the preceding five-minute median. Auto-clips have a 90-second cooldown.
- Clip windows cover 20 seconds before and 40 seconds after a moment. Audio-delay controls range from -1 to +1 seconds and default to +0.5 seconds.
- The editor shares the app and includes an inbox, preview, local transcription, a JSON edit plan, and export progress.
- Exports are 1080 by 1920 at 60 fps, with the complete landscape frame, blurred background, hook text, word-pop captions, and reaction motion that preserves the facecam.
- The server uses Python's standard library. Processing stays local. Tool failures include an exact recovery command.
- The optional Brave extension sends the active YouTube stream URL to the app.

## Brand Commitments

The app is named WhatDaClip Live v2. The channel is WhatDaClip!!.

## Evidence on Hand

The attached ASTRA-PROMPT-Rebuild-Clipper-Editor.md specifies the build. Python, ffmpeg, ffprobe, yt-dlp, Brave, and yt-chat-downloader are installed. Local Whisper is pending installation. Validation will use labelled synthetic chat and a generated test video.

## Open Decisions

The interface's visual treatment is delegated for this build. Live verification awaits a stream URL. A concrete FableCut schema was not supplied, so timeline interoperability will be documented with the generated schema.
