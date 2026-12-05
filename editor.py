"""Local speech analysis, FableCut timelines, and a single ffmpeg reel encode."""

from __future__ import annotations

from array import array
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import importlib.util
import math
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import textwrap
from uuid import uuid4
import wave

from media import (
    APP_DIR, HIDDEN_PROCESS, audio_filter, commit_new_file, media_id, probe, read_json,
    require_tools, run, safe_work_cleanup, slug, unique_path, utc_now, write_json,
)


WIDTH, HEIGHT, FPS = 1080, 1920, 60
MODEL_NAME = os.environ.get("WDC_WHISPER_MODEL", "base")


def model_command(root: Path) -> str:
    return f'python app.py --prepare-whisper --data-dir "{root}"'


def prepare_whisper(root: Path, model_name: str = MODEL_NAME):
    if importlib.util.find_spec("faster_whisper") is None:
        raise RuntimeError("Run python -m pip install faster-whisper")
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ.setdefault("HF_HOME", str(root / ".cache/huggingface"))
    from faster_whisper import WhisperModel
    return WhisperModel(
        model_name, device="cpu", compute_type="int8", cpu_threads=4,
        download_root=str(root / "models"),
    )


def transcribe(wav_path: Path, root: Path, model_name: str = MODEL_NAME) -> dict:
    if importlib.util.find_spec("faster_whisper") is not None:
        from faster_whisper import WhisperModel
        try:
            model = WhisperModel(
                model_name, device="cpu", compute_type="int8", cpu_threads=4,
                download_root=str(root / "models"), local_files_only=True,
            )
        except Exception as error:
            raise RuntimeError(
                f"The local Whisper model is unavailable. Run {model_command(root)}. Audio is saved at {wav_path}."
            ) from error
        segments, info = model.transcribe(wav_path, word_timestamps=True, vad_filter=True, beam_size=3)
        words = [
            {"text": word.word.strip(), "start": round(word.start, 3), "end": round(word.end, 3)}
            for segment in segments for word in (segment.words or []) if word.word.strip()
        ]
        return {"words": words, "language": info.language, "engine": "faster-whisper"}
    if importlib.util.find_spec("whisper") is not None:
        import whisper
        candidates = [root / "models" / f"{model_name}.pt", Path.home() / ".cache" / "whisper" / f"{model_name}.pt"]
        local_model = next((path for path in candidates if path.is_file()), None)
        if local_model is None:
            raise RuntimeError(f"A local model is required. Run python -m pip install faster-whisper, then {model_command(root)}.")
        model = whisper.load_model(str(local_model), device="cpu")
        result = model.transcribe(str(wav_path), word_timestamps=True, fp16=False)
        words = [
            {"text": word["word"].strip(), "start": round(word["start"], 3), "end": round(word["end"], 3)}
            for segment in result["segments"] for word in segment.get("words", []) if word["word"].strip()
        ]
        return {"words": words, "language": result["language"], "engine": "openai-whisper"}
    raise RuntimeError(
        f"Local Whisper is missing. Run python -m pip install faster-whisper, then {model_command(root)}. "
        f"Extracted audio is saved at {wav_path}."
    )


def energy_windows(wav_path: Path) -> list[float]:
    result = []
    with wave.open(str(wav_path), "rb") as audio:
        samples_per_window = audio.getframerate() // 2
        while frames := audio.readframes(samples_per_window):
            samples = array("h", frames)
            if os.sys.byteorder != "little":
                samples.byteswap()
            result.append(math.sqrt(sum(value * value for value in samples) / max(1, len(samples))))
    peak = max(result, default=1) or 1
    return [round(value / peak, 4) for value in result]


def suggested_segment(duration: float, words: list[dict], energy: list[float], moment: dict | None) -> dict:
    if duration < 44.95:
        raise ValueError(f"This clip is {duration:.1f}s long. A 45–60s reel needs a longer recorded clip.")
    maximum = min(60.0, duration)
    lengths = sorted({45.0, min(50.0, maximum), min(55.0, maximum), maximum})
    chat_second = (moment["second"] - moment["window_start"]) if moment else None
    candidates = []
    for length in lengths:
        starts = list(range(math.floor(max(0, duration - length)) + 1))
        starts.append(max(0, duration - length))
        for start in starts:
            selected = [word for word in words if start <= word["start"] < start + length]
            speech = sum(max(0, word["end"] - word["start"]) for word in selected)
            bins = energy[int(start * 2):max(int((start + length) * 2), 1)]
            mean_energy = sum(bins) / max(1, len(bins))
            score = speech / length + mean_energy * 0.45 + min(len(selected), 80) / 800
            if chat_second is not None and start <= chat_second <= start + length:
                score += 0.12
            if selected and selected[0]["start"] - start < 2:
                score += 0.06
            candidates.append((score, length, start))
    _, length, start = max(candidates)
    return {"start": round(start, 3), "duration": round(length, 3)}


def suggested_hook(words: list[dict], start: float, duration: float) -> str:
    selected = [word for word in words if start <= word["start"] < start + duration]
    if not selected:
        raise ValueError("No timed speech falls inside the suggested segment. Select a speech segment.")
    cues = {"what", "wait", "no", "run", "hide", "die", "left", "bro", "wow", "yes", "oh"}
    phrases = []
    for index in range(max(1, len(selected) - 2)):
        phrase_words = selected[index:index + 4]
        text = " ".join(word["text"] for word in phrase_words).strip()
        score = sum(word["text"].strip(".,!?").lower() in cues for word in phrase_words)
        score += int("!" in text or "?" in text)
        phrases.append((score, -index, text))
    text = max(phrases)[2].upper()
    while len(text) > 32 and " " in text:
        text = text.rsplit(" ", 1)[0]
    return text[:32]


def caption_groups(words: list[dict], start: float, duration: float, delay: float) -> list[list[dict]]:
    adjusted = []
    for word in words:
        begin = word["start"] - start + delay
        end = word["end"] - start + delay
        if end <= 0 or begin >= duration:
            continue
        adjusted.append({
            "text": word["text"].strip(), "start": round(max(0, begin), 3),
            "end": round(min(duration, max(begin + 0.04, end)), 3),
        })
    groups = []
    current = []
    for word in adjusted:
        text_length = sum(len(item["text"]) + 1 for item in current) + len(word["text"])
        pause = bool(current and word["start"] - current[-1]["end"] > 0.6)
        if current and (len(current) >= 4 or text_length > 25 or pause):
            groups.append(current)
            current = []
        current.append(word)
        if word["text"].endswith((".", "!", "?")):
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def caption_font(root: Path) -> str:
    directories = [APP_DIR / "static" / "fonts", root / "fonts", Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"]
    for name in ("Bungee", "Nunito"):
        if any(directory.exists() and any(name.lower() in path.name.lower() for path in directory.glob("*.ttf")) for directory in directories):
            return name
    return "Arial"


def build_plan(metadata: dict, analysis: dict, options: dict, root: Path) -> dict:
    start = float(options.get("start", analysis["segment"]["start"]))
    duration = float(options.get("duration", analysis["segment"]["duration"]))
    delay = float(options.get("audio_delay", 0.5))
    hook = str(options.get("hook", analysis["hook"])).strip()
    if not all(math.isfinite(value) for value in (start, duration, delay)):
        raise ValueError("Enter finite times and an audio delay.")
    if start < 0 or not 44.95 <= duration <= 60.01 or start + duration > metadata["duration"] + 0.05:
        raise ValueError("Choose a 45–60s segment contained inside the original clip.")
    if not -1 <= delay <= 2.5:
        raise ValueError("Audio delay must be between -1.0 and +2.5 seconds.")
    if not hook or len(hook) > 64:
        raise ValueError("Enter hook text of 1–64 characters.")
    duration = min(duration, metadata["duration"] - start, 60)
    correction = delay - metadata.get("audio_delay_applied", 0)
    groups = caption_groups(analysis["words"], start, duration, correction)
    if not groups:
        raise ValueError("The segment has no timed captions. Choose a segment with speech.")
    aspect = metadata["width"] / max(1, metadata["height"])
    base_width = min(WIDTH / 1.15, 1000 * aspect / 1.15)
    base_scale = base_width / metadata["width"]
    energy = analysis["energy"][int(start * 2):int((start + duration) * 2)]
    loudest = max(range(len(energy)), key=energy.__getitem__) / 2 if energy else duration / 2
    reaction_start = max(0, min(duration - 3, loudest - 1))
    font = caption_font(root)
    source = "source_" + hashlib.sha256(metadata["id"].encode()).hexdigest()[:16]
    timeline_clips = [
        {
            "id": "background", "mediaId": source, "kind": "video", "track": "V1",
            "start": 0, "in": start, "duration": duration, "name": "Blurred full-frame background",
            "props": {"fit": "none", "scale": max(WIDTH / metadata["width"], HEIGHT / metadata["height"]), "blur": 40, "opacity": 0.65, "volume": 0},
        },
        {
            "id": "foreground", "mediaId": source, "kind": "video", "track": "V2",
            "start": 0, "in": start, "duration": duration, "name": "Complete source frame",
            "props": {"fit": "none", "scale": base_scale, "volume": 0},
            "keyframes": {"scale": [
                {"t": 0, "v": base_scale},
                {"t": reaction_start, "v": base_scale * (1 + 0.04 * reaction_start / duration)},
                {"t": reaction_start + 1.5, "v": base_scale * 1.15, "ease": "ease-out"},
                {"t": reaction_start + 3, "v": base_scale * (1 + 0.04 * (reaction_start + 3) / duration), "ease": "ease-out"},
                {"t": duration, "v": base_scale * 1.04, "ease": "linear"},
            ]} if options.get("motion", True) else {},
        },
        {
            "id": "hook", "mediaId": None, "kind": "text", "track": "V4",
            "start": 0, "in": 0, "duration": 3.5, "name": "Hook",
            "props": {
                "text": hook, "font": font, "fontSize": 92, "bold": True,
                "color": "#ffffff", "strokeColor": "#000000", "strokeWidth": 5, "y": -645,
                "boxW": 900, "boxH": 260, "boxFit": True, "textShadow": 0,
            },
        },
    ]
    if metadata["has_audio"]:
        timeline_clips.append({
            "id": "original_audio", "mediaId": source, "kind": "audio", "track": "A1",
            "start": max(0, correction), "in": start + max(0, -correction),
            "duration": max(0, duration - abs(correction)), "name": "Original stream audio",
        })
    for index, group in enumerate(groups):
        timeline_clips.append({
            "id": f"caption_{index}", "mediaId": None, "kind": "text", "track": "V3",
            "start": group[0]["start"], "in": 0,
            "duration": min(duration, group[-1]["end"] + 0.2) - group[0]["start"],
            "name": "Caption", "props": {
                "text": " ".join(word["text"] for word in group), "font": font,
                "fontSize": 70, "bold": True, "color": "#ffffff",
                "strokeColor": "#000000", "strokeWidth": 5, "y": 580,
                "caption": True, "captionStyle": "pop", "textAnim": "word-pop",
                "boxW": 900, "boxH": 170, "boxFit": True, "textShadow": 0,
                "wordTimes": [
                    [word["start"] - group[0]["start"], word["end"] - group[0]["start"]]
                    for word in group
                ],
            },
        })
    return {
        "name": f"{metadata['streamer']} — {metadata['filename']}", "revision": 1, "panSchema": 1,
        "width": WIDTH, "height": HEIGHT, "fps": FPS, "background": "#111725",
        "tracks": [{"id": f"V{index}", "kind": "video"} for index in range(4, 0, -1)] + [{"id": "A1", "kind": "audio"}],
        "media": [{
            "id": source, "kind": "video", "name": metadata["filename"], "src": "/media/" + metadata["filename"],
            "duration": metadata["duration"], "width": metadata["width"], "height": metadata["height"],
            "fps": metadata["fps"], "codec": metadata["codec"], "audioCodec": metadata.get("audio_codec"),
            "audioChannels": metadata.get("audio_channels", 0), "sampleRate": metadata.get("sample_rate", 0), "size": metadata["size"],
        }],
        "markers": [{"t": reaction_start + 1.5, "label": "Reaction", "color": "red"}],
        "clips": timeline_clips,
        "whatdaclip": {
            "schema": 1, "created_at": utc_now(), "source_id": metadata["id"],
            "segment": {"start": start, "duration": duration}, "hook": hook,
            "audio_delay": delay, "audio_correction": correction, "font": font,
            "caption_groups": groups, "motion": bool(options.get("motion", True)),
            "base_width": base_width, "reaction_start": reaction_start,
            "safe_layout": {"hook_center": [540, 315], "captions_center": [540, 1540], "foreground_max_height": 1000},
            "encode": {"video": "libx264", "crf": 17, "preset": "medium", "target_bitrate": "15M", "audio_bitrate": "192k", "passes": 1},
            "analysis_engine": analysis["engine"], "language": analysis["language"],
            "spike": analysis.get("spike"), "source_preserved": True,
        },
    }


def ass_time(seconds: float) -> str:
    centiseconds = round(max(0, seconds) * 100)
    return f"{centiseconds // 360000}:{centiseconds // 6000 % 60:02d}:{centiseconds // 100 % 60:02d}.{centiseconds % 100:02d}"


def ass_text(value: str) -> str:
    return value.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ").replace("\r", " ")


def write_ass(path: Path, plan: dict) -> None:
    settings = plan["whatdaclip"]
    font = settings["font"]
    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Caption,{font},70,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,0,5,90,90,90,1\n"
        f"Style: Hook,{font},92,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,0,5,90,90,90,1\n"
        "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    hook = ass_text(settings["hook"])
    hook_lines = textwrap.wrap(hook, width=20, break_long_words=True, break_on_hyphens=False)
    hook_size = min(92, max(30, round(820 / max(len(line) for line in hook_lines))))
    hook = r"\N".join(hook_lines)
    lines = [
        f"Dialogue: 1,0:00:00.00,0:00:03.50,Hook,,0,0,0,,"
        + r"{\an5\pos(540,315)\fad(80,100)\fs" + str(hook_size) + "}" + hook,
    ]
    groups = settings["caption_groups"]
    for group_index, group in enumerate(groups):
        next_group = groups[group_index + 1][0]["start"] if group_index + 1 < len(groups) else settings["segment"]["duration"]
        plain_lines = textwrap.wrap(" ".join(word["text"] for word in group), width=16, break_long_words=False)
        font_size = min(70, max(28, round(820 / max(len(line) for line in plain_lines))))
        for index, word in enumerate(group):
            next_start = group[index + 1]["start"] if index + 1 < len(group) else next_group
            end = min(next_start, max(word["end"], word["start"] + 0.05) + 0.18)
            if end <= word["start"]:
                continue
            text = []
            for text_index, item in enumerate(group):
                if text_index == index:
                    text.append(r"{\fscx112\fscy112\t(0,110,\fscx100\fscy100)}" + ass_text(item["text"]) + r"{\fscx100\fscy100}")
                else:
                    text.append(ass_text(item["text"]))
            prefix = r"{\an5\pos(540,1540)\fs" + str(font_size) + "}"
            wrapped = []
            line_length = 0
            for item, rendered in zip(group, text):
                if line_length and line_length + len(item["text"]) + 1 > 16:
                    wrapped.append(r"\N")
                    line_length = 0
                elif line_length:
                    wrapped.append(" ")
                wrapped.append(rendered)
                line_length += len(item["text"]) + 1
            lines.append(f"Dialogue: 0,{ass_time(word['start'])},{ass_time(end)},Caption,,0,0,0,," + prefix + "".join(wrapped))
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8-sig")


def export_command(source: Path, target: Path, plan: dict) -> list[str]:
    settings = plan["whatdaclip"]
    start = settings["segment"]["start"]
    duration = settings["segment"]["duration"]
    reaction = settings["reaction_start"]
    base = settings["base_width"]
    zoom = f"min(1.15,1+0.04*t/{duration:.6f}+if(between(t,{reaction:.6f},{reaction + 3:.6f}),0.15*sin(PI*(t-{reaction:.6f})/3),0))"
    width_expression = f"trunc({base:.6f}*({zoom if settings['motion'] else '1'})/2)*2"
    filters = (
        "[0:v]setpts=PTS-STARTPTS,fps=60,split=2[bg][fg];"
        "[bg]scale=360:640:force_original_aspect_ratio=increase,crop=360:640,"
        "gblur=sigma=18,scale=1080:1920,eq=brightness=-0.12:saturation=0.7[blur];"
        f"[fg]scale=w='{width_expression}':h=-2:eval=frame[full];"
        "[blur][full]overlay=x=(W-w)/2:y=(H-h)/2:eval=frame,"
        "subtitles=filename=captions.ass:fontsdir=fonts,format=yuv420p[v]"
    )
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-n",
        "-filter_complex_threads", "2", "-ss", f"{start:.6f}", "-i", str(source),
        "-t", f"{duration:.6f}", "-filter_complex", filters, "-map", "[v]", "-map", "0:a:0?",
    ]
    if any(clip["kind"] == "audio" for clip in plan["clips"]):
        command.extend(["-af", audio_filter(settings["audio_correction"], duration)])
    command.extend([
        "-c:v", "libx264", "-crf", "17", "-preset", "medium", "-threads", "4",
        "-b:v", "15M", "-maxrate", "18M", "-bufsize", "30M", "-fps_mode", "cfr",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(target),
    ])
    return command


class Editor:
    def __init__(self, clipper) -> None:
        self.clipper = clipper
        self.root = clipper.root
        self.analysis_root = self.root / "analysis"
        self.analysis_root.mkdir(exist_ok=True)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-editor")
        self.lock = threading.RLock()
        self.jobs = {}
        self.process = None
        self.closing = False
        self.exports = read_json(self.root / "export-history.json", []) or []

    def close(self) -> None:
        self.closing = True
        with self.lock:
            process = self.process
        if process and process.poll() is None:
            process.terminate()
        self.executor.shutdown(wait=True, cancel_futures=True)

    def _analysis_path(self, identifier: str) -> Path:
        key = hashlib.sha256(identifier.encode()).hexdigest()[:24]
        return self.analysis_root / f"{key}.json"

    def get_analysis(self, identifier: str) -> dict | None:
        value = read_json(self._analysis_path(identifier))
        if value:
            path, _, _ = self.clipper.inspect_clip(identifier)
            fingerprint = [path.stat().st_size, path.stat().st_mtime_ns]
            if value.get("fingerprint") != fingerprint:
                return None
        return value

    def snapshot(self) -> dict:
        with self.lock:
            jobs = copy.deepcopy(list(self.jobs.values())[-20:])
            for job in jobs:
                if job["kind"] == "analyse" and job["result"]:
                    job["result"] = {"clip_id": job["clip_id"], "hook": job["result"]["hook"]}
            return {"jobs": jobs, "exports": copy.deepcopy(self.exports)}

    def _update(self, job: dict, **changes) -> None:
        with self.lock:
            job.update(changes)

    def _submit(self, kind: str, identifier: str, worker, options: dict | None = None) -> str:
        self.clipper.inspect_clip(identifier)
        with self.lock:
            existing = next((
                job for job in self.jobs.values()
                if job["kind"] == kind and job["clip_id"] == identifier and job["status"] in {"queued", "running"}
            ), None)
            if existing:
                return existing["id"]
            job = {
                "id": uuid4().hex, "kind": kind, "clip_id": identifier, "status": "queued",
                "progress": 0, "message": "Queued", "error": "", "result": None, "created_at": utc_now(),
            }
            self.jobs[job["id"]] = job
            self.executor.submit(self._perform, job, worker, options or {})
            return job["id"]

    def _perform(self, job: dict, worker, options: dict) -> None:
        try:
            self._update(job, status="running", message="Starting", started_at=utc_now())
            result = worker(job, options)
            self._update(job, status="done", progress=100, message="Complete", result=result, ended_at=utc_now())
        except Exception as error:
            self._update(job, status="failed", message="Needs attention", error=str(error)[-3000:], ended_at=utc_now())

    def analyse(self, identifier: str, force: bool = False) -> str:
        require_tools("ffmpeg", "ffprobe")
        return self._submit("analyse", identifier, self._analyse, {"force": force})

    def _analyse(self, job: dict, options: dict) -> dict:
        cached = self.get_analysis(job["clip_id"])
        if cached and not options.get("force"):
            return cached
        source, metadata, moment = self.clipper.inspect_clip(job["clip_id"])
        if not metadata["has_audio"]:
            raise ValueError("This clip has no audio track. Select a clip with speech.")
        if metadata["duration"] < 44.95:
            raise ValueError(f"This clip is {metadata['duration']:.1f}s long. Select a clip of at least 45 seconds.")
        analysis_path = self._analysis_path(job["clip_id"])
        wav_path = analysis_path.with_name(f"{analysis_path.stem}-{source.stat().st_size}-{source.stat().st_mtime_ns}.wav")
        if not wav_path.exists():
            self._update(job, progress=5, message="Extracting local audio")
            run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                "-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path),
            ])
        self._update(job, progress=15, message="Transcribing speech locally")
        transcript = transcribe(wav_path, self.root)
        if not transcript["words"]:
            raise ValueError("Whisper detected no timed speech. Select a clip with audible speech.")
        self._update(job, progress=85, message="Selecting a hook and reaction segment")
        energy = energy_windows(wav_path)
        segment = suggested_segment(metadata["duration"], transcript["words"], energy, moment)
        analysis = {
            **transcript, "clip_id": job["clip_id"], "created_at": utc_now(),
            "fingerprint": [source.stat().st_size, source.stat().st_mtime_ns],
            "energy": energy, "segment": segment,
            "hook": suggested_hook(transcript["words"], segment["start"], segment["duration"]),
            "spike": (moment or {}).get("spike"), "chat_sample": (moment or {}).get("chat_sample", []),
            "audio_file": str(wav_path),
        }
        write_json(self._analysis_path(job["clip_id"]), analysis)
        return analysis

    def plan(self, identifier: str, options: dict) -> dict:
        _, metadata, _ = self.clipper.inspect_clip(identifier)
        analysis = self.get_analysis(identifier)
        if not analysis:
            raise ValueError("Analyse this clip before creating its edit plan.")
        return build_plan(metadata, analysis, options, self.root)

    def export(self, identifier: str, options: dict) -> str:
        require_tools("ffmpeg", "ffprobe")
        self.plan(identifier, options)
        return self._submit("export", identifier, self._export, copy.deepcopy(options))

    def _export(self, job: dict, options: dict) -> dict:
        source, metadata, _ = self.clipper.inspect_clip(job["clip_id"])
        plan = self.plan(job["clip_id"], options)
        temporary = self.clipper.work_root / ("export-" + job["id"])
        temporary.mkdir(parents=True, exist_ok=True)
        fonts = temporary / "fonts"
        fonts.mkdir(exist_ok=True)
        for folder in (APP_DIR / "static" / "fonts", self.root / "fonts"):
            if folder.is_dir():
                for font in folder.glob("*.ttf"):
                    if not (fonts / font.name).exists():
                        shutil.copy2(font, fonts / font.name)
        write_ass(temporary / "captions.ass", plan)
        clip_name = source.stem.removeprefix(metadata["streamer"] + "-")
        output = unique_path(self.clipper.exports_root / f"{metadata['streamer']}-{clip_name}-reel-1080x1920.mp4")
        timeline_path = output.with_suffix(".json")
        assets = self.clipper.exports_root / "media"
        assets.mkdir(exist_ok=True)
        asset_key = f"{job['clip_id']}:{source.stat().st_size}:{source.stat().st_mtime_ns}"
        asset_name = slug(source.stem) + "-" + hashlib.sha256(asset_key.encode()).hexdigest()[:8] + source.suffix
        asset = assets / asset_name
        try:
            self._update(job, progress=2, message="Saving source media and the JSON timeline")
            if not asset.exists():
                with asset.open("xb") as target, source.open("rb") as original:
                    shutil.copyfileobj(original, target, length=1024 * 1024)
            elif asset.stat().st_size != source.stat().st_size:
                asset = unique_path(asset)
                shutil.copy2(source, asset)
            plan["media"][0]["src"] = "/media/" + asset.name
            plan["whatdaclip"]["output_file"] = output.name
            plan["whatdaclip"]["status"] = "encoding"
            write_json(timeline_path, plan)
            rendered = temporary / "render.mp4"
            command = export_command(source, rendered, plan)
            with (temporary / "ffmpeg.log").open("x", encoding="utf-8") as log:
                process = subprocess.Popen(
                    command, cwd=temporary, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=log, text=True, encoding="utf-8", errors="replace", **HIDDEN_PROCESS,
                )
                with self.lock:
                    self.process = process
                for line in process.stdout:
                    if self.closing and process.poll() is None:
                        process.terminate()
                    key, _, value = line.strip().partition("=")
                    if key == "out_time_us":
                        try:
                            seconds = int(value) / 1_000_000
                            progress = max(3, min(97, 3 + seconds / plan["whatdaclip"]["segment"]["duration"] * 94))
                            self._update(job, progress=round(progress, 1), message="Encoding the reel")
                        except ValueError:
                            pass
                code = process.wait()
                with self.lock:
                    self.process = None
            if code:
                message = (temporary / "ffmpeg.log").read_text(encoding="utf-8", errors="replace")[-3000:]
                raise RuntimeError("ffmpeg export failed. " + message)
            info = probe(rendered)
            if (info["width"], info["height"]) != (WIDTH, HEIGHT) or abs(info["fps"] - FPS) > 0.02:
                raise RuntimeError("The output failed its 1080×1920 at 60fps verification.")
            if abs(info["duration"] - plan["whatdaclip"]["segment"]["duration"]) > 0.15:
                raise RuntimeError("The output duration does not match the edit plan.")
            self._update(job, progress=98, message="Verifying and saving the finished file")
            commit_new_file(rendered, output)
            plan["whatdaclip"].update({"status": "complete", "output": info})
            write_json(timeline_path, plan)
            result = {
                **info, "id": media_id(output, self.root), "filename": output.name,
                "path": str(output), "plan_path": str(timeline_path), "created_at": utc_now(),
                "captions_burned_in": True, "complete_source_frame": True,
            }
            with self.lock:
                self.exports.insert(0, result)
                write_json(self.root / "export-history.json", self.exports)
            return result
        except Exception as error:
            plan["whatdaclip"].update({"status": "failed", "error": str(error)[-1500:]})
            write_json(timeline_path, plan)
            raise
        finally:
            safe_work_cleanup(temporary, self.clipper.work_root)
