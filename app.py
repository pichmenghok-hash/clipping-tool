"""Clipping tool: load a video (URL or local file), mark clips, export them
as regular or vertical (Shorts) videos. Runs locally at http://127.0.0.1:5000
"""
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import uuid
import webbrowser
from pathlib import Path

import imageio_ffmpeg
import numpy as np
from flask import Flask, abort, jsonify, request, send_from_directory

ROOT = Path(__file__).parent
SOURCES = ROOT / "sources"
CLIPS = ROOT / "clips"
SOURCES.mkdir(exist_ok=True)
CLIPS.mkdir(exist_ok=True)
FOLDERS = {"sources": SOURCES, "clips": CLIPS}

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["PORT"] = 5000


@app.before_request
def local_only():
    """Only answer requests that really come from this tool's own page.
    Blocks other websites open in the browser from driving the tool."""
    port = app.config["PORT"]
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if request.host not in hosts:
        abort(403)
    origin = request.headers.get("Origin")
    if origin and origin not in {f"http://{h}" for h in hosts}:
        abort(403)


# ---------------------------------------------------------------- jobs
JOBS = {}


def start_job(fn, *args):
    job_id = uuid.uuid4().hex[:12]
    job = {"status": "running", "progress": 0, "message": "", "result": None}
    JOBS[job_id] = job

    def run():
        try:
            job["result"] = fn(job, *args)
            job["status"] = "done"
            job["progress"] = 100
        except Exception as e:  # surfaced to the UI
            job["status"] = "error"
            job["message"] = str(e)[-600:]

    threading.Thread(target=run, daemon=True).start()
    return job_id


def safe_name(text, fallback="clip"):
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", text or "").strip().strip(".")
    text = re.sub(r"\s+", " ", text)[:80]
    return text or fallback


def source_path(name):
    path = SOURCES / os.path.basename(name or "")
    if not path.is_file():
        raise FileNotFoundError(f"Source not found: {name}")
    return path


def unique_path(folder, stem, ext):
    path = folder / f"{stem}{ext}"
    n = 2
    while path.exists():
        path = folder / f"{stem} ({n}){ext}"
        n += 1
    return path


def probe_duration(src):
    """Length of a video in seconds, or 0 if it can't be read."""
    proc = subprocess.run([FFMPEG, "-hide_banner", "-i", str(src)],
                          capture_output=True, text=True, errors="replace",
                          creationflags=NO_WINDOW)
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
    if not m:
        return 0.0
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])


# ------------------------------------------------------------ download
def download_job(job, url):
    import yt_dlp

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                job["progress"] = round(d.get("downloaded_bytes", 0) / total * 95)
        elif d.get("status") == "finished":
            job["message"] = "Merging..."

    opts = {
        # H.264 + AAC so the browser can play it back for marking clips
        "format": "bv*[vcodec^=avc1][height<=1080]+ba[ext=m4a]/b[ext=mp4]/b",
        "merge_output_format": "mp4",
        "outtmpl": str(SOURCES / "%(title).70s [%(id)s].%(ext)s"),
        "ffmpeg_location": FFMPEG,
        "noplaylist": True,
        "windowsfilenames": True,
        "progress_hooks": [hook],
        "quiet": True,
        "no_warnings": True,
    }
    has_node = bool(shutil.which("node"))
    if has_node:
        opts["js_runtimes"] = {"node": {}}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            path = Path(info.get("requested_downloads", [{}])[0].get("filepath")
                        or ydl.prepare_filename(info))
    except Exception as e:
        hint = (" — If this site worked before, close the tool and start it again "
                "with run.bat: it updates the downloader on every start.")
        if not has_node:
            hint += " Some YouTube videos also need Node.js installed (nodejs.org)."
        raise RuntimeError(re.sub(r"\x1b\[[0-9;]*m", "", str(e))[-350:] + hint)
    return {"name": path.name, "title": info.get("title", "")}


# ------------------------------------------------------ open local file
PICK_SCRIPT = """
import sys, tkinter as tk
from tkinter import filedialog
root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True)
path = filedialog.askopenfilename(
    title='Choose a video',
    filetypes=[('Video files', '*.mp4 *.mkv *.webm *.mov *.m4v *.avi'), ('All files', '*.*')])
sys.stdout.buffer.write((path or '').encode('utf-8'))
"""


def pick_job(job, _=None):
    """Show a normal Windows file dialog and add the chosen video WITHOUT
    copying it: the sources folder gets a hard link (a second name for the
    same data), which uses no extra disk space. Falls back to a copy when the
    file is on another drive."""
    job["message"] = "Choose a video in the window that just opened..."
    proc = subprocess.run([sys.executable, "-c", PICK_SCRIPT],
                          capture_output=True, creationflags=NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError("PICKER_UNAVAILABLE")
    chosen = proc.stdout.decode("utf-8", "replace").strip()
    if not chosen:
        return None  # cancelled
    src = Path(chosen)
    if src.suffix.lower() not in VIDEO_EXTS:
        raise RuntimeError(f"Unsupported file type: {src.suffix}")
    for existing in SOURCES.iterdir():  # already added earlier?
        if existing.is_file() and os.path.samefile(existing, src):
            return {"name": existing.name, "linked": True}
    dest = unique_path(SOURCES, safe_name(src.stem, "video"), src.suffix.lower())
    try:
        os.link(src, dest)
        return {"name": dest.name, "linked": True}
    except OSError:
        job["message"] = f"Copying {src.name} (it is on another drive)..."
        shutil.copyfile(src, dest)
        return {"name": dest.name, "linked": False}


# ---------------------------------------------------------- highlights
def read_levels(job, src):
    """Loudness of the audio in 0.1 s steps, read as a stream so even a very
    long video never has to fit in memory."""
    rate, hop = 8000, 800
    step = hop * 2  # bytes per 0.1 s of 16-bit mono
    duration = probe_duration(src)
    levels, done, pending = [], 0, b""
    with tempfile.TemporaryFile() as errf:
        proc = subprocess.Popen(
            [FFMPEG, "-v", "error", "-i", str(src), "-vn", "-ac", "1",
             "-ar", str(rate), "-f", "s16le", "-"],
            stdout=subprocess.PIPE, stderr=errf, creationflags=NO_WINDOW)
        while True:
            data = proc.stdout.read(step * 600)  # about a minute at a time
            if not data:
                break
            data = pending + data
            usable = len(data) // step * step
            pending = data[usable:]
            if usable:
                a = np.frombuffer(data[:usable], dtype=np.int16).astype(np.float32)
                levels.append(np.sqrt((a.reshape(-1, hop) ** 2).mean(axis=1)))
                done += usable // step
                if duration:
                    job["progress"] = min(95, round(done / 10 / duration * 95))
        proc.wait()
        errf.seek(0)
        err = errf.read().decode("utf-8", "replace").strip()
    if not levels:
        if "does not contain any stream" in err or "matches no streams" in err:
            raise RuntimeError("This video has no audio track, so highlights "
                               "can't be suggested. Mark the clips by hand.")
        raise RuntimeError("Could not read the audio: " + (err[-400:] or "unknown ffmpeg error"))
    return np.concatenate(levels)


def highlights_job(job, name, length, count):
    """Suggest clip candidates from the audio. A moment scores high when it
    is louder than the minute around it AND has lots of sudden bursts
    (laughing, cheering, shouting, impacts) — not just when it is loud."""
    src = source_path(name)
    db = 20 * np.log10(read_levels(job, src) + 1.0)
    seconds = len(db) // 10
    if seconds < 2:
        raise RuntimeError("The audio is too short to analyse.")
    db = db[: seconds * 10]
    loud = db.reshape(seconds, 10).mean(axis=1)
    if float(loud.max()) < 6 or float(loud.std()) < 0.05:
        raise RuntimeError("The audio track is silent, so highlights can't be "
                           "suggested. Mark the clips by hand.")
    rises = np.maximum(np.diff(db, prepend=db[0]), 0)
    burst = rises.reshape(seconds, 10).sum(axis=1)

    def local_mean(x, span):
        k = np.ones(min(span, len(x)))
        return np.convolve(x, k, "same") / np.convolve(np.ones(len(x)), k, "same")

    def z(x):
        return (x - x.mean()) / (float(x.std()) or 1.0)

    contrast = loud - local_mean(loud, 121)
    per_sec = 0.6 * z(contrast) + 0.4 * z(burst)

    length = int(max(5, min(length, seconds)))
    kernel = np.ones(length) / length
    window = np.convolve(per_sec, kernel, mode="valid")
    lift = np.convolve(contrast, kernel, mode="valid")

    picks = []
    scores = window.copy()
    for _ in range(count):
        i = int(scores.argmax())
        if not np.isfinite(scores[i]):
            break
        picks.append({"start": i, "end": i + length,
                      "score": round(float(window[i]), 2),
                      "lift": round(float(lift[i]), 1)})
        scores[max(0, i - length + 1): i + length] = -np.inf  # no overlaps
    picks.sort(key=lambda p: p["start"])

    # Is there anything to find? Steady audio (a song, even narration) has no
    # stretch that stands out, so say so instead of pretending.
    best = max((p["score"] for p in picks), default=0.0)
    weak = bool(best < 0.5 or max((p["lift"] for p in picks), default=0.0) < 2.0)
    return {"picks": picks, "weak": weak}


# -------------------------------------------------------------- export
def video_filter(fmt, crop_pos):
    if fmt == "original":  # keep the original frame
        return ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    if fmt == "vertical_blur":  # 9:16, whole frame visible on a blurred copy
        return ["-filter_complex",
                "[0:v]split[a][b];"
                "[a]scale=1080:1920:force_original_aspect_ratio=increase,"
                "crop=1080:1920,boxblur=24:4[bg];"
                # fit inside the frame whether the source is wide or very tall
                "[b]scale=1080:1920:force_original_aspect_ratio=decrease:"
                "force_divisible_by=2[fg];"
                "[bg][fg]overlay=(W-w)/2:(H-h)/2[v]",
                "-map", "[v]", "-map", "0:a?"]
    if fmt == "vertical_crop":  # 9:16, part of the frame fills the screen
        p = min(1.0, max(0.0, float(crop_pos) / 100))
        return ["-vf", "scale=1080:1920:force_original_aspect_ratio=increase,"
                       f"crop=1080:1920:(iw-1080)*{p:.3f}:(ih-1920)/2,setsar=1"]
    raise ValueError(f"Unknown format: {fmt}")


def run_ffmpeg(cmd, seconds, on_fraction):
    """Run ffmpeg, reporting how far through the clip it is (0..1)."""
    with tempfile.TemporaryFile() as errf:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf,
                                text=True, errors="replace", creationflags=NO_WINDOW)
        for line in proc.stdout:
            if line.startswith("out_time_us="):
                try:
                    on_fraction(min(1.0, int(line.split("=")[1]) / 1e6 / seconds))
                except ValueError:
                    pass  # "N/A" before the first frame
        proc.wait()
        errf.seek(0)
        err = errf.read().decode("utf-8", "replace").strip()
    return proc.returncode, err


def export_job(job, name, clips, fmt, crop_pos):
    src = source_path(name)
    filters = video_filter(fmt, crop_pos)
    out = []
    for n, clip in enumerate(clips):
        start, end = float(clip["start"]), float(clip["end"])
        if end - start < 0.5:
            raise ValueError(f"Clip {n + 1} is too short.")
        stem = safe_name(clip.get("title"), f"{safe_name(src.stem)[:50]} {int(start)}s")
        dest = unique_path(CLIPS, stem, ".mp4")
        cmd = [FFMPEG, "-y", "-v", "error", "-nostats", "-progress", "pipe:1",
               "-ss", f"{start:.3f}", "-i", str(src),
               "-t", f"{end - start:.3f}", *filters,
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
               "-movflags", "+faststart", str(dest)]

        def tick(frac, n=n):
            job["progress"] = round((n + frac) / len(clips) * 100)
            job["message"] = (f"Exporting clip {n + 1} of {len(clips)}... "
                              f"{round(frac * 100)}%")

        tick(0)
        code, err = run_ffmpeg(cmd, end - start, tick)
        if code != 0:
            dest.unlink(missing_ok=True)
            raise RuntimeError(err or "ffmpeg failed")
        out.append(dest.name)
    return out


# -------------------------------------------------------------- routes
def list_videos(folder):
    files = [p for p in folder.iterdir() if p.suffix.lower() in VIDEO_EXTS]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for p in files:
        st = p.stat()
        # linked = shares its data with the original file, costs no disk space
        out.append({"name": p.name, "size": st.st_size, "linked": st.st_nlink > 1})
    return out


@app.get("/")
def index():
    return app.send_static_file("index.html")


@app.get("/api/sources")
def api_sources():
    return jsonify(list_videos(SOURCES))


@app.get("/api/clips")
def api_clips():
    return jsonify(list_videos(CLIPS))


@app.post("/api/download")
def api_download():
    url = (request.json or {}).get("url", "").strip()
    if not re.match(r"^https?://", url):
        return jsonify(error="Enter a full video URL (https://...)"), 400
    return jsonify(job=start_job(download_job, url))


@app.post("/api/pick")
def api_pick():
    return jsonify(job=start_job(pick_job))


@app.post("/api/upload")  # fallback when the file dialog can't be shown
def api_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="No file"), 400
    ext = Path(f.filename).suffix.lower()
    if ext not in VIDEO_EXTS:
        return jsonify(error=f"Unsupported file type: {ext}"), 400
    dest = unique_path(SOURCES, safe_name(Path(f.filename).stem, "video"), ext)
    f.save(dest)
    return jsonify(name=dest.name)


@app.post("/api/delete")
def api_delete():
    d = request.json or {}
    folder = FOLDERS.get(d.get("kind"))
    if not folder:
        abort(404)
    path = folder / os.path.basename(d.get("name") or "")
    if not path.is_file() or path.suffix.lower() not in VIDEO_EXTS:
        return jsonify(error="File not found"), 404
    try:
        path.unlink()
    except PermissionError:
        return jsonify(error="That file is in use right now — wait a moment and try again."), 409
    return jsonify(ok=True)


@app.post("/api/highlights")
def api_highlights():
    d = request.json or {}
    source_path(d.get("name"))
    return jsonify(job=start_job(highlights_job, d["name"],
                                 int(d.get("length", 30)), int(d.get("count", 5))))


@app.post("/api/export")
def api_export():
    d = request.json or {}
    source_path(d.get("name"))
    if not d.get("clips"):
        return jsonify(error="No clips to export"), 400
    try:
        crop_pos = float(d.get("crop_pos", 50))
        video_filter(d.get("format", "vertical_blur"), crop_pos)
    except (TypeError, ValueError) as e:
        return jsonify(error=str(e)), 400
    return jsonify(job=start_job(export_job, d["name"], d["clips"],
                                 d.get("format", "vertical_blur"), crop_pos))


@app.get("/api/jobs/<job_id>")
def api_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        abort(404)
    return jsonify(job)


@app.post("/api/open-clips")
def api_open_clips():
    os.startfile(CLIPS)  # Windows: open the folder in Explorer
    return jsonify(ok=True)


@app.get("/media/<kind>/<path:name>")
def media(kind, name):
    folder = FOLDERS.get(kind)
    if not folder:
        abort(404)
    return send_from_directory(folder, name, conditional=True)


@app.errorhandler(FileNotFoundError)
def not_found(e):
    return jsonify(error=str(e)), 404


def free_port(first=5000, tries=20):
    """First free port from 5000 up, so a busy port doesn't stop the tool."""
    for port in range(first, first + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"No free port between {first} and {first + tries - 1}.")


if __name__ == "__main__":
    port = app.config["PORT"] = free_port()
    url = f"http://127.0.0.1:{port}"
    print(f"Clipping tool running at {url}  (Ctrl+C to stop)")
    if not os.environ.get("CLIPTOOL_NO_BROWSER"):
        threading.Timer(1.0, webbrowser.open, [url]).start()
    # 127.0.0.1 only: reachable from this PC, never from the network
    app.run(host="127.0.0.1", port=port, threaded=True)
