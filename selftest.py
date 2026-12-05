"""Requested fake-chat, preservation, HTTP, transcription, and 60s reel tests."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from app import handler_for
from clipper import Clipper, SpikeDetector, normalize_youtube_url
from editor import Editor, energy_windows
from media import APP_DIR, HIDDEN_PROCESS, file_stamp, media_id, probe, run, utc_now, write_json


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def check_chat() -> dict:
    detector = SpikeDetector()
    quiet = [detector.add(30) for _ in range(30)]
    assert not any(item["strength"] for item in quiet)
    assert detector.add(49)["strength"] is None
    medium = detector.add(50)
    strong = detector.add(70)
    assert medium["strength"] == "medium"
    assert strong["strength"] == "strong"
    zero = SpikeDetector()
    for _ in range(30):
        zero.add(0)
    assert zero.add(50)["strength"] == "strong"
    assert normalize_youtube_url("youtube.com/@TypicalGamer/live").endswith("/@TypicalGamer/live")
    assert normalize_youtube_url("https://youtube.com/live/abcdefghijk") == "https://www.youtube.com/live/abcdefghijk"
    assert normalize_youtube_url("https://youtu.be/abcdefghijk") == "https://www.youtube.com/watch?v=abcdefghijk"
    try:
        normalize_youtube_url("https://example.com/live")
        raise AssertionError("A non-YouTube URL was accepted.")
    except ValueError:
        pass
    return {"quiet_seconds_simulated": 300, "quiet_messages_per_10s": 30, "medium": medium, "strong": strong}


def check_recorder_formats() -> dict:
    service = Clipper.__new__(Clipper)
    stopped = threading.Event()
    url = "https://www.youtube.com/live/abcdefghijk"
    formats = [
        {"format_id": "audio-low", "url": "https://example.invalid/audio-low", "vcodec": "none", "acodec": "unknown"},
        {"format_id": "video-low", "url": "https://example.invalid/video-low", "vcodec": "avc1", "acodec": "none"},
        {"format_id": "audio-high", "url": "https://example.invalid/audio-high", "vcodec": "none", "acodec": None},
        {"format_id": "video-high", "url": "https://example.invalid/video-high", "vcodec": "vp9", "acodec": "none"},
    ]
    info = {"formats": formats, "is_live": True}
    output = "https://example.invalid/video\nhttps://example.invalid/audio\n"
    with patch.object(service, "_yt_command", return_value=["yt-dlp"]):
        with patch("clipper.run", return_value=json.dumps({"is_live": True}) + "\n" + json.dumps(formats)) as resolver:
            assert service._stream_info(url, stopped) == info
            command = resolver.call_args.args[0]
            assert "-f" not in command and "--ignore-no-formats-error" in command
            assert "--no-check-formats" in command and command.count("--print") == 2
            assert command[command.index("-S") + 1] == "res,fps,br"
        with patch("clipper.run", return_value=output) as resolver:
            assert len(service._stream_urls(url, info, stopped)) == 2
            command = resolver.call_args.args[0]
            assert command[command.index("-f") + 1] == "video-high+audio-high/bestvideo+bestaudio/best"
        with patch("clipper.run", return_value=output) as resolver:
            service._stream_urls(url, {"formats": formats[:-1] + [dict(formats[-1], acodec="mp4a")]}, stopped)
            command = resolver.call_args.args[0]
            assert command[command.index("-f") + 1] == "video-high+audio-high/bestvideo+bestaudio/best"
        combined = {"formats": [dict(formats[-1], acodec="opus")]}
        with patch("clipper.run", return_value=output) as resolver:
            service._stream_urls(url, combined, stopped)
            command = resolver.call_args.args[0]
            assert command[command.index("-f") + 1] == "video-high/bestvideo+bestaudio/best"
        with patch("clipper.run", return_value=output) as resolver:
            service._stream_urls(url, {"formats": []}, stopped)
            command = resolver.call_args.args[0]
            assert command[command.index("-f") + 1] == "bestvideo+bestaudio/best"
        with patch("clipper.run", side_effect=[RuntimeError("Requested format is not available"), output]) as resolver:
            assert len(service._stream_urls(url, info, stopped)) == 2
            command = resolver.call_args.args[0]
            assert resolver.call_count == 2 and command[command.index("-f") + 1] == "bestvideo+bestaudio/best"
        with patch("clipper.run", side_effect=RuntimeError("Access denied")) as resolver:
            try:
                service._stream_urls(url, info, stopped)
            except RuntimeError as error:
                assert str(error) == "Access denied" and resolver.call_count == 1
            else:
                raise AssertionError("An unrelated resolver error was swallowed.")
    return {"highest_available": True, "unknown_audio_codec": True, "null_audio_codec": True, "combined_format": True,
            "empty_inventory_fallback": True, "missing_format_fallback": True}


def check_preservation(root: Path) -> dict:
    service = Clipper(root)
    folder = service.clips_root / "Preservation_Test"
    folder.mkdir(parents=True, exist_ok=True)
    original = folder / "live-yt.ts"
    original.write_bytes(b"PRESERVED OLD RECORDING")
    original_digest = digest(original)
    info = {"id": "abcdefghijk", "uploader": "Preservation_Test", "is_live": True,
            "formats": [{"format_id": "available", "url": "https://example.invalid/video", "vcodec": "avc1", "acodec": "none"},
                        {"format_id": "audio", "url": "https://example.invalid/audio", "vcodec": "none", "acodec": None}]}
    service.state["active"] = True
    fake_stop = SimpleNamespace(is_set=lambda: False, wait=lambda seconds: False)
    calls = []
    resolver_calls = []

    def fake_run(command, **kwargs):
        resolver_calls.append(command)
        if "--print" in command:
            return json.dumps(info) + "\n" + json.dumps(info["formats"])
        if len(resolver_calls) == 2:
            raise RuntimeError("Requested format is not available")
        return "https://example.invalid/video\nhttps://example.invalid/audio\n"

    def fake_process(command, **kwargs):
        calls.append((command, kwargs))
        destination = Path(command[-1])
        with destination.open("xb") as handle:
            handle.write(b"FAKE RECORDING PART")
        return SimpleNamespace(stdout=iter([]), poll=lambda: 1, wait=lambda **kwargs: 1)

    try:
        with patch("clipper.run", side_effect=fake_run), patch("clipper.probe", return_value={"duration": 60}), \
             patch("clipper.subprocess.Popen", side_effect=fake_process), patch("threading.Thread.start", return_value=None):
            service._record_loop("https://www.youtube.com/watch?v=abcdefghijk", fake_stop)
        moment = service.manual_clip()
        document = service.documents[folder]
        preserved = next(folder.glob("live-yt-*-preserved.ts"))
        assert digest(preserved) == original_digest
        assert len(document["recordings"]) == 11
        assert sum("--print" in command for command in resolver_calls) == 11
        assert resolver_calls[2][resolver_calls[2].index("-f") + 1] == "bestvideo+bestaudio/best"
        assert len({item["file"] for item in document["recordings"]}) == 11
        assert service.state["restart_count"] == 10
        assert any(item["id"] == moment["id"] for item in document["moments"])
        assert all(kwargs["stdin"] == subprocess.DEVNULL for _, kwargs in calls)
        assert all("+genpts" in command and "make_zero" in command and "copy" in command for command, _ in calls)
        assert all(command.count("-i") == 2 and "0:v" in command and "1:a" in command and "-an" not in command for command, _ in calls)
        assert "--cookies-from-browser" not in service._yt_command()
        service.detector = SpikeDetector()
        for _ in range(30):
            service._on_window(30, [])
        service._on_window(70, [])
        service._on_window(60, [])
        spikes = [item for item in document["moments"] if item["kind"] != "manual"]
        assert spikes[-1]["cut_status"] == "cooldown"
        assert spikes[-2]["cut_status"] == "pending"
        return {"recording_parts": 11, "restart_count": 10, "original_preserved": True, "failure_moment_saved": True, "cooldown_spike_saved": True, "stdin_detached": True, "separate_audio_mapped": True, "missing_format_recovered": True, "formats_refreshed": True}
    finally:
        service.close()


def check_cut_queue(root: Path) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    import tempfile

    with patch.object(Clipper, "_cut_loop", return_value=None), patch.object(Clipper, "_index_loop", return_value=None):
        service = Clipper(root)
    service._begin_session({"id": "abcdefghijk", "uploader": "Queue_Test"}, "https://www.youtube.com/live/abcdefghijk")
    folder = service.current_folder
    source = folder / "live-yt.ts"
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=30:d=8",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=8",
        "-t", "8", "-c:v", "libx264", "-preset", "ultrafast", "-g", "30",
        "-c:a", "aac", "-ac", "2", "-f", "mpegts", str(source),
    ])
    source_digest = digest(source)
    service.documents[folder]["recordings"].append({
        "session_id": service.session["id"], "file": source.name, "start": 0, "duration": 8,
    })
    moment = {"id": uuid4().hex, "session_id": service.session["id"], "kind": "manual",
              "window_start": 0, "window_end": 6, "landscape_mode": "synced", "audio_delay": 2,
              "at": utc_now()}
    legacy = service.work_root / ("cut-" + moment["id"])
    legacy.mkdir()
    locked = legacy / "copied.mp4"
    locked.write_bytes(b"OLD WORK FILE MUST REMAIN UNTOUCHED")
    folders = []
    first_started = threading.Event()
    release_first = threading.Event()
    second_requested = threading.Event()
    second_started = threading.Event()
    counts = {"active": 0, "maximum": 0, "entered": 0}
    counter_lock = threading.Lock()
    original_cut = service._cut_moment
    original_mkdtemp = tempfile.mkdtemp

    def make_work(*args, **kwargs):
        path = original_mkdtemp(*args, **kwargs)
        folders.append(Path(path))
        return path

    def observed_cut(target, saved):
        with counter_lock:
            counts["entered"] += 1
            counts["active"] += 1
            counts["maximum"] = max(counts["maximum"], counts["active"])
            first = counts["entered"] == 1
        try:
            if first:
                first_started.set()
                assert release_first.wait(5), "The first cut was never released."
            else:
                second_started.set()
            return original_cut(target, saved)
        finally:
            with counter_lock:
                counts["active"] -= 1

    def second_request():
        second_requested.set()
        return service.cut_moment(folder, dict(moment))

    try:
        with locked.open("rb") as old_file, patch.object(service, "_cut_moment", side_effect=observed_cut), \
             patch("clipper.tempfile.mkdtemp", side_effect=make_work), ThreadPoolExecutor(max_workers=2) as callers:
            first = callers.submit(service.cut_moment, folder, dict(moment))
            assert first_started.wait(5)
            second = callers.submit(second_request)
            try:
                assert second_requested.wait(5)
                assert not second_started.wait(0.2), "Two cuts ran in parallel."
            finally:
                release_first.set()
            clips = [first.result(timeout=30), second.result(timeout=30)]
            assert old_file.read() == b"OLD WORK FILE MUST REMAIN UNTOUCHED"
        assert counts["maximum"] == 1 and counts["entered"] == 2, counts
        assert len(folders) == 2 and len(set(folders)) == 2
        assert all(path.parent == service.work_root and not path.exists() for path in folders)
        assert len({clip["relative_path"] for clip in clips}) == 2
        assert all(probe(service.root / clip["relative_path"])["has_audio"] for clip in clips)
        assert digest(source) == source_digest and locked.is_file()
        queued = dict(moment, cut_status="pending")
        service.documents[folder]["moments"] = [queued, queued]
        ticks = iter([False, True])
        closing = SimpleNamespace(wait=lambda seconds: next(ticks), is_set=lambda: False)
        with patch.object(service, "closing", closing), patch.object(service, "_moment_ready", return_value=True), \
             patch.object(service, "cut_moment", return_value=clips[0]) as queued_cut:
            service._cut_loop()
        assert queued_cut.call_count == 1 and queued["cut_status"] == "done"
        return {"concurrent_requests": 2, "maximum_active_cuts": counts["maximum"],
                "unique_work_folders": len(folders), "work_cleaned": True, "locked_old_work_untouched": True,
                "stale_queue_entry_skipped": True, "audio_preserved": True, "source_preserved": True}
    finally:
        release_first.set()
        service.close()


def check_manual_sync(root: Path) -> dict:
    from array import array

    with patch.object(Clipper, "_cut_loop", return_value=None), patch.object(Clipper, "_index_loop", return_value=None):
        service = Clipper(root)
    service._begin_session({"id": "abcdefghijk", "uploader": "Sync_Test"}, "https://www.youtube.com/live/abcdefghijk")
    folder = service.current_folder
    source = folder / "live-yt.ts"
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=30:d=64",
        "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=64",
        "-t", "64", "-vf", "drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='between(t,4.5,4.7)'",
        "-af", r"volume=if(between(t\,2\,2.2)\,1\,0):eval=frame",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-f", "mpegts", str(source),
    ])
    service.documents[folder]["recordings"].append({
        "session_id": service.session["id"], "file": source.name, "start": 0, "duration": 64,
    })
    service.part = {"start": 0, "duration": 20}
    service.state["active"] = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(service, SimpleNamespace(), 1))
    port = server.server_address[1]
    server.RequestHandlerClass = handler_for(service, SimpleNamespace(), port)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    opener = build_opener(ProxyHandler({}))

    def request(route, body):
        with opener.open(Request(f"http://127.0.0.1:{port}" + route, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}), timeout=30) as response:
            return json.load(response)

    def measure(path):
        streams = json.loads(run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)]))["streams"]
        audio_stream = next(stream for stream in streams if stream["codec_type"] == "audio")
        pcm = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
                              "-map", "0:a:0", "-ac", "1", "-ar", "48000", "-f", "f32le", "pipe:1"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **HIDDEN_PROCESS)
        assert pcm.returncode == 0, pcm.stderr.decode(errors="replace")
        samples = array("f")
        samples.frombytes(pcm.stdout)
        audio_onset = next(index for index, sample in enumerate(samples) if abs(sample) > 0.04) / 48000
        audio_onset += float(audio_stream.get("start_time") or 0)
        frames = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
                                 "-map", "0:v:0", "-vf", "scale=1:1,format=gray", "-fps_mode", "passthrough",
                                 "-f", "rawvideo", "pipe:1"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, **HIDDEN_PROCESS)
        assert frames.returncode == 0, frames.stderr.decode(errors="replace")
        timestamps = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
                                     "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", str(path)]))["frames"]
        assert len(frames.stdout) == len(timestamps)
        flash = next(index for index, brightness in enumerate(frames.stdout) if brightness > 200)
        video_onset = float(timestamps[flash]["best_effort_timestamp_time"])
        return {"audio_onset": round(audio_onset, 5), "video_onset": round(video_onset, 5),
                "audio_codec": audio_stream["codec_name"], "channels": audio_stream["channels"]}

    try:
        delayed = request("/api/clip", {"audio_delay": 2.5, "landscape_mode": "synced"})["moment"]
        assert delayed["kind"] == "manual" and delayed["audio_delay"] == 2.5 and delayed["landscape_mode"] == "synced"
        assert service.settings["audio_delay"] == 2.5
        request("/api/settings", {"audio_delay": 0, "landscape_mode": "synced"})
        baseline = request("/api/clip", {})["moment"]
        assert baseline["audio_delay"] == 0 and delayed["audio_delay"] == 2.5
        for invalid in (-1.05, 2.55):
            try:
                request("/api/settings", {"audio_delay": invalid})
            except HTTPError as error:
                assert error.code == 400
            else:
                raise AssertionError("An out-of-range delay was accepted.")
        clips = []
        for moment in (baseline, delayed):
            metadata = service.cut_moment(folder, moment)
            assert metadata["has_audio"] and metadata["audio_delay_applied"] == moment["audio_delay"]
            path = service.root / metadata["relative_path"]
            clips.append({"path": str(path), "delay": moment["audio_delay"], **measure(path)})
        shift = clips[1]["audio_onset"] - clips[0]["audio_onset"]
        assert abs(shift - 2.5) < 0.04, clips
        assert abs(clips[1]["video_onset"] - clips[0]["video_onset"]) < 0.04, clips
        assert abs(clips[1]["video_onset"] - clips[1]["audio_onset"]) < 0.1, clips
        assert abs(clips[0]["video_onset"] - clips[0]["audio_onset"] - 2.5) < 0.1, clips
        return {"clips": clips, "measured_audio_shift": round(shift, 5),
                "manual_settings_snapshot": True, "out_of_range_rejected": True}
    finally:
        server.shutdown()
        server.server_close()
        service.close()


def make_test_clip(path: Path, work: Path, audio_source: Path | None = None) -> None:
    speech = work / "speech.wav"
    if audio_source:
        if not audio_source.is_file():
            raise FileNotFoundError("The local test audio source does not exist.")
        run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
            "-i", str(audio_source), "-t", "60", "-vn", "-ac", "1", "-ar", "48000",
            "-c:a", "pcm_s16le", str(speech),
        ])
        audio_input = ["-i", str(speech)]
    elif os.name == "nt":
        script = work / "make-speech.ps1"
        text = ("Wait, there are twenty left. Hide behind the wall. No way, that was close. "
                "Watch the corner. Here we go. Run now. That was an amazing reaction. ") * 10
        speech_path = str(speech).replace("'", "''")
        script.write_text(
            "Add-Type -AssemblyName System.Speech\n"
            "$testSpeech = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
            "$testSpeech.Rate = 2\n"
            f"$testSpeech.SetOutputToWaveFile('{speech_path}')\n"
            f"$testSpeech.Speak('{text}')\n"
            "$testSpeech.Dispose()\n", encoding="utf-8-sig",
        )
        powershell = Path(os.environ["WINDIR"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        run([
            str(powershell), "-NoProfile", "-NonInteractive", "-Command",
            script.read_text(encoding="utf-8-sig"),
        ], timeout=180)
        if not speech.is_file():
            raise RuntimeError("Windows speech synthesis is unavailable. Run selftest.py --audio-source followed by a local video or audio path.")
        audio_input = ["-i", str(speech)]
    else:
        audio_input = ["-f", "lavfi", "-i", "sine=frequency=400:sample_rate=48000:duration=60"]
    path.parent.mkdir(parents=True, exist_ok=True)
    filters = (
        "drawbox=x=20:y=20:w=180:h=140:color=0x25d369:t=fill,"
        "drawbox=x=20:y=560:w=180:h=140:color=0xf04d42:t=fill,"
        "drawtext=font=Arial:text='TOP FACE CAM':x=30:y=32:fontsize=17:fontcolor=black,"
        "drawtext=font=Arial:text='BOTTOM FACE CAM':x=30:y=572:fontsize=16:fontcolor=black,"
        "drawtext=font=Arial:text='SYNTHETIC TEST STREAM':x=410:y=340:fontsize=34:fontcolor=white:box=1:boxcolor=black"
    )
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
        *audio_input, "-t", "60", "-vf", filters, "-af", "apad,atrim=duration=60",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-threads", "4",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", str(path),
    ], timeout=240)


def binary_frame(path: Path, second: float) -> bytes:
    result = subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", str(second), "-i", str(path), "-frames:v", "1",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **HIDDEN_PROCESS)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace"))
    assert len(result.stdout) == 1080 * 1920 * 3
    return result.stdout


def pixel(frame: bytes, x: int, y: int) -> list[int]:
    offset = (y * 1080 + x) * 3
    return list(frame[offset:offset + 3])


def inspect_render(path: Path, plan: dict, work: Path) -> dict:
    settings = plan["whatdaclip"]
    peak_time = settings["reaction_start"] + 1.5
    frame = binary_frame(path, peak_time)
    width = int(settings["base_width"] * 1.15 / 2) * 2
    height = round(width * 720 / 1280 / 2) * 2
    left, top = (1080 - width) / 2, (1920 - height) / 2
    green = pixel(frame, round(left + 110 * width / 1280), round(top + 100 * height / 720))
    red = pixel(frame, round(left + 110 * width / 1280), round(top + 640 * height / 720))
    assert green[1] > 160 and green[0] < 90, f"Top-left marker is obscured: {green}"
    assert red[0] > 160 and red[1] < 120, f"Bottom-left marker is obscured: {red}"
    first = settings["caption_groups"][0][0]
    caption_time = min(first["start"] + 0.08, (first["start"] + first["end"]) / 2)
    caption_frame = binary_frame(path, caption_time)
    white_pixels = 0
    for y in range(1420, 1660):
        for x in range(90, 990):
            offset = (y * 1080 + x) * 3
            if min(caption_frame[offset:offset + 3]) > 235:
                white_pixels += 1
    assert white_pixels > 100, f"Caption region contains only {white_pixels} bright text pixels."
    png = work / "caption-frame.png"
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-ss", str(caption_time), "-i", str(path), "-frames:v", "1", str(png),
    ])
    return {"top_left_facecam_marker": True, "bottom_left_facecam_marker": True, "captions_burned_in": True, "caption_white_pixels": white_pixels, "peak_frame_second": peak_time, "caption_frame": str(png)}


def execute(work_dir: Path, render_only: bool, audio_source: Path | None = None) -> dict:
    work = work_dir / ("run-" + file_stamp() + "-" + uuid4().hex[:8])
    work.mkdir(parents=True, exist_ok=False)
    report = {"created_at": utc_now(), "render_only": render_only, "work_dir": str(work)}
    print("Testing chat thresholds and recorder preservation.", flush=True)
    report["chat"] = check_chat()
    report["recorder_formats"] = check_recorder_formats()
    report["preservation"] = check_preservation(work / "preservation")
    report["cut_queue"] = check_cut_queue(work / "cut-queue")
    report["manual_sync"] = check_manual_sync(work / "manual-sync")
    source = work / "data/CLIPS/Synthetic_Test/manual/synthetic-test-60s.mp4"
    print("Generating a 60-second source with speech and two facecam markers.", flush=True)
    make_test_clip(source, work, audio_source)
    report["test_audio"] = str(audio_source) if audio_source else "Windows speech synthesis"
    source_digest = digest(source)
    report["input"] = probe(source)
    assert abs(report["input"]["duration"] - 60) < 0.1
    service = Clipper(work / "data")
    editor = Editor(service)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(service, editor, 1))
    port = server.server_address[1]
    server.RequestHandlerClass = handler_for(service, editor, port)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    opener = build_opener(ProxyHandler({}))
    url = f"http://127.0.0.1:{port}"

    def request(route: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        result = opener.open(Request(url + route, data=data, headers={"Content-Type": "application/json"}), timeout=120)
        with result:
            return json.load(result)

    def wait_job(identifier: str) -> dict:
        deadline = time.monotonic() + 900
        previous = ""
        while time.monotonic() < deadline:
            jobs = request("/api/state")["editor"]["jobs"]
            job = next(item for item in jobs if item["id"] == identifier)
            status = job["status"] + " " + str(round(job["progress"] / 10) * 10)
            if status != previous:
                print(job["kind"] + " " + status + "% · " + job["message"], flush=True)
                previous = status
            if job["status"] == "failed":
                raise RuntimeError(job["error"])
            if job["status"] == "done":
                return job["result"]
            time.sleep(0.3)
        raise RuntimeError("The local job did not finish within 15 minutes.")

    try:
        identifier = media_id(source, service.root)
        assert request("/api/state")["app"] == "WhatDaClip Live v2"
        for route, body in [("/api/start", {"url": "https://example.com"}), ("/api/clip", {})]:
            try:
                request(route, body)
                raise AssertionError("An invalid operation was accepted.")
            except HTTPError as error:
                assert error.code == 400
        with source.open("rb") as original:
            prefix = original.read(10)
        with opener.open(Request(url + "/media/" + identifier, headers={"Range": "bytes=0-9"})) as response:
            assert response.status == 206 and response.read() == prefix
        if render_only:
            print("RENDER ONLY: using labelled synthetic caption timings; Whisper transcription is untested.", flush=True)
            wav = work / "fixture-audio.wav"
            run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n", "-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
            phrase = "WAIT THERE ARE TWENTY LEFT HIDE BEHIND THE WALL NO WAY THAT WAS CLOSE".split()
            words = [{"text": phrase[index % len(phrase)], "start": round(0.25 + index * 0.45, 3), "end": round(0.62 + index * 0.45, 3)} for index in range(120)]
            analysis = {
                "clip_id": identifier, "engine": "synthetic timing fixture", "language": "en",
                "words": words, "energy": energy_windows(wav), "segment": {"start": 0, "duration": 60},
                "hook": "TWENTY LEFT!", "fingerprint": [source.stat().st_size, source.stat().st_mtime_ns],
            }
            write_json(editor._analysis_path(identifier), analysis)
        else:
            print("Transcribing the test speech through the normal Analyse API.", flush=True)
            wait_job(request("/api/analyse", {"clip_id": identifier})["job_id"])
        analysis = request("/api/analysis?id=" + identifier)["analysis"]
        report["transcription"] = {"tested": not render_only, "engine": analysis["engine"], "language": analysis["language"], "word_count": len(analysis["words"])}
        options = {"start": 0, "duration": 60, "hook": "TWENTY LEFT!", "audio_delay": 0.5, "motion": True}
        plan = request("/api/plan", {"clip_id": identifier, "options": options})["plan"]
        assert plan["fps"] == 60 and plan["width"] == 1080 and plan["height"] == 1920
        assert all(item["props"].get("volume") == 0 for item in plan["clips"] if item["kind"] == "video")
        assert all(isinstance(pair, list) and len(pair) == 2 for item in plan["clips"] if item["kind"] == "text" for pair in item["props"].get("wordTimes", []))
        print("Exporting the 60-second reel through the normal Export API.", flush=True)
        exported = wait_job(request("/api/export", {"clip_id": identifier, "options": options})["job_id"])
        output = Path(exported["path"])
        report["output"] = probe(output)
        assert report["output"]["width"] == 1080 and report["output"]["height"] == 1920
        assert report["output"]["fps"] == 60 and abs(report["output"]["duration"] - 60) <= 0.1
        report["visual"] = inspect_render(output, plan, work)
        report["source_checksum_unchanged"] = digest(source) == source_digest
        assert report["source_checksum_unchanged"]
        report["output_file"] = str(output)
        report["timeline_file"] = exported["plan_path"]
        report["data_dir"] = str(service.root)
        report["run_command"] = "start.bat"
        report["live_stream_tested"] = False
        report["fablecut_schema_checked"] = True
        report["fablecut_import_tested"] = False
        report["passed"] = True
        write_json(work / "self-test-report.json", report)
        write_json(work_dir / "latest-report.json", report)
        print(json.dumps(report, indent=2), flush=True)
        return report
    finally:
        server.shutdown()
        server.server_close()
        service.close()
        editor.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path, default=APP_DIR / ".work/selftest")
    parser.add_argument("--render-only", action="store_true")
    parser.add_argument("--audio-source", type=Path, help="Use a local speech clip for the synthetic test video.")
    args = parser.parse_args()
    execute(args.work_dir.resolve(), args.render_only, args.audio_source)
