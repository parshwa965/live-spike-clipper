"""WhatDaClip Live v2 — Python standard-library loopback HTTP server."""

from __future__ import annotations

import argparse
import atexit
import json
import mimetypes
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from clipper import Clipper
from editor import Editor, prepare_whisper
from media import APP_DIR, HIDDEN_PROCESS, read_json, resolve_media, run, tool_status, write_json


class DataLock:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / ".app-lock.json"
        self.handle = self.path.open("a+b")
        self.handle.seek(0, 2)
        if self.handle.tell() == 0:
            self.handle.write(b"\0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.handle.close()
            raise RuntimeError("Another WhatDaClip app is already using this video folder.") from error
        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(json.dumps({"pid": os.getpid()}).encode())
        self.handle.flush()

    def close(self):
        if not self.handle.closed:
            self.handle.close()


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def handler_for(clipper: Clipper, editor: Editor, port: int):
    preview_lock = threading.Lock()
    allowed_hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
    allowed_origins = {f"http://localhost:{port}", f"http://127.0.0.1:{port}"}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "WhatDaClip/2"

        def log_message(self, format, *args):
            if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
                sys.stderr.write(f"{self.address_string()} {format % args}\n")

        def _headers(self, status: int, content_type: str, length: int, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()

        def _json(self, value: object, status: int = 200):
            body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self._headers(status, "application/json; charset=utf-8", len(body))
            if self.command != "HEAD":
                self.wfile.write(body)

        def _validate_host(self):
            if self.headers.get("Host", "") not in allowed_hosts:
                raise ValueError("Use the app's localhost address.")

        def _body(self) -> dict:
            origin = self.headers.get("Origin", "")
            extension = origin.startswith("chrome-extension://") and self.path == "/api/start"
            if origin and origin not in allowed_origins and not extension:
                raise ValueError("This request did not come from the local app.")
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Send application/json.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise ValueError("The request body is empty or too large.")
            value = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("Send a JSON object.")
            return value

        def _file(self, path: Path):
            size = path.stat().st_size
            start, end = 0, max(0, size - 1)
            requested = self.headers.get("Range")
            status = 200
            extra = {"Accept-Ranges": "bytes"}
            if requested:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", requested)
                if not match or not size or not any(match.groups()):
                    self._headers(416, "text/plain", 0, {"Content-Range": f"bytes */{size}"})
                    return
                first, last = match.groups()
                if first:
                    start = int(first)
                    end = min(size - 1, int(last)) if last else size - 1
                else:
                    start = max(0, size - int(last))
                if start > end or start >= size or (not first and int(last) == 0):
                    self._headers(416, "text/plain", 0, {"Content-Range": f"bytes */{size}"})
                    return
                status = 206
                extra["Content-Range"] = f"bytes {start}-{end}/{size}"
            length = end - start + 1 if size else 0
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if path.suffix == ".js":
                content_type = "text/javascript; charset=utf-8"
            if path.suffix == ".html":
                extra["Content-Security-Policy"] = (
                    "default-src 'self'; script-src 'self'; style-src 'self'; "
                    "media-src 'self' blob:; img-src 'self' data:; font-src 'self'; connect-src 'self'"
                )
            self._headers(status, content_type, length, extra)
            if self.command == "HEAD":
                return
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining:
                    chunk = handle.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            try:
                self._validate_host()
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if parsed.path == "/api/state":
                    self._json({
                        "app": "WhatDaClip Live v2", "clipper": clipper.snapshot(),
                        "editor": editor.snapshot(), "tools": tool_status(),
                    })
                elif parsed.path == "/api/analysis":
                    self._json({"analysis": editor.get_analysis(query.get("id", [""])[0])})
                elif parsed.path == "/api/timeline":
                    path = resolve_media(query.get("id", [""])[0], clipper.root)
                    path.relative_to(clipper.exports_root)
                    self._json(read_json(path.with_suffix(".json")))
                elif parsed.path.startswith("/media/"):
                    path = resolve_media(parsed.path.removeprefix("/media/"), clipper.root)
                    relative = path.relative_to(clipper.root).parts
                    is_clip = len(relative) == 4 and relative[0] == "CLIPS" and relative[2] in {"manual", "medium", "strong"}
                    if not is_clip and relative[0] != "exports":
                        raise ValueError("This media file is outside the clip inbox and exports.")
                    self._file(path)
                elif parsed.path.startswith("/preview/"):
                    identifier = parsed.path.removeprefix("/preview/")
                    source, _, _ = clipper.inspect_clip(identifier)
                    if source.suffix.lower() in {".mp4", ".webm", ".mov"}:
                        self._file(source)
                    else:
                        import hashlib
                        cache = clipper.work_root / ("preview-" + hashlib.sha256(identifier.encode()).hexdigest()[:24] + ".mp4")
                        with preview_lock:
                            if not cache.exists() or cache.stat().st_mtime < source.stat().st_mtime:
                                temporary = cache.with_name(cache.stem + "-" + uuid4().hex + ".mp4")
                                run([
                                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                                    "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?",
                                    "-c", "copy", "-movflags", "+faststart", str(temporary),
                                ], timeout=60)
                                os.replace(temporary, cache)
                        self._file(cache)
                else:
                    static_root = APP_DIR / "static"
                    relative = "index.html" if parsed.path == "/" else unquote(parsed.path.removeprefix("/static/").lstrip("/"))
                    path = (static_root / relative).resolve()
                    path.relative_to(static_root.resolve())
                    if not path.is_file():
                        raise FileNotFoundError("File not found.")
                    self._file(path)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except FileNotFoundError as error:
                self._json({"error": str(error)}, 404)
            except (ValueError, KeyError) as error:
                self._json({"error": str(error)}, 400)
            except Exception as error:
                self._json({"error": str(error)}, 500)

        def do_OPTIONS(self):
            origin = self.headers.get("Origin", "")
            if self.path == "/api/start" and origin.startswith("chrome-extension://"):
                self._headers(204, "text/plain", 0, {
                    "Access-Control-Allow-Origin": origin, "Access-Control-Allow-Methods": "POST",
                    "Access-Control-Allow-Headers": "Content-Type", "Vary": "Origin",
                })
            else:
                self._json({"error": "Use the local app."}, 403)

        def do_POST(self):
            try:
                self._validate_host()
                body = self._body()
                if self.path == "/api/start":
                    clipper.start(str(body.get("url", "")))
                    self._json({"ok": True})
                elif self.path == "/api/stop":
                    clipper.stop()
                    self._json({"ok": True})
                elif self.path == "/api/clip":
                    self._json({"moment": clipper.manual_clip(body)})
                elif self.path == "/api/settings":
                    self._json({"settings": clipper.configure(body)})
                elif self.path == "/api/analyse":
                    self._json({"job_id": editor.analyse(body["clip_id"], bool(body.get("force")))})
                elif self.path == "/api/plan":
                    self._json({"plan": editor.plan(body["clip_id"], body.get("options", {}))})
                elif self.path == "/api/export":
                    self._json({"job_id": editor.export(body["clip_id"], body.get("options", {}))})
                else:
                    self._json({"error": "API route not found."}, 404)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except (ValueError, KeyError, TypeError) as error:
                self._json({"error": str(error)}, 400)
            except Exception as error:
                self._json({"error": str(error)}, 409)

    return Handler


def open_brave(port: int) -> None:
    url = f"http://localhost:{port}"
    candidates = [
        Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "BraveSoftware/Brave-Browser/Application/brave.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "BraveSoftware/Brave-Browser/Application/brave.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "BraveSoftware/Brave-Browser/Application/brave.exe",
    ]
    browser = next((path for path in candidates if path.is_file()), None)
    if browser:
        subprocess.Popen([str(browser), url], stdin=subprocess.DEVNULL, **HIDDEN_PROCESS)
    else:
        print("Brave was not found. Run winget install --id Brave.Brave --exact")
        print(f"Open {url} when Brave is installed.")


def main() -> None:
    default_root = Path(os.environ.get("WDC_DATA_DIR", "D:/WhatDaClip/whatdaclip-live-v2" if os.name == "nt" else str(APP_DIR)))
    parser = argparse.ArgumentParser(description="WhatDaClip Live v2")
    parser.add_argument("--data-dir", type=Path, default=default_root)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--prepare-whisper", action="store_true", help="Explicitly download a local Whisper model once.")
    args = parser.parse_args()
    if args.check:
        print(json.dumps(tool_status(), indent=2))
        return
    if args.prepare_whisper:
        args.data_dir.mkdir(parents=True, exist_ok=True)
        prepare_whisper(args.data_dir.resolve())
        print(f"Local Whisper model is ready in {args.data_dir.resolve() / 'models'}")
        return
    try:
        server = LocalServer(("127.0.0.1", args.port), BaseHTTPRequestHandler)
    except OSError as error:
        try:
            opener = build_opener(ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{args.port}/api/state", timeout=2) as response:
                existing = json.load(response)
            if existing.get("app") == "WhatDaClip Live v2":
                print(f"WhatDaClip is already running at http://localhost:{args.port}")
                if args.open_browser:
                    open_brave(args.port)
                return
        except Exception:
            pass
        raise RuntimeError(f"Port {args.port} is unavailable. Close the app using it or select --port 8001.") from error
    data_lock = DataLock(args.data_dir.resolve())
    atexit.register(data_lock.close)
    clipper = Clipper(args.data_dir)
    editor = Editor(clipper)
    server.RequestHandlerClass = handler_for(clipper, editor, args.port)
    server.daemon_threads = True
    print(f"WhatDaClip Live v2: http://localhost:{args.port}")
    print(f"Video storage: {clipper.root}")
    if args.open_browser:
        open_brave(args.port)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nStopping recording and local jobs.")
    finally:
        server.server_close()
        clipper.close()
        editor.close()
        data_lock.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"WhatDaClip could not start. {error}", file=sys.stderr)
        sys.exit(1)
