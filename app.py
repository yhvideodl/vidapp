import ipaddress
import os
import re
import shutil
import socket
import threading
import time
import urllib.parse
import uuid

import yt_dlp
from flask import Flask, jsonify, request, send_file

APP_DIR = os.path.dirname(os.path.abspath(__file__))
JOBS_DIR = os.environ.get("JOBS_DIR", "/tmp/vidjobs")
MAX_DURATION = int(os.environ.get("MAX_DURATION", "1800"))
MAX_BYTES = int(float(os.environ.get("MAX_FILESIZE_MB", "300")) * 1024 * 1024)
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "2"))
JOB_TTL = int(os.environ.get("JOB_TTL", "1800"))
PER_IP_LIMIT = int(os.environ.get("PER_IP_LIMIT", "15"))
PER_IP_WINDOW = 3600

os.makedirs(JOBS_DIR, exist_ok=True)

app = Flask(__name__, static_folder=None)

jobs = {}
jobs_lock = threading.Lock()
ip_hits = {}
ip_lock = threading.Lock()
sem = threading.Semaphore(MAX_CONCURRENT)

QUALITIES = {
    "best": "أفضل جودة",
    "1080": "1080p",
    "720": "720p",
    "480": "480p",
    "360": "360p",
    "audio": "صوت MP3",
}

FORMATS = {
    "best": "bv*+ba/b",
    "1080": "bv*[height<=1080]+ba/b[height<=1080]",
    "720": "bv*[height<=720]+ba/b[height<=720]",
    "480": "bv*[height<=480]+ba/b[height<=480]",
    "360": "bv*[height<=360]+ba/b[height<=360]",
    "audio": "ba/b",
}


class LimitError(Exception):
    pass


def base_opts():
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "socket_timeout": 25,
        "retries": 2,
        "extractor_retries": 2,
        "ignoreerrors": False,
        "cachedir": False,
    }


def url_ok(raw):
    raw = (raw or "").strip()
    if not raw:
        return None, "empty"
    if len(raw) > 2048:
        return None, "long"
    if not re.match(r"^https?://", raw, re.I):
        return None, "scheme"
    try:
        p = urllib.parse.urlparse(raw)
        host = p.hostname
    except Exception:
        return None, "host"
    if not host:
        return None, "host"
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return None, "dns"
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except Exception:
            return None, "host"
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return None, "private"
    return raw, None


def rate_ok(ip):
    now = time.time()
    with ip_lock:
        hits = [t for t in ip_hits.get(ip, []) if now - t < PER_IP_WINDOW]
        if len(hits) >= PER_IP_LIMIT:
            ip_hits[ip] = hits
            return False
        hits.append(now)
        ip_hits[ip] = hits
    return True


AR_ERRORS = [
    (r"sign in to confirm|not a bot|bot", "الموقع رافض التحميل من سيرفر الاستضافة (بيطلب تسجيل دخول/كابتشا). ده مش عيب في اللينك."),
    (r"failed to extract any player response|unable to extract yt initial|player response",
     "يوتيوب بيمنع التحميل من سيرفرات الاستضافة (بيدوّر على تسجيل دخول حقيقي). اللينك سليم، بس السيرفر محجوب."),
    (r"only works when logged-in|login required to access|logged-in", "الموقع ده بيطلب تسجيل دخول عشان ينزّل الفيديو."),
    (r"login required|requires authentication|private video|not available in your country|members-only",
     "الفيديو محتاج تسجيل دخول أو مش متاح للعامة."),
    (r"unsupported url|no suitable info extractor", "الموقع ده مش مدعوم أو اللينك مش لينك فيديو."),
    (r"video unavailable|has been removed|404|not found|does not exist|deleted",
     "الفيديو مش موجود أو اتحذف."),
    (r"timed out|timeout|connection|temporary failure|network", "مشكلة شبكة وقت التحميل. جرب تاني."),
    (r"requested format is not available|no video formats", "الجودة اللي اخترتها مش متاحة للفيديو ده."),
]


def ar_error(msg):
    low = (msg or "").lower()
    for pat, ar in AR_ERRORS:
        if re.search(pat, low):
            return ar
    return "حصل خطأ وقت التحميل."


def clean_url(raw):
    raw = raw.strip()
    if " " in raw:
        for part in raw.split():
            if re.match(r"^https?://", part, re.I):
                return part
    return raw


def probe(url):
    """Extract metadata without downloading."""
    with yt_dlp.YoutubeDL(base_opts()) as ydl:
        info = ydl.extract_info(url, download=False)
    if info and info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if entries:
            info = entries[0]
    return info


def pick_thumb(info):
    th = info.get("thumbnail")
    if th:
        return th
    thumbs = info.get("thumbnails") or []
    for t in reversed(thumbs):
        if t.get("url"):
            return t["url"]
    return None


def human(n):
    if not n:
        return None
    n = float(n)
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return "%d %s" % (n, unit)
        n /= 1024.0
    return "%.1f TB" % n


@app.route("/")
def index():
    return send_file(os.path.join(APP_DIR, "index.html"))


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "ytdlp": yt_dlp.version.__version__})


@app.route("/api/analyze", methods=["POST"])
def analyze():
    data = request.get_json(silent=True) or {}
    raw = clean_url(data.get("url") or "")
    url, err = url_ok(raw)
    if err == "empty":
        return jsonify({"ok": False, "error": "حط لينك الأول."})
    if err == "scheme":
        return jsonify({"ok": False, "error": "اللينك لازم يبدأ بـ http أو https."})
    if err:
        return jsonify({"ok": False, "error": "اللينك ده مش صالح."})

    try:
        info = probe(url)
    except Exception as exc:
        msg = str(exc)
        return jsonify({"ok": False, "error": ar_error(msg), "raw": msg[:400]})

    duration = info.get("duration")
    if duration and duration > MAX_DURATION:
        return jsonify({
            "ok": False,
            "error": "الفيديو أطول من %d دقيقة، وده أكبر من الحد المسموح." % (MAX_DURATION // 60),
        })

    qualities = []
    for key, label in QUALITIES.items():
        qualities.append({"key": key, "label": label})

    return jsonify({
        "ok": True,
        "title": (info.get("title") or "فيديو")[:180],
        "thumbnail": pick_thumb(info),
        "duration": duration,
        "uploader": info.get("uploader") or info.get("channel") or None,
        "source": info.get("extractor_key") or info.get("extractor") or "",
        "webpage_url": info.get("webpage_url") or url,
        "size": human(info.get("filesize") or info.get("filesize_approx")),
        "qualities": qualities,
    })


def run_job(job_id, url, quality):
    job = jobs[job_id]
    if not sem.acquire(blocking=False):
        job["state"] = "queued"
        sem.acquire()
    job["state"] = "starting"
    job["started"] = time.time()
    outdir = job["dir"]

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            if done > MAX_BYTES:
                raise LimitError("size")
            if total:
                job["progress"] = min(94, int(done * 100 / total))
                job["total"] = human(total)
            job["downloaded"] = human(done)
            job["speed"] = human(d.get("speed")) + "/s" if d.get("speed") else None
            job["eta"] = d.get("eta")
            job["state"] = "downloading"
        elif d.get("status") == "finished":
            job["state"] = "processing"
            job["progress"] = 95
            job["speed"] = None

    opts = base_opts()
    opts.update({
        "format": FORMATS.get(quality, FORMATS["best"]),
        "outtmpl": os.path.join(outdir, "%(title).80s.%(ext)s"),
        "merge_output_format": "mp4",
        "max_filesize": MAX_BYTES,
        "progress_hooks": [hook],
        "concurrent_fragment_downloads": 4,
        "overwrites": True,
        "restrictfilenames": False,
        "windowsfilenames": True,
    })
    if quality == "audio":
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)
        files = []
        for name in os.listdir(outdir):
            path = os.path.join(outdir, name)
            if os.path.isfile(path) and not name.endswith((".part", ".ytdl", ".temp")):
                files.append((os.path.getsize(path), path))
        if not files:
            raise RuntimeError("no output file produced")
        files.sort()
        size, path = files[-1]
        if size > MAX_BYTES:
            raise LimitError("size")
        job["file"] = path
        job["filename"] = os.path.basename(path)
        job["size"] = human(size)
        job["progress"] = 100
        job["state"] = "done"
        job["finished"] = time.time()
    except LimitError:
        job["state"] = "error"
        job["error"] = "الملف أكبر من الحد المسموح (%d ميجا). جرب جودة أقل." % (MAX_BYTES // (1024 * 1024))
    except Exception as exc:
        msg = str(exc)
        job["state"] = "error"
        job["error"] = ar_error(msg)
        job["raw"] = msg[:400]
    finally:
        try:
            sem.release()
        except Exception:
            pass


@app.route("/api/start", methods=["POST"])
def start():
    data = request.get_json(silent=True) or {}
    raw = clean_url(data.get("url") or "")
    quality = data.get("quality") or "best"
    if quality not in FORMATS:
        quality = "best"
    url, err = url_ok(raw)
    if err:
        return jsonify({"ok": False, "error": "اللينك ده مش صالح."})
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
    if not rate_ok(ip):
        return jsonify({"ok": False, "error": "وصلت للحد الأقصى من التحميلات في الساعة. جرب بعد شوية."})

    job_id = uuid.uuid4().hex[:16]
    jobdir = os.path.join(JOBS_DIR, job_id)
    os.makedirs(jobdir, exist_ok=True)
    jobs[job_id] = {
        "id": job_id,
        "url": url,
        "quality": quality,
        "state": "queued",
        "progress": 0,
        "dir": jobdir,
        "created": time.time(),
    }
    threading.Thread(target=run_job, args=(job_id, url, quality), daemon=True).start()
    return jsonify({"ok": True, "job_id": job_id})


@app.route("/api/progress/<job_id>")
def progress(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "التحميل ده خلص أو انتهت صلاحيته."})
    out = {
        "ok": True,
        "state": job["state"],
        "progress": job.get("progress", 0),
        "downloaded": job.get("downloaded"),
        "total": job.get("total"),
        "speed": job.get("speed"),
        "eta": job.get("eta"),
        "size": job.get("size"),
        "filename": job.get("filename"),
        "error": job.get("error"),
        "raw": job.get("raw"),
    }
    return jsonify(out)


@app.route("/file/<job_id>")
def file(job_id):
    job = jobs.get(job_id)
    if not job or job.get("state") != "done" or not job.get("file"):
        return "Not ready", 404
    if not os.path.exists(job["file"]):
        return "Expired", 404
    return send_file(job["file"], as_attachment=True,
                     download_name=job.get("filename") or "video.mp4",
                     conditional=True)


def cleaner():
    while True:
        time.sleep(60)
        now = time.time()
        with jobs_lock:
            for jid, job in list(jobs.items()):
                age = now - job.get("created", now)
                if age > JOB_TTL and job["state"] in ("done", "error"):
                    shutil.rmtree(job["dir"], ignore_errors=True)
                    jobs.pop(jid, None)
        # hard cap on disk usage
        try:
            dirs = []
            for name in os.listdir(JOBS_DIR):
                path = os.path.join(JOBS_DIR, name)
                if os.path.isdir(path):
                    dirs.append((os.path.getmtime(path), path))
            dirs.sort()
            total = 0
            for _, path in dirs:
                for root, _, fnames in os.walk(path):
                    for f in fnames:
                        try:
                            total += os.path.getsize(os.path.join(root, f))
                        except OSError:
                            pass
            for _, path in dirs:
                if total <= 3 * 1024 ** 3:
                    break
                for root, _, fnames in os.walk(path):
                    for f in fnames:
                        try:
                            total -= os.path.getsize(os.path.join(root, f))
                        except OSError:
                            pass
                shutil.rmtree(path, ignore_errors=True)
        except Exception:
            pass


threading.Thread(target=cleaner, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "7860")), threaded=True)
