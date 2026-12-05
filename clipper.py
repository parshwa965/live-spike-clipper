"""YouTube recording, independent chat monitoring, and preserved moment cuts."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import copy
import importlib.util
import json
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from media import (
    APP_DIR, HIDDEN_PROCESS, VIDEO_EXTENSIONS, audio_filter, commit_new_file, file_stamp, media_id,
    probe, read_json, require_tools, resolve_media, run, safe_work_cleanup,
    slug, unique_path, utc_now, write_json,
)


YOUTUBE_FORMAT = "bestvideo+bestaudio/best"
CATEGORIES = ("manual", "medium", "strong")


def normalize_youtube_url(value: str) -> str:
    value = value.strip()
    if not value.startswith(("https://", "http://")):
        value = "https://" + value
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        raise ValueError("Paste a YouTube watch URL, /live/ URL, or @handle/live URL.")
    if host == "youtu.be" and re.fullmatch(r"/[\w-]{11}/?", parsed.path):
        return "https://www.youtube.com/watch?v=" + parsed.path.strip("/")
    if host not in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        raise ValueError("Paste a YouTube live URL.")
    video = parse_qs(parsed.query).get("v", [""])[0]
    if parsed.path == "/watch" and re.fullmatch(r"[\w-]{11}", video):
        return "https://www.youtube.com/watch?v=" + video
    if re.fullmatch(r"/live/[\w-]{11}/?", parsed.path):
        return "https://www.youtube.com" + parsed.path.rstrip("/")
    if re.fullmatch(r"/@[^/?#\s]+/live/?", parsed.path):
        return "https://www.youtube.com" + parsed.path.rstrip("/")
    raise ValueError("Use a watch URL, /live/VIDEO_ID, or @handle/live.")


class SpikeDetector:
    """Compare each 10-second count against the preceding 30 windows."""

    def __init__(self) -> None:
        self.history = deque(maxlen=30)

    def add(self, count: int) -> dict:
        count = max(0, int(count))
        ready = len(self.history) == 30
        baseline = float(statistics.median(self.history)) if self.history else 0.0
        ratio = count / max(1.0, baseline)
        spike = ready and count >= 50 and count >= baseline * 1.5
        result = {
            "count": count, "baseline": baseline, "ratio": round(ratio, 3),
            "warmup_remaining": max(0, 29 - len(self.history)),
            "strength": ("strong" if ratio >= 2 else "medium") if spike else None,
        }
        self.history.append(count)
        return result


def find_object(value: object, key: str) -> dict | None:
    if isinstance(value, dict):
        if key in value and isinstance(value[key], dict):
            return value[key]
        for child in value.values():
            found = find_object(child, key)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = find_object(child, key)
            if found is not None:
                return found
    return None


class ChatReader:
    """Use yt-chat-downloader's parser with the active-live endpoint."""

    def __init__(self, video_id: str, stopped: threading.Event, on_message, on_status):
        self.video_id = video_id
        self.stopped = stopped
        self.on_message = on_message
        self.on_status = on_status
        self.seen = set()
        self.recent_ids = deque()

    def run(self) -> None:
        from yt_chat_downloader import YouTubeChatDownloader

        downloader = YouTubeChatDownloader()
        try:
            while not self.stopped.is_set():
                try:
                    html = downloader.fetch_html(f"https://www.youtube.com/watch?v={self.video_id}")
                    key, version, initial = downloader.extract_innertube_params(html)
                    renderer = find_object(initial, "liveChatRenderer")
                    continuation = downloader.find_continuation(renderer) if renderer else None
                    if not key or not continuation:
                        raise RuntimeError("Live chat is disabled or YouTube did not supply a chat continuation.")
                    self.on_status("connected", "")
                    while continuation and not self.stopped.is_set():
                        data = downloader.get_live_chat_data(key, version, continuation, is_live=True, retries=1)
                        messages, _ = downloader.parse_live_chat_messages(data)
                        for message in messages:
                            identifier = message.get("message_id")
                            if not identifier:
                                identifier = json.dumps([
                                    message.get("user_id"), message.get("datetime"), message.get("comment"),
                                ], ensure_ascii=False)
                            if identifier in self.seen:
                                continue
                            self.seen.add(identifier)
                            self.recent_ids.append(identifier)
                            if len(self.recent_ids) > 20000:
                                self.seen.discard(self.recent_ids.popleft())
                            self.on_message(message)
                        continuation = downloader.extract_next_continuation(data)
                        if self.stopped.wait(1):
                            return
                except Exception as error:
                    self.on_status("retrying", str(error)[:500])
                if self.stopped.wait(10):
                    return
        finally:
            downloader.session.close()


class Clipper:
    def __init__(self, data_dir: Path) -> None:
        self.root = data_dir.resolve()
        self.clips_root = self.root / "CLIPS"
        self.exports_root = self.root / "exports"
        self.work_root = self.root / ".work"
        for directory in (self.clips_root, self.exports_root, self.work_root):
            directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.cut_lock = threading.Lock()
        self.closing = threading.Event()
        self.stopped = threading.Event()
        self.documents = {}
        self.process = None
        self.record_thread = None
        self.current_folder = None
        self.session = None
        self.part = None
        self.detector = SpikeDetector()
        self.chat_messages = deque(maxlen=100)
        self.pending_chat_count = 0
        self.pending_chat_sample = []
        self.last_auto_epoch = float("-inf")
        self.clip_index = {}
        self.indexing = True
        self.settings = {"audio_delay": 0.5, "landscape_mode": "source"}
        self.settings.update(read_json(self.root / "settings.json", {}) or {})
        self.state = {
            "status": "idle", "active": False, "url": "", "streamer": "",
            "error": "", "note": "", "recording_file": "", "recording_seconds": 0,
            "recording_size": 0, "restart_count": 0, "chat_status": "idle",
            "chat_error": "", "chat_count": 0, "last_spike": None, "chat_history": [],
            "warmup_remaining": 30,
        }
        self._recover()
        self.cutter_thread = threading.Thread(target=self._cut_loop, daemon=True, name="clip-cutter")
        self.index_thread = threading.Thread(target=self._index_loop, daemon=True, name="clip-inbox")
        self.cutter_thread.start()
        self.index_thread.start()

    def _load(self, folder: Path) -> dict:
        if folder in self.documents:
            return self.documents[folder]
        path = folder / "moments-yt-live.json"
        try:
            document = read_json(path, {}) or {}
        except (ValueError, OSError) as error:
            archived = unique_path(folder / f"moments-yt-live-damaged-{file_stamp()}.json")
            path.rename(archived)
            self.state["note"] = f"Preserved an unreadable journal as {archived.name}. {error}"
            document = {}
        if isinstance(document, list):
            document = {"moments": document}
        if not isinstance(document, dict):
            raise RuntimeError(f"Unsupported journal format in {path}.")
        for key in ("sessions", "recordings", "moments", "chat_windows", "clips"):
            document.setdefault(key, [])
        document.update({"version": 2, "streamer": folder.name})
        self.documents[folder] = document
        return document

    def _save(self, folder: Path) -> None:
        write_json(folder / "moments-yt-live.json", self._load(folder))

    def _recover(self) -> None:
        for path in self.clips_root.glob("*/moments-yt-live.json"):
            folder = path.parent
            document = self._load(folder)
            changed = False
            for recording in document["recordings"]:
                if recording.get("status") == "recording":
                    source = folder / recording["file"]
                    if source.exists():
                        try:
                            recording["duration"] = probe(source)["duration"]
                        except RuntimeError:
                            pass
                    recording.update({"status": "interrupted", "ended_at": utc_now()})
                    changed = True
            for session in document["sessions"]:
                if not session.get("ended_at"):
                    session["ended_at"] = utc_now()
                    changed = True
            for moment in document["moments"]:
                if moment.get("cut_status") == "cutting":
                    moment["cut_status"] = "pending"
                    changed = True
            if changed:
                self._save(folder)

    def configure(self, changes: dict) -> dict:
        delay = float(changes.get("audio_delay", self.settings["audio_delay"]))
        mode = changes.get("landscape_mode", self.settings["landscape_mode"])
        if not -1 <= delay <= 2.5 or mode not in {"source", "synced"}:
            raise ValueError("Choose an audio delay between -1 and +2.5 seconds and a valid cut mode.")
        with self.lock:
            self.settings = {"audio_delay": round(delay, 2), "landscape_mode": mode}
            write_json(self.root / "settings.json", self.settings)
            return copy.deepcopy(self.settings)

    def snapshot(self) -> dict:
        with self.lock:
            result = copy.deepcopy(self.state)
            result["settings"] = dict(self.settings)
            result["messages"] = list(self.chat_messages)[-24:]
            result["clips"] = self.list_clips()
            result["indexing"] = self.indexing
            result["data_dir"] = str(self.root)
            result["moments"] = [
                dict(moment, streamer=folder.name)
                for folder, document in self.documents.items()
                for moment in document["moments"] if moment.get("id")
            ][-100:]
            return result

    def start(self, url: str) -> None:
        url = normalize_youtube_url(url)
        require_tools("ffmpeg", "ffprobe", "yt-dlp", "yt-chat-downloader")
        with self.lock:
            if self.state["active"] or (self.record_thread and self.record_thread.is_alive()):
                raise ValueError("A stream is already active. Stop it before starting another.")
            self.stopped = threading.Event()
            self.current_folder = None
            self.session = None
            self.part = None
            self.detector = SpikeDetector()
            self.chat_messages.clear()
            self.pending_chat_count = 0
            self.pending_chat_sample = []
            self.last_auto_epoch = float("-inf")
            self.state.update({
                "status": "resolving", "active": True, "url": url, "error": "", "note": "",
                "streamer": "", "recording_seconds": 0, "recording_size": 0,
                "recording_file": "", "restart_count": 0, "last_spike": None,
                "chat_status": "connecting", "chat_error": "", "chat_count": 0,
                "chat_history": [], "warmup_remaining": 30,
            })
            self.record_thread = threading.Thread(
                target=self._record_loop, args=(url, self.stopped), daemon=True, name="live-recorder",
            )
            self.record_thread.start()

    def stop(self) -> None:
        with self.lock:
            self.stopped.set()
            process = self.process
            self.state["active"] = False
            self.state["status"] = "stopping" if process else "stopped"
            self.state["chat_status"] = "stopped"
        if process and process.poll() is None:
            process.terminate()
        if self.record_thread:
            self.record_thread.join(timeout=5)

    def close(self) -> None:
        self.stop()
        self.closing.set()
        self.cutter_thread.join(timeout=5)
        self.index_thread.join(timeout=2)

    def _yt_command(self) -> list[str]:
        executable = [sys.executable, "-m", "yt_dlp"] if importlib.util.find_spec("yt_dlp") else ["yt-dlp"]
        command = executable + [
            "--ignore-config", "--cache-dir", str(self.root / ".cache/yt-dlp"),
            "--no-playlist", "--no-warnings", "--socket-timeout", "20", "--retries", "2",
        ]
        if shutil.which("node"):
            command.extend(["--js-runtimes", "node"])
        cookies = APP_DIR / "cookies.txt"
        if cookies.is_file():
            command.extend(["--cookies", str(cookies)])
        return command

    def _stream_info(self, url: str, stopped: threading.Event) -> dict:
        # Full JSON can expand a long stream's fragment lists; only request recorder fields.
        lines = run(self._yt_command() + [
            "--skip-download", "--ignore-no-formats-error", "--no-check-formats",
            "--output-na-placeholder", "null", "-S", "res,fps,br",
            "--print", "%(.{id,title,uploader,uploader_id,channel,is_live,http_headers})j",
            "--print", "%(formats.:.{format_id,url,vcodec,acodec})j", url,
        ], timeout=90, cancelled=stopped).splitlines()
        info = json.loads(lines[0])
        info["formats"] = json.loads(lines[1]) or []
        return info

    def _stream_urls(self, url: str, info: dict, stopped: threading.Event) -> list[str]:
        # yt-dlp lists formats from worst to best using the requested quality sort.
        formats = list(reversed(info.get("formats") or []))
        video = next((item for item in formats if item.get("url")
                      and item.get("vcodec") not in (None, "none")), None)
        # YouTube audio-only HLS formats can omit the audio codec.
        audio = next((item for item in formats if item.get("url")
                      and item.get("vcodec") == "none"
                      and item.get("acodec") != "none"), None)
        selector = YOUTUBE_FORMAT
        if video:
            preferred = video["format_id"]
            if audio:
                preferred += "+" + audio["format_id"]
            selector = preferred + "/" + YOUTUBE_FORMAT
        try:
            return run(self._yt_command() + ["-g", "-f", selector, url],
                       timeout=90, cancelled=stopped).splitlines()
        except RuntimeError as error:
            if selector == YOUTUBE_FORMAT or "requested format is not available" not in str(error).lower():
                raise
            return run(self._yt_command() + ["-g", "-f", YOUTUBE_FORMAT, url],
                       timeout=90, cancelled=stopped).splitlines()

    def _begin_session(self, info: dict, url: str) -> None:
        name = slug(info.get("uploader") or info.get("channel") or info.get("uploader_id") or info["id"])
        folder = self.clips_root / name
        folder.mkdir(parents=True, exist_ok=True)
        for category in CATEGORIES:
            (folder / category).mkdir(exist_ok=True)
        with self.lock:
            self.current_folder = folder
            self.session = {
                "id": uuid4().hex, "url": url, "video_id": info["id"],
                "title": info.get("title", ""), "started_at": utc_now(),
                "started_epoch": time.time(), "ended_at": None,
            }
            self._load(folder)["sessions"].append(self.session)
            self.state["streamer"] = name
            self._save(folder)

    def _new_part(self, index: int) -> tuple[Path, dict]:
        with self.lock:
            folder = self.current_folder
            document = self._load(folder)
            if index == 0:
                path = folder / "live-yt.ts"
                if path.exists():
                    archived = unique_path(folder / f"live-yt-{file_stamp()}-preserved.ts")
                    path.rename(archived)
                    for recording in document["recordings"]:
                        if recording.get("file") == path.name:
                            recording["file"] = archived.name
                    self.state["note"] = f"Previous recording preserved as {archived.name}."
            else:
                path = unique_path(folder / f"live-yt-{file_stamp()}-part-{index + 1:02d}.ts")
            part = {
                "id": uuid4().hex, "session_id": self.session["id"], "file": path.name,
                "start": round(self._timeline_time(), 3),
                "duration": 0.0, "started_at": utc_now(), "ended_at": None,
                "status": "recording",
            }
            self.part = part
            document["recordings"].append(part)
            self.state.update({"recording_file": str(path), "recording_size": 0})
            self._save(folder)
            return path, part

    def _progress_reader(self, process, part: dict, stopped: threading.Event) -> None:
        for line in process.stdout:
            if stopped.is_set():
                return
            key, _, value = line.strip().partition("=")
            if key == "out_time_us":
                try:
                    seconds = max(0, int(value) / 1_000_000)
                except ValueError:
                    continue
                with self.lock:
                    part["duration"] = seconds
                    self.state["recording_seconds"] = round(part["start"] + seconds, 1)

    def _record_loop(self, url: str, stopped: threading.Event) -> None:
        try:
            info = self._stream_info(url, stopped)
            if stopped.is_set():
                return
            if not info.get("is_live"):
                raise RuntimeError("This URL is not an active YouTube livestream. Start when it is live.")
            self._begin_session(info, url)
            session_id = self.session["id"]
            reader = ChatReader(
                info["id"], stopped,
                lambda message: self._on_message(message, session_id),
                lambda status, error: self._chat_status(status, error, session_id),
            )
            threading.Thread(target=reader.run, daemon=True, name="youtube-chat").start()
            threading.Thread(target=self._chat_clock, args=(stopped, session_id), daemon=True, name="chat-clock").start()
            last_error = ""
            for index in range(11):
                if stopped.is_set():
                    break
                with self.lock:
                    self.state.update({"status": "resolving" if index == 0 else "reconnecting", "restart_count": index})
                try:
                    if index:
                        info = self._stream_info(url, stopped)
                    urls = self._stream_urls(url, info, stopped)
                    urls = [item.strip() for item in urls if item.startswith(("http://", "https://"))]
                    if not urls:
                        raise RuntimeError("yt-dlp did not return a playable stream URL.")
                    if stopped.is_set():
                        break
                    path, part = self._new_part(index)
                    log_path = unique_path(path.with_suffix(".ffmpeg.log"))
                    command = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-n"]
                    for stream_url in urls[:2]:
                        command.extend([
                            "-fflags", "+genpts", "-rw_timeout", "20000000",
                            "-thread_queue_size", "1024",
                            "-user_agent", (info.get("http_headers") or {}).get("User-Agent", "Mozilla/5.0"),
                            "-referer", "https://www.youtube.com/", "-i", stream_url,
                        ])
                    command.extend(["-map", "0:v", "-map", "1:a" if len(urls) > 1 else "0:a?"])
                    command.extend([
                        "-c", "copy", "-avoid_negative_ts", "make_zero", "-f", "mpegts",
                        "-progress", "pipe:1", "-nostats", str(path),
                    ])
                    with log_path.open("x", encoding="utf-8") as log:
                        process = subprocess.Popen(
                            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=log, text=True, encoding="utf-8", errors="replace",
                            **HIDDEN_PROCESS,
                        )
                        with self.lock:
                            self.process = process
                            self.state.update({"status": "recording", "error": ""})
                        progress_thread = threading.Thread(
                            target=self._progress_reader, args=(process, part, stopped), daemon=True,
                        )
                        progress_thread.start()
                        last_size = 0
                        last_growth = time.monotonic()
                        last_save = time.monotonic()
                        while process.poll() is None:
                            size = path.stat().st_size if path.exists() else 0
                            if size != last_size:
                                last_size = size
                                last_growth = time.monotonic()
                            with self.lock:
                                self.state["recording_size"] = size
                            if stopped.wait(0.5) or time.monotonic() - last_growth > 45:
                                process.terminate()
                                break
                            if time.monotonic() - last_save >= 10:
                                with self.lock:
                                    self._save(self.current_folder)
                                last_save = time.monotonic()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                        progress_thread.join(timeout=2)
                    if path.exists() and path.stat().st_size:
                        part["duration"] = probe(path)["duration"]
                    with self.lock:
                        part.update({"ended_at": utc_now(), "ended_epoch": time.time(), "status": "stopped" if stopped.is_set() else "dropped"})
                        self.part = None
                        self.process = None
                        self._save(self.current_folder)
                    last_error = log_path.read_text(encoding="utf-8", errors="replace")[-1500:].strip()
                    last_error = re.sub(r"https?://\S+", "[stream URL]", last_error)
                    if not last_error:
                        last_error = "The recorder ended or stopped receiving video."
                except Exception as error:
                    last_error = str(error)[-1500:]
                    active_process = self.process
                    if active_process and active_process.poll() is None:
                        active_process.terminate()
                        try:
                            active_process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            active_process.kill()
                            active_process.wait()
                    with self.lock:
                        if self.part:
                            self.part.update({"status": "dropped", "ended_at": utc_now(), "ended_epoch": time.time()})
                            self._save(self.current_folder)
                        self.part = None
                        self.process = None
                if stopped.is_set():
                    break
                with self.lock:
                    self.state.update({"status": "reconnecting", "error": last_error})
                if index < 10 and stopped.wait(min(15, 2 + index)):
                    break
            if not stopped.is_set():
                with self.lock:
                    self.state.update({
                        "status": "error",
                        "error": f"Recording stopped after 10 restart attempts. {last_error}",
                        "note": "Chat monitoring and moment saving remain active. Stop and Start to retry recording.",
                    })
        except Exception as error:
            with self.lock:
                self.state.update({"status": "error", "error": str(error)[-2000:]})
                if not self.session:
                    self.state["active"] = False
        finally:
            with self.lock:
                self.process = None
                self.part = None
                if stopped.is_set():
                    self.state.update({"status": "stopped", "active": False})
                if self.session:
                    self.session["ended_at"] = utc_now()
                    self._save(self.current_folder)

    def _chat_status(self, status: str, error: str, session_id: str) -> None:
        with self.lock:
            if self.session and self.session["id"] == session_id and not self.stopped.is_set():
                self.state.update({"chat_status": status, "chat_error": error})

    def _on_message(self, message: dict, session_id: str) -> None:
        with self.lock:
            if not self.session or self.session["id"] != session_id or self.stopped.is_set():
                return
            if message.get("datetime"):
                try:
                    timestamp = datetime.fromisoformat(message["datetime"]).timestamp()
                    if timestamp < self.session["started_epoch"]:
                        return
                except ValueError:
                    pass
            simple = {
                "author": message.get("user_display_name", ""),
                "text": message.get("comment", "")[:400], "at": utc_now(),
            }
            self.chat_messages.append(simple)
            self.pending_chat_count += 1
            self.pending_chat_sample.append(simple)
            self.pending_chat_sample = self.pending_chat_sample[-20:]

    def _timeline_time(self) -> float:
        if self.part:
            return self.part["start"] + self.part["duration"]
        recordings = [
            item for item in self._load(self.current_folder)["recordings"]
            if item.get("session_id") == self.session["id"]
        ]
        if recordings:
            latest = recordings[-1]
            gap = max(0, time.time() - latest.get("ended_epoch", time.time()))
            return latest["start"] + latest.get("duration", 0) + gap
        return max(0, time.time() - self.session["started_epoch"])

    def _chat_clock(self, stopped: threading.Event, session_id: str) -> None:
        next_tick = time.monotonic() + 10
        while not stopped.wait(max(0, next_tick - time.monotonic())):
            with self.lock:
                if not self.session or self.session["id"] != session_id:
                    return
                self._on_window(self.pending_chat_count, self.pending_chat_sample)
                self.pending_chat_count = 0
                self.pending_chat_sample = []
            next_tick += 10

    def _on_window(self, count: int, sample: list) -> dict:
        result = self.detector.add(count)
        window = dict(result, at=utc_now(), second=round(self._timeline_time(), 3), sample=list(sample))
        document = self._load(self.current_folder)
        window["session_id"] = self.session["id"]
        document["chat_windows"].append(window)
        self.state.update({
            "chat_count": count, "warmup_remaining": result["warmup_remaining"],
            "chat_history": (self.state["chat_history"] + [window])[-30:],
        })
        if result["strength"]:
            self.state["last_spike"] = window
            eligible = time.time() - self.last_auto_epoch >= 90
            self._save_moment(result["strength"], window, eligible)
            if eligible:
                self.last_auto_epoch = time.time()
        self._save(self.current_folder)
        return window

    def manual_clip(self, settings: dict | None = None) -> dict:
        with self.lock:
            if not self.current_folder or not self.state["active"]:
                raise ValueError("Start a stream before saving a manual moment.")
            if settings:
                self.configure(settings)
            return self._save_moment("manual", None, True)

    def _save_moment(self, kind: str, spike: dict | None, eligible: bool) -> dict:
        second = self._timeline_time()
        moment = {
            "id": uuid4().hex, "session_id": self.session["id"], "kind": kind,
            "at": utc_now(), "epoch": time.time(), "second": round(second, 3),
            "window_start": round(max(0, second - 20), 3), "window_end": round(second + 40, 3),
            "audio_delay": self.settings["audio_delay"], "landscape_mode": self.settings["landscape_mode"],
            "spike": spike, "chat_sample": list(self.chat_messages)[-20:],
            "cut_status": "pending" if eligible else "cooldown",
            "cut_note": "" if eligible else "Moment saved during the 90-second auto-clip cooldown.",
        }
        self._load(self.current_folder)["moments"].append(moment)
        self._save(self.current_folder)
        return copy.deepcopy(moment)

    def _moment_ready(self, folder: Path, moment: dict) -> bool:
        document = self._load(folder)
        recordings = [item for item in document["recordings"] if item.get("session_id") == moment["session_id"]]
        recorded_end = max((item["start"] + item.get("duration", 0) for item in recordings), default=0)
        if recorded_end >= moment["window_end"] - 0.05:
            return True
        session = next((item for item in document["sessions"] if item["id"] == moment["session_id"]), {})
        return bool(session.get("ended_at")) or self.stopped.is_set()

    def _cut_loop(self) -> None:
        while not self.closing.wait(1):
            with self.lock:
                pending = [
                    (folder, moment)
                    for folder, document in self.documents.items()
                    for moment in document["moments"]
                    if moment.get("cut_status") == "pending"
                    and self._moment_ready(folder, moment)
                ]
            for folder, moment in pending:
                if self.closing.is_set():
                    return
                with self.lock:
                    if moment.get("cut_status") != "pending":
                        continue
                    moment["cut_status"] = "cutting"
                    self._save(folder)
                try:
                    metadata = self.cut_moment(folder, moment)
                    with self.lock:
                        moment.update({"cut_status": "done", "clip_id": metadata["id"], "cut_note": metadata["note"]})
                        self._load(folder)["clips"].append(metadata)
                        self.clip_index[metadata["id"]] = metadata
                        self._save(folder)
                except Exception as error:
                    with self.lock:
                        moment.update({"cut_status": "failed", "cut_note": str(error)[-1500:]})
                        self._save(folder)

    def cut_moment(self, folder: Path, moment: dict) -> dict:
        with self.cut_lock:
            return self._cut_moment(folder, moment)

    def _cut_moment(self, folder: Path, moment: dict) -> dict:
        require_tools("ffmpeg", "ffprobe")
        with self.lock:
            recordings = copy.deepcopy(self._load(folder)["recordings"])
        selected = []
        for recording in sorted(recordings, key=lambda item: item.get("start", 0)):
            if recording.get("session_id") != moment["session_id"]:
                continue
            overlap_start = max(moment["window_start"], recording["start"])
            overlap_end = min(moment["window_end"], recording["start"] + recording.get("duration", 0))
            source = folder / recording["file"]
            if overlap_end > overlap_start and source.is_file() and source.stat().st_size:
                selected.append((source, overlap_start - recording["start"], overlap_end - overlap_start))
        if not selected:
            raise RuntimeError("Moment saved, but its window has no recorded video. Check the recording error.")
        covered = sum(item[2] for item in selected)
        temporary = Path(tempfile.mkdtemp(prefix="cut-", dir=self.work_root))
        filename = f"{folder.name}-{moment['kind']}-{file_stamp()}-{moment['id'][:8]}.mp4"
        output = unique_path(folder / moment["kind"] / filename)
        output.parent.mkdir(parents=True, exist_ok=True)
        try:
            pieces = []
            for index, (source, start, duration) in enumerate(selected):
                piece = temporary / f"piece-{index}.ts"
                run([
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                    "-fflags", "+genpts", "-ss", f"{start:.6f}", "-i", str(source),
                    "-t", f"{duration:.6f}", "-map", "0:v", "-map", "0:a?",
                    "-c", "copy", "-avoid_negative_ts", "make_zero", "-f", "mpegts", str(piece),
                ])
                pieces.append(piece)
            concat_file = temporary / "pieces.txt"
            concat_file.write_text("\n".join(f"file '{piece.name}'" for piece in pieces), encoding="utf-8")
            copied = temporary / "copied.mp4"
            run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                "-f", "concat", "-safe", "1", "-i", str(concat_file),
                "-map", "0:v", "-map", "0:a?", "-c", "copy",
                "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(copied),
            ], cwd=temporary)
            applied_delay = 0.0
            if moment["landscape_mode"] == "synced":
                duration = min(60.0, covered, probe(copied)["duration"])
                synchronized = temporary / "synchronized.mp4"
                command = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                    "-i", str(copied), "-t", f"{duration:.6f}", "-map", "0:v", "-map", "0:a?",
                    "-c:v", "libx264", "-crf", "17", "-preset", "medium", "-threads", "4",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-async", "1",
                ]
                if probe(copied)["has_audio"]:
                    command.extend(["-af", audio_filter(moment["audio_delay"], duration)])
                command.extend(["-movflags", "+faststart", str(synchronized)])
                run(command, timeout=600)
                commit_new_file(synchronized, output)
                applied_delay = moment["audio_delay"]
            else:
                commit_new_file(copied, output)
            info = probe(output)
            missing = max(0, 60 - covered)
            note = f"Partial window: {missing:.1f}s of video was unavailable." if missing > 0.25 else ""
            return {
                **info, "id": media_id(output, self.root), "relative_path": output.relative_to(self.root).as_posix(),
                "filename": output.name, "streamer": folder.name, "kind": moment["kind"],
                "created_at": moment["at"], "moment_id": moment["id"],
                "spike_ratio": (moment.get("spike") or {}).get("ratio"),
                "audio_delay_applied": applied_delay, "note": note,
                "coverage_seconds": round(covered, 3), "mode": moment["landscape_mode"],
            }
        finally:
            safe_work_cleanup(temporary, self.work_root)

    def _index_loop(self) -> None:
        while not self.closing.is_set():
            try:
                found = {}
                for category in CATEGORIES:
                    for path in self.clips_root.glob(f"*/{category}/*"):
                        if self.closing.is_set():
                            return
                        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
                            continue
                        identifier = media_id(path, self.root)
                        with self.lock:
                            cached = self.clip_index.get(identifier)
                            folder = path.parent.parent
                            journal = self._load(folder)
                            saved = next((item for item in journal["clips"] if item.get("id") == identifier), {})
                        stat = path.stat()
                        if cached and cached.get("_mtime") == stat.st_mtime_ns and cached["size"] == stat.st_size:
                            found[identifier] = cached
                            continue
                        try:
                            metadata = probe(path)
                            found[identifier] = {
                                **saved, **metadata, "id": identifier, "filename": path.name,
                                "relative_path": path.relative_to(self.root).as_posix(),
                                "streamer": folder.name, "kind": category,
                                "created_at": saved.get("created_at") or datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                                "audio_delay_applied": saved.get("audio_delay_applied", 0.0),
                                "_mtime": stat.st_mtime_ns,
                            }
                        except Exception as error:
                            found[identifier] = {
                                "id": identifier, "filename": path.name, "streamer": folder.name,
                                "kind": category, "size": stat.st_size, "duration": 0,
                                "error": str(error)[-400:], "created_at": utc_now(),
                                "relative_path": path.relative_to(self.root).as_posix(), "_mtime": stat.st_mtime_ns,
                            }
                with self.lock:
                    self.clip_index = found
                    self.indexing = False
            except Exception as error:
                with self.lock:
                    self.state["note"] = f"Clip inbox refresh failed. {error}"
                    self.indexing = False
            if self.closing.wait(5):
                return

    def list_clips(self) -> list[dict]:
        with self.lock:
            return [
                {key: value for key, value in item.items() if not key.startswith("_")}
                for item in sorted(self.clip_index.values(), key=lambda item: item.get("created_at", ""), reverse=True)
            ]

    def inspect_clip(self, identifier: str) -> tuple[Path, dict, dict | None]:
        path = resolve_media(identifier, self.root)
        relative = path.relative_to(self.clips_root).parts
        if len(relative) != 3 or relative[1] not in CATEGORIES:
            raise ValueError("Select a clip from manual, medium, or strong.")
        with self.lock:
            document = self._load(path.parent.parent)
            metadata = next((item for item in document["clips"] if item.get("id") == identifier), {})
            moment = next((item for item in document["moments"] if item.get("id") == metadata.get("moment_id")), None)
        metadata = dict(metadata, **probe(path), id=identifier, filename=path.name, streamer=relative[0], kind=relative[1])
        metadata.setdefault("audio_delay_applied", 0.0)
        return path, metadata, copy.deepcopy(moment)
