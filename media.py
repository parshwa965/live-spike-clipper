"""Shared local media, filesystem, and dependency helpers."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from fractions import Fraction
from uuid import uuid4


APP_DIR = Path(__file__).resolve().parent
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".ts", ".webm"}
HIDDEN_PROCESS = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def file_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def slug(value: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "-", value, flags=re.UNICODE).strip(" .-_")[:72]
    if not cleaned:
        return "streamer"
    if re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", cleaned, re.IGNORECASE):
        return "streamer-" + cleaned
    return cleaned


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    return path.with_name(f"{path.stem}-{file_stamp()}-{uuid4().hex[:8]}{path.suffix}")


def commit_new_file(source: Path, destination: Path) -> None:
    """Commit a completed file atomically, with no replacement of an existing file."""
    if os.name == "nt":
        source.rename(destination)
    else:
        os.link(source, destination)
        source.unlink()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path: Path, default: object = None) -> object:
    if not path.exists():
        return default
    with path.open(encoding="utf-8-sig") as handle:
        return json.load(handle)


def media_id(path: Path, root: Path) -> str:
    relative = path.resolve().relative_to(root.resolve()).as_posix()
    return base64.urlsafe_b64encode(relative.encode()).decode().rstrip("=")


def resolve_media(identifier: str, root: Path) -> Path:
    if not identifier or len(identifier) > 2048:
        raise ValueError("Invalid media identifier.")
    try:
        relative = base64.urlsafe_b64decode(identifier + "=" * (-len(identifier) % 4)).decode()
        path = (root / relative).resolve()
        path.relative_to(root.resolve())
    except (ValueError, UnicodeError) as error:
        raise ValueError("Invalid media identifier.") from error
    if path.suffix.lower() not in VIDEO_EXTENSIONS or not path.is_file():
        raise FileNotFoundError("The selected media file is unavailable.")
    return path


def tool_status() -> dict:
    commands = {
        "ffmpeg": "winget install --id Gyan.FFmpeg --exact",
        "ffprobe": "winget install --id Gyan.FFmpeg --exact",
        "yt-dlp": "python -m pip install --upgrade yt-dlp",
    }
    status = {
        name: {"available": bool(shutil.which(name)), "install": command}
        for name, command in commands.items()
    }
    status["yt-dlp"]["available"] = status["yt-dlp"]["available"] or importlib.util.find_spec("yt_dlp") is not None
    for label, module, command in [
        ("yt-chat-downloader", "yt_chat_downloader", "python -m pip install yt-chat-downloader==0.0.3"),
        ("faster-whisper", "faster_whisper", "python -m pip install faster-whisper"),
        ("whisper", "whisper", "python -m pip install openai-whisper"),
    ]:
        status[label] = {"available": importlib.util.find_spec(module) is not None, "install": command}
    return status


def require_tools(*names: str) -> None:
    status = tool_status()
    missing = [status[name]["install"] for name in names if not status[name]["available"]]
    if missing:
        raise RuntimeError("A required tool is missing. Run " + " and ".join(missing))


def run(command: list[str], *, cwd: Path | None = None, timeout: float = 180, cancelled=None) -> str:
    if cancelled is not None:
        process = subprocess.Popen(
            command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            **HIDDEN_PROCESS,
        )
        deadline = time.monotonic() + timeout
        while True:
            if cancelled.is_set() or time.monotonic() >= deadline:
                process.terminate()
                try:
                    process.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                raise RuntimeError("Operation stopped." if cancelled.is_set() else "The stream resolver timed out.")
            try:
                stdout, stderr = process.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                continue
        if process.returncode:
            raise RuntimeError(stderr.strip()[-3000:] or stdout.strip()[-3000:] or "Stream resolution failed.")
        return stdout
    result = subprocess.run(
        command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, **HIDDEN_PROCESS,
    )
    if result.returncode:
        message = result.stderr.strip()[-3000:] or result.stdout.strip()[-3000:]
        raise RuntimeError(message or f"{Path(command[0]).name} exited with {result.returncode}.")
    return result.stdout


def probe(path: Path) -> dict:
    require_tools("ffprobe")
    info = json.loads(run([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path),
    ], timeout=30))
    video = next((stream for stream in info["streams"] if stream["codec_type"] == "video"), {})
    audio = next((stream for stream in info["streams"] if stream["codec_type"] == "audio"), {})
    rate = video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/1"
    try:
        fps = float(Fraction(rate))
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    durations = [float(info.get("format", {}).get("duration") or 0)]
    durations.extend(float(stream.get("duration") or 0) for stream in info["streams"])
    return {
        "duration": round(max(durations), 3), "size": path.stat().st_size,
        "width": video.get("width", 0), "height": video.get("height", 0),
        "fps": round(fps, 3), "codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name"), "has_audio": bool(audio),
        "audio_channels": audio.get("channels", 0), "sample_rate": int(audio.get("sample_rate") or 0),
    }


def audio_filter(delay: float, duration: float) -> str:
    # Reels subtract two delay settings in the -1s to +2.5s range.
    if not -3.5 <= delay <= 3.5:
        raise ValueError("Effective audio correction must be between -3.5 and +3.5 seconds.")
    if delay >= 0:
        shift = f"adelay={round(delay * 1000)}:all=1"
    else:
        shift = f"atrim=start={-delay:.6f},asetpts=PTS-STARTPTS"
    return f"{shift},aresample=async=1:first_pts=0,apad,atrim=duration={duration:.6f}"


def safe_work_cleanup(path: Path, work_root: Path) -> None:
    resolved = path.resolve()
    resolved.relative_to(work_root.resolve())
    if resolved == work_root.resolve():
        raise ValueError("Refusing to remove the work root.")
    if resolved.exists():
        shutil.rmtree(resolved)
