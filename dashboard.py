#!/usr/bin/env python3
"""Story Vault - control dashboard for the IG story downloader.

Optional extras (thumbnails):  apt install python3-pil ffmpeg
Environment: IG_BASE, DASH_HOST, DASH_PORT, DASH_PASSWORD
"""
import base64
import collections
import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import re
import shutil
import signal
import sqlite3
import tarfile
import io
import uuid
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

try:
    from PIL import Image, ImageOps
    PIL_OK = True
except Exception:  # Pillow not installed -> thumbnails fall back to originals
    PIL_OK = False

BASE = Path(os.environ.get("IG_BASE", "/root/ig-downloader"))
TARGETS = BASE / "targets.txt"
CONFIG_DIR = BASE / "config"
COOKIES = CONFIG_DIR / "cookies.txt"
SETTINGS_FILE = CONFIG_DIR / "dashboard.json"
STATE_FILE = CONFIG_DIR / "dashboard-state.json"
LOG_FILE = BASE / "stories-23h.log"
DOWNLOADS = BASE / "downloads" / "instagram"
THUMBS = BASE / ".cache" / "thumbs"
RUN_SCRIPT = BASE / "run-23h.sh"
GDL_SCRIPT = BASE / "download-stories-gdl.sh"
KILL_DUP_SCRIPT = BASE / "kill-dup-run.sh"
ENV_FILE = Path(os.environ.get("DASH_ENV_FILE", "/root/.env"))
SENT_FILE = BASE / "sent_to_discord_ig.txt"
ARCHIVE_DB = BASE / "archive.sqlite"



def _early_env(path):
    """Minimal .env reader so DASH_* can live in /root/.env (process environment still wins)."""
    out = {}
    try:
        for raw in path.read_text(errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            elif " #" in v:
                v = v.split(" #", 1)[0].strip()
            out[k.strip()] = v
    except OSError:
        pass
    return out


_ENV0 = _early_env(ENV_FILE)


def _conf(key, default=""):
    return os.environ.get(key) or _ENV0.get(key) or default


def _listen_host(raw):
    """DASH_HOST is the address to LISTEN on. A domain name here is a common mistake - fall back safely."""
    raw = (raw or "0.0.0.0").strip()
    raw = re.sub(r"^https?://", "", raw).split("/")[0]
    if raw in ("localhost", "0.0.0.0", "::", "127.0.0.1"):
        return raw if raw != "localhost" else "127.0.0.1", None
    if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", raw) or ":" in raw:
        return raw, None
    return "0.0.0.0", (f"DASH_HOST={raw!r} looks like a domain name. DASH_HOST is the address the dashboard "
                       f"listens on (use 127.0.0.1 behind a Cloudflare tunnel, or 0.0.0.0 for your LAN) - "
                       f"listening on 0.0.0.0 instead.")


HOST, HOST_WARNING = _listen_host(_conf("DASH_HOST", "0.0.0.0"))
try:
    PORT = int(_conf("DASH_PORT", "8765"))
except ValueError:
    PORT = 8765
# Set DASH_PASSWORD (here or in /root/.env) to require HTTP Basic auth (any username).
PASSWORD = _conf("DASH_PASSWORD", "")

FFMPEG = shutil.which("ffmpeg")
HOSTNAME = os.uname().nodename
MB = 1024 * 1024

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")

SCRIPTS_TO_CHECK = [
    "run-23h.sh",
    "run-stories-gdl-23h.sh",
    "download-stories-gdl.sh",
    "download-stories.sh",
    "check-dup-run.sh",
    "check-dup-all.sh",
    "kill-dup-run.sh",
    "check-targets.sh",
    "cleaner.sh",
    "cleaner-discord.sh",
    "insta-sender-discord.sh",
    "insta-sender.sh",
]

SHELLS = {"sh", "bash", "dash", "zsh"}
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
RUN_LINE_RE = re.compile(r"Running download-stories-gdl\.sh for @?([A-Za-z0-9._]+)")
LINE_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")
# Structured markers the scripts can print (see README in the delivery notes):
#   CYCLE_START / CYCLE_END / USER_START <user> / USER_DONE <user> files=N status=ok|empty|notfound|private|error
CYCLE_START_RE = re.compile(r"\bCYCLE_START\b")
CYCLE_END_RE = re.compile(r"\bCYCLE_END\b")
USER_START_RE = re.compile(r"\bUSER_START\s+@?([A-Za-z0-9._]+)")
USER_DONE_RE = re.compile(r"\bUSER_DONE\s+@?([A-Za-z0-9._]+)(.*)$")
KV_RE = re.compile(r"(\w+)=(\"[^\"]*\"|\S+)")
DOWNLOAD_SCAN_TTL = 15
CYCLE_IDLE_GAP = 180          # seconds without a gdl worker before a cycle counts as finished
OVERDUE_GRACE = 2 * 3600
MAX_CLEANUP = 5000
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}
VIDEO_EXT = {".mp4", ".webm", ".mov", ".m4v"}
mimetypes.add_type("video/mp4", ".m4v")
mimetypes.add_type("image/webp", ".webp")

AUTH_PATTERNS = ["redirect to home page", "unauthorized", "login required", "login_required",
                 "logged out", "sessionid expired", "checkpoint", "challenge_required"]


# ================================================================ small helpers

def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def sh(cmd, timeout=30):
    try:
        return subprocess.run(cmd, shell=True, text=True, capture_output=True, timeout=timeout).stdout.strip()
    except subprocess.TimeoutExpired:
        return "Command timed out."


def owner_of(rel):
    parts = rel.split(os.sep)
    return parts[0] if len(parts) > 1 else "-"


def media_kind(name):
    ext = os.path.splitext(name)[1].lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    return None


# ================================================================ settings & state

DEFAULT_SETTINGS = {
    "tg_token": "",
    "tg_chat": "",
    "alert_session": True,
    "alert_overdue": True,
    "alert_duplicates": True,
    "alert_disk": True,
    "alert_cycle_summary": False,
    "alert_skip": True,
    "alert_discord": False,
    "discord_webhook": "",
    "auto_skip_notfound": True,
    "disk_alert_pct": 90,
    "retention_days": 0,
    "disk_max_pct": 0,
    "log_max_mb": 20,
    "log_keep": 3,
    "cycle_hours": 23,
    "next_from": "start",   # does run-23h.sh count 23h from the start or the end of the last run?
    "session_check_hours": 6,
    "retention_require_sent": True,
    "alert_board": True,
    "temp_alert_c": 80,
    "rate_backoff": True,
    "rate_pause_after": 2,
    "rate_pause_minutes": 30,
    "alert_rate": True,
    "backup_enabled": True,
    "backup_hour": 3,
    "backup_keep": 7,
    "backup_dir": "",
}
INT_LIMITS = {
    "disk_alert_pct": (50, 100), "retention_days": (0, 3650), "disk_max_pct": (0, 99),
    "log_max_mb": (0, 2048), "log_keep": (0, 20), "cycle_hours": (1, 168),
    "session_check_hours": (0, 48), "temp_alert_c": (50, 110), "rate_pause_after": (1, 20),
    "rate_pause_minutes": (5, 240), "backup_hour": (0, 23), "backup_keep": (1, 60),
}
BOOL_KEYS = {"alert_session", "alert_overdue", "alert_duplicates", "alert_disk", "alert_cycle_summary",
            "alert_skip", "auto_skip_notfound", "alert_discord", "retention_require_sent",
            "alert_board", "rate_backoff", "alert_rate", "backup_enabled"}


class Settings:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {**DEFAULT_SETTINGS, **read_json(SETTINGS_FILE, {})}

    def get(self, key):
        with self.lock:
            return self.data.get(key, DEFAULT_SETTINGS.get(key))

    def public(self):
        with self.lock:
            d = dict(self.data)
        tok = d.pop("tg_token", "")
        hook = d.pop("discord_webhook", "")
        d["tg_token_hint"] = ("..." + tok[-4:]) if tok else ""
        d["discord_hint"] = ("..." + hook[-6:]) if hook else ""
        c = alert_creds()
        d["tg_configured"] = bool(c["tg_token"] and c["tg_chat"])
        d["tg_source"] = c["tg_source"]
        d["discord_configured"] = bool(c["discord"])
        d["discord_source"] = c["discord_source"]
        d["env_file"] = str(ENV_FILE)
        d["env_keys"] = c["env_keys"]
        return d

    def update(self, body):
        changes = {}
        for k, (lo, hi) in INT_LIMITS.items():
            if k in body:
                try:
                    v = int(body[k])
                except (TypeError, ValueError):
                    raise ValueError(f"{k} must be a number")
                changes[k] = max(lo, min(hi, v))
        for k in BOOL_KEYS:
            if k in body:
                changes[k] = bool(body[k])
        if body.get("next_from") in ("start", "end"):
            changes["next_from"] = body["next_from"]
        if "tg_chat" in body:
            chat = str(body["tg_chat"]).strip()
            if chat and not re.match(r"^(-?\d{1,20}|@[A-Za-z0-9_]{4,64})$", chat):
                raise ValueError("Chat ID should be a number (e.g. 123456789 or -100...) or @channelname")
            changes["tg_chat"] = chat
        tok = str(body.get("tg_token", "")).strip()
        if tok:
            if not re.match(r"^\d{5,15}:[A-Za-z0-9_-]{20,}$", tok):
                raise ValueError("That doesn't look like a bot token (123456:ABC...)")
            changes["tg_token"] = tok
        if "discord_webhook" in body:
            hook = str(body["discord_webhook"]).strip()
            if hook and not re.match(r"^https://(discord(app)?\.com|ptb\.discord\.com|canary\.discord\.com)/api/webhooks/\d+/[\w-]+$", hook):
                raise ValueError("That doesn't look like a Discord webhook URL")
            changes["discord_webhook"] = hook
        if "backup_dir" in body:
            bd = str(body["backup_dir"]).strip()
            if bd and (not bd.startswith("/") or ".." in bd.split("/")):
                raise ValueError("Backup folder must be an absolute path, e.g. /mnt/usb/ig-backups")
            changes["backup_dir"] = bd.rstrip("/")
        if body.get("tg_clear"):
            changes["tg_token"] = ""
            changes["tg_chat"] = ""
        with self.lock:
            self.data.update(changes)
            write_json_private(SETTINGS_FILE, self.data)


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"cycles": [], "user_errors": {}, "alert_sent": {}, "tg_last": None, "cleanup_last": None}
        self.data.update(read_json(STATE_FILE, {}))

    def save(self):
        with self.lock:
            snap = json.loads(json.dumps(self.data))
        try:
            write_json_private(STATE_FILE, snap)
        except OSError:
            pass

    def get(self, key, default=None):
        with self.lock:
            return self.data.get(key, default)

    def set(self, key, value, save=True):
        with self.lock:
            self.data[key] = value
        if save:
            self.save()


SETTINGS = Settings()
STATE = State()
_req = threading.local()   # per-request info (client IP) for the action history


def record(action, detail="", source=None):
    """Append to the action history shown in the dashboard."""
    if source is None:
        ip = getattr(_req, "ip", None)
        source = f"dashboard {ip}" if ip else "system"
    hist = STATE.get("history", []) or []
    hist.append({"ts": time.time(), "action": action, "detail": str(detail)[:300], "source": source})
    STATE.set("history", hist[-500:])


def favorites():
    return set(STATE.get("favorites", []) or [])


def set_favorite(rel, on):
    rel = rel.replace(os.sep, "/")
    favs = favorites()
    if on:
        if not resolve_media(rel):
            return False
        favs.add(rel)
    else:
        favs.discard(rel)
    STATE.set("favorites", sorted(favs))
    return True


# ================================================================ telegram

_env_cache = {"mtime": None, "data": {}}


def read_env_file():
    """Parse KEY=VALUE lines from /root/.env (cached until the file changes)."""
    try:
        mtime = ENV_FILE.stat().st_mtime
    except OSError:
        return {}
    if _env_cache["mtime"] == mtime:
        return _env_cache["data"]
    data = {}
    try:
        for raw in ENV_FILE.read_text(errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            elif " #" in v:
                v = v.split(" #", 1)[0].strip()
            data[k.strip()] = v
    except OSError:
        return {}
    _env_cache.update(mtime=mtime, data=data)
    return data


def _env_pick(env, must, prefer, fallback=(), exclude=()):
    """Find a key containing every `must` word; keys with a `prefer` word win over `fallback` ones."""
    for group in (prefer, fallback):
        for k, v in env.items():
            ku = k.upper()
            if (v and all(m in ku for m in must) and any(a in ku for a in group)
                    and not any(x in ku for x in exclude)):
                return k, v
    return None, ""


def alert_creds():
    """Dashboard settings win; otherwise fall back to /root/.env."""
    env = read_env_file()
    tok, chat, hook = SETTINGS.get("tg_token"), SETTINGS.get("tg_chat"), SETTINGS.get("discord_webhook")
    keys = []
    tg_source = "dashboard" if tok else ""
    if not tok:
        k, tok = _env_pick(env, ["TOKEN"], ["TELEGRAM", "TG_"], ["BOT"], exclude=["DISCORD"])
        if k:
            keys.append(k)
            tg_source = "env"
    if not chat:
        k, chat = _env_pick(env, ["CHAT"], ["TELEGRAM", "TG_"], ["CHAT"], exclude=["DISCORD"])
        if k:
            keys.append(k)
            tg_source = tg_source or "env"
    discord_source = "dashboard" if hook else ""
    if not hook:
        k, hook = _env_pick(env, ["WEBHOOK"], ["DISCORD"], ["WEBHOOK"])
        if k:
            keys.append(k)
            discord_source = "env"
    return {"tg_token": tok, "tg_chat": chat, "tg_source": tg_source if tok and chat else "",
            "discord": hook, "discord_source": discord_source, "env_keys": keys}


def discord_send(text):
    hook = alert_creds()["discord"]
    if not hook:
        return False, "No Discord webhook configured."
    req = urllib.request.Request(hook, data=json.dumps({"content": text[:1900]}).encode(),
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "StoryVaultDashboard (local, 1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=15):
            ok, msg = True, "Sent."
    except urllib.error.HTTPError as e:
        ok, msg = False, f"Discord error {e.code}: {e.reason}"
    except Exception as e:
        ok, msg = False, f"Could not reach Discord: {e}"
    STATE.set("discord_last", {"ok": ok, "ts": time.time(), "msg": msg})
    return ok, msg


def tg_send(text):
    c = alert_creds()
    token, chat = c["tg_token"], c["tg_chat"]
    if not token or not chat:
        return False, "Telegram is not configured."
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            ok = json.load(r).get("ok", False)
            msg = "Sent." if ok else "Telegram did not accept the message."
    except urllib.error.HTTPError as e:
        try:
            desc = json.load(e).get("description", "")
        except Exception:
            desc = ""
        ok, msg = False, f"Telegram error {e.code}: {desc or e.reason}"
    except Exception as e:
        ok, msg = False, f"Could not reach Telegram: {e}"
    STATE.set("tg_last", {"ok": ok, "ts": time.time(), "msg": msg})
    return ok, msg


ALERT_SETTING = {
    "session": "alert_session", "session_cookie": "alert_session", "overdue": "alert_overdue",
    "duplicates": "alert_duplicates", "disk": "alert_disk", "cycle": "alert_cycle_summary",
    "skip": "alert_skip", "board": "alert_board", "rate": "alert_rate",
}


def send_alert(key, text, debounce):
    if not SETTINGS.get(ALERT_SETTING[key]):
        return
    c = alert_creds()
    use_tg = bool(c["tg_token"] and c["tg_chat"])
    use_dc = bool(SETTINGS.get("alert_discord") and c["discord"])
    if not (use_tg or use_dc):
        return
    now = time.time()
    sent = STATE.get("alert_sent", {}) or {}
    if now - sent.get(key, 0) < debounce:
        return
    sent[key] = now
    STATE.set("alert_sent", sent)
    msg = f"[{HOSTNAME}] {text}"
    if use_tg:
        threading.Thread(target=tg_send, args=(msg,), daemon=True).start()
    if use_dc:
        threading.Thread(target=discord_send, args=(msg,), daemon=True).start()


# ================================================================ processes

def list_procs():
    """{pid: {"ppid", "argv", "start"}} for every process, read from /proc."""
    procs = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            stat = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        argv = [a.decode(errors="ignore") for a in raw.split(b"\0") if a]
        if not argv:
            continue
        rest = stat[stat.rfind(")") + 2:].split()
        procs[pid] = {"ppid": int(rest[1]), "argv": argv, "start": int(rest[19])}
    return procs


def is_script(argv, script_name):
    a0 = os.path.basename(argv[0])
    if a0 == script_name:
        return True
    if a0 in SHELLS:
        for arg in argv[1:]:
            if arg.startswith("-"):
                continue
            return os.path.basename(arg) == script_name
    return False


def is_gdl_worker(argv):
    joined = " ".join(argv)
    return (any(os.path.basename(a) == "gallery-dl" for a in argv[:2])
            or (os.path.basename(argv[0]).startswith("python") and "gallery_dl" in joined))


def top_level_runs(procs):
    """run-23h.sh instances, excluding subshells forked by the same script."""
    runs = {pid for pid, p in procs.items() if is_script(p["argv"], "run-23h.sh")}
    top = [pid for pid in runs if procs[pid]["ppid"] not in runs]
    return sorted(top, key=lambda pid: procs[pid]["start"])


def descendants(procs, root):
    children = {}
    for pid, p in procs.items():
        children.setdefault(p["ppid"], []).append(pid)
    out, stack = [], [root]
    while stack:
        cur = stack.pop()
        for c in children.get(cur, []):
            out.append(c)
            stack.append(c)
    return out


def kill_tree(procs, root, sig=signal.SIGTERM):
    killed = 0
    for pid in list(reversed(descendants(procs, root))) + [root]:
        try:
            os.kill(pid, sig)
            if sig not in (signal.SIGCONT, signal.SIGSTOP, signal.SIGKILL):
                os.kill(pid, signal.SIGCONT)   # a paused (rate-limit) process only dies once continued
            killed += 1
        except (ProcessLookupError, PermissionError):
            pass
    return killed


def relevant_procs_text(procs):
    rows = []
    for pid in sorted(procs):
        argv = procs[pid]["argv"]
        if is_script(argv, "run-23h.sh") or is_script(argv, "download-stories-gdl.sh") or is_gdl_worker(argv):
            rows.append(f"{pid} {' '.join(argv)}")
    return "\n".join(rows)


def proc_active_user(procs):
    for p in procs.values():
        argv = p["argv"]
        if is_script(argv, "download-stories-gdl.sh"):
            for i, a in enumerate(argv):
                if os.path.basename(a) == "download-stories-gdl.sh" and i + 1 < len(argv):
                    return argv[i + 1].lstrip("@")
    return None


# ================================================================ cron

_cron_cache = {"ts": 0, "data": None}


def cron_info():
    if time.time() - _cron_cache["ts"] < 60 and _cron_cache["data"]:
        return _cron_cache["data"]
    try:
        out = subprocess.run(["crontab", "-l"], text=True, capture_output=True, timeout=10).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        out = ""
    line, minute, uses_lock = None, None, False
    for raw in out.splitlines():
        s = raw.strip()
        if s and not s.startswith("#") and "run-23h.sh" in s:
            line = s
            f = s.split()
            if len(f) >= 5 and f[0].isdigit() and f[1] == "*":
                minute = int(f[0])
            uses_lock = "flock" in s
            break
    data = {"present": bool(line), "line": line or "", "minute": minute, "flock": uses_lock}
    _cron_cache.update(ts=time.time(), data=data)
    return data


def next_cron_slot(ts, minute):
    """Round ts up to the next hh:minute (hourly cron)."""
    if minute is None:
        return ts
    lt = time.localtime(ts)
    slot = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, minute, 0, 0, 0, -1))
    while slot < ts:
        slot += 3600
    return slot


# ================================================================ cookie / disk / scripts

def get_cookie_meta():
    if not COOKIES.exists():
        return False, "Missing", "cookies.txt not found"
    txt = COOKIES.read_text(errors="ignore")
    now = int(time.time())
    rur_present = False
    sid_parts = None
    for line in txt.splitlines():
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        if parts[5] == "rur" and parts[6].strip():
            rur_present = True
        elif parts[5] == "sessionid":
            sid_parts = parts
    rur_note = "rur present" if rur_present else "rur not set"
    if not sid_parts:
        return False, "No sessionid", "sessionid entry missing in cookies.txt"
    if not sid_parts[6].strip():
        return False, "Empty sessionid", f"sessionid value is empty | {rur_note}"
    tail = sid_parts[6][-8:]
    exp = int(sid_parts[4]) if sid_parts[4].isdigit() else 0
    if exp == 0:
        return True, "Set (no expiry)", f"sessionid ends ...{tail} | no expiry stored | {rur_note}"
    if exp > now:
        days = (exp - now) // 86400
        return True, f"Valid ({days}d)", f"sessionid ends ...{tail} | expires {time.strftime('%Y-%m-%d', time.gmtime(exp))} | {rur_note}"
    return False, "Expired", f"sessionid expired on {time.strftime('%Y-%m-%d', time.gmtime(exp))} | {rur_note}"


def disk_usage():
    target = DOWNLOADS if DOWNLOADS.exists() else BASE
    try:
        st = os.statvfs(target)
    except OSError:
        return None
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    pct = round(used * 100 / (used + avail)) if used + avail else 0
    mount = os.path.realpath(target)
    while not os.path.ismount(mount):
        mount = os.path.dirname(mount)
    return {"mount": mount, "used": used, "free": avail, "total": used + avail, "pct": pct,
            "used_h": human_size(used), "free_h": human_size(avail), "total_h": human_size(used + avail)}


def get_scripts_health():
    rows = []
    for name in SCRIPTS_TO_CHECK:
        p = BASE / name
        if not p.exists():
            rows.append({"name": name, "state": "missing", "mode": ""})
        else:
            rows.append({"name": name, "state": "ok" if os.access(p, os.X_OK) else "no-exec",
                         "mode": oct(p.stat().st_mode & 0o777)})
    return rows


# ================================================================ downloads scan

_dl = {"ts": 0.0, "files": [], "per_user": {}}
_dl_lock = threading.Lock()


def scan_downloads(force=False):
    """Walk downloads once per TTL. files = [(mtime, rel, size)] newest first."""
    with _dl_lock:
        if not force and time.time() - _dl["ts"] < DOWNLOAD_SCAN_TTL:
            return _dl
        files = []

        def walk(d):
            try:
                it = os.scandir(d)
            except OSError:
                return
            with it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            walk(e.path)
                        elif e.is_file(follow_symlinks=False):
                            st = e.stat(follow_symlinks=False)
                            files.append((st.st_mtime, os.path.relpath(e.path, DOWNLOADS), st.st_size))
                    except OSError:
                        pass

        if DOWNLOADS.exists():
            walk(DOWNLOADS)
        files.sort(reverse=True)
        lt = time.localtime()
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        per_user = {}
        for m, rel, size in files:
            if not media_kind(rel):
                continue
            u = owner_of(rel)
            p = per_user.setdefault(u, {"count": 0, "bytes": 0, "last": 0, "today": 0})
            p["count"] += 1
            p["bytes"] += size
            p["last"] = max(p["last"], m)
            if m >= midnight:
                p["today"] += 1
        _dl.update(ts=time.time(), files=files, per_user=per_user)
        return _dl


def invalidate_scan():
    with _dl_lock:
        _dl["ts"] = 0


def recent_downloads(data, n=25):
    return [{"ts": fmt_ts(m), "path": rel.replace(os.sep, "/"), "media": bool(media_kind(rel))}
            for m, rel, _s in data["files"][:n]]


def resolve_media(rel):
    root = DOWNLOADS.resolve()
    try:
        fp = (root / rel).resolve()
    except (OSError, ValueError):
        return None
    if root not in fp.parents or not fp.is_file() or not media_kind(fp.name):
        return None
    return fp


# ================================================================ thumbnails

_thumb_sem = threading.Semaphore(2)


def thumb_path(fp, st):
    key = hashlib.sha1(f"{fp}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()
    return THUMBS / key[:2] / f"{key}.jpg"


def make_thumb(fp):
    try:
        st = fp.stat()
    except OSError:
        return None
    out = thumb_path(fp, st)
    if out.exists():
        return out
    kind = media_kind(fp.name)
    if (kind == "image" and not PIL_OK) or (kind == "video" and not FFMPEG):
        return None
    with _thumb_sem:
        if out.exists():
            return out
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.stem + ".tmp.jpg")
        try:
            if kind == "image":
                with Image.open(fp) as im:
                    im = ImageOps.exif_transpose(im)
                    im.thumbnail((360, 640))
                    im.convert("RGB").save(tmp, "JPEG", quality=78)
            else:
                for ss in ("0.5", "0"):
                    r = subprocess.run(
                        [FFMPEG, "-v", "error", "-y", "-ss", ss, "-i", str(fp), "-frames:v", "1",
                         "-vf", "scale=360:-2", "-q:v", "5", "-update", "1", str(tmp)],
                        capture_output=True, timeout=30)
                    if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                        break
                else:
                    return None
            os.replace(tmp, out)
            return out
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            return None


def drop_thumb(fp):
    try:
        thumb_path(fp, fp.stat()).unlink()
    except OSError:
        pass


def delete_media(rels, protect_favorites=False):
    deleted, freed, skipped = 0, 0, 0
    favs = favorites()
    removed = set()
    for rel in rels:
        key = str(rel).replace(os.sep, "/")
        if protect_favorites and key in favs:
            skipped += 1
            continue
        fp = resolve_media(str(rel).replace("/", os.sep))
        if not fp:
            skipped += 1
            continue
        removed.add(key)
        try:
            size = fp.stat().st_size
            drop_thumb(fp)
            fp.unlink()
            deleted += 1
            freed += size
        except OSError:
            skipped += 1
    if removed & favs:
        STATE.set("favorites", sorted(favs - removed))
    invalidate_scan()
    return deleted, freed, skipped


# ================================================================ log tail

class LogTail:
    INITIAL_BYTES = 512 * 1024
    MAX_READ = 4 * MB

    def __init__(self):
        self.lock = threading.Lock()
        self.ring = collections.deque(maxlen=2000)
        self.seq = 0
        self.pos = None
        self.ino = None
        self.partial = b""
        self.current_user = None

    def poll(self):
        try:
            st = LOG_FILE.stat()
        except OSError:
            return [], False
        initial = self.pos is None
        skip_first = False
        if initial:
            start = max(0, st.st_size - self.INITIAL_BYTES)
            skip_first = start > 0
        elif st.st_ino != self.ino or st.st_size < self.pos:  # rotated / truncated
            start, self.partial = 0, b""
        else:
            start = self.pos
        if st.st_size - start > self.MAX_READ:
            start, self.partial, skip_first = st.st_size - self.MAX_READ, b"", True
        self.ino = st.st_ino
        if st.st_size == start:
            self.pos = start
            return [], initial
        with open(LOG_FILE, "rb") as f:
            f.seek(start)
            chunk = f.read(st.st_size - start)
        self.pos = start + len(chunk)
        parts = (self.partial + chunk).split(b"\n")
        self.partial = parts.pop()
        if skip_first and parts:
            parts = parts[1:]
        lines = [p.decode(errors="ignore").rstrip("\r").split("\r")[-1] for p in parts]
        with self.lock:
            for line in lines:
                self.seq += 1
                self.ring.append((self.seq, line))
        return lines, initial

    def since(self, seq):
        with self.lock:
            return [(s, l) for s, l in self.ring if s > seq]

    def last(self, n):
        with self.lock:
            return [l for _s, l in list(self.ring)[-n:]]

    def head(self):
        with self.lock:
            return self.seq


LOG = LogTail()


def is_user_missing(line):
    low = line.lower()
    return "notfounderror" in low and "could not be found" in low


def classify_line(line):
    low = line.lower()
    if is_user_missing(line):
        return "missing"
    if any(p in low for p in AUTH_PATTERNS):
        return "auth"
    if "429" in low or "rate limit" in low or "ratelimit" in low or "too many requests" in low:
        return "rate"
    if "private" in low:
        return "private"
    if "notfound" in low or "not found" in low or " 404" in low:
        return "notfound"
    if "error" in low or "traceback" in low or "exception" in low:
        return "error"
    if "warning" in low:
        return "warning"
    return None


def parse_line_ts(line):
    m = LINE_TS_RE.search(line)
    if not m:
        return None
    try:
        return time.mktime(time.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


def rotate_log(force=False):
    """copytruncate-style rotation, safe while scripts keep appending to the log."""
    try:
        size = LOG_FILE.stat().st_size
    except OSError:
        return "No log file yet."
    max_mb = SETTINGS.get("log_max_mb")
    if not force and (max_mb <= 0 or size < max_mb * MB):
        return None
    keep = SETTINGS.get("log_keep")
    if keep > 0:
        for i in range(keep - 1, 0, -1):
            src = LOG_FILE.with_name(f"{LOG_FILE.name}.{i}.gz")
            if src.exists():
                os.replace(src, LOG_FILE.with_name(f"{LOG_FILE.name}.{i + 1}.gz"))
        with open(LOG_FILE, "rb") as src, gzip.open(LOG_FILE.with_name(f"{LOG_FILE.name}.1.gz"), "wb") as dst:
            shutil.copyfileobj(src, dst)
    os.truncate(LOG_FILE, 0)
    where = f" -> {LOG_FILE.name}.1.gz" if keep > 0 else " (no archive kept)"
    return f"Rotated {human_size(size)} of log{where}."


def log_files_info():
    out = []
    for p in [LOG_FILE] + sorted(LOG_FILE.parent.glob(LOG_FILE.name + ".*.gz")):
        try:
            out.append({"name": p.name, "size": human_size(p.stat().st_size)})
        except OSError:
            pass
    return out


# ================================================================ storage: cleanup & duplicates

_cleanup_lock = threading.Lock()


def cleanup(dry_run=True):
    days = SETTINGS.get("retention_days")
    maxpct = SETTINGS.get("disk_max_pct")
    if not days and not maxpct:
        return {"files": 0, "bytes": 0, "message": "Retention is off. Set days to keep or a disk limit first."}
    note = ""
    if SETTINGS.get("retention_require_sent") and sent_index() is not None:
        note = " Files not yet sent to Discord and favourites are kept."
    elif favorites():
        note = " Favourites are kept."
    with _cleanup_lock:
        data = scan_downloads(force=True)
        favs = favorites()
        idx = sent_index() if SETTINGS.get("retention_require_sent") else None
        oldest_first = [f for f in reversed(data["files"]) if media_kind(f[1])
                        and f[1].replace(os.sep, "/") not in favs
                        and (idx is None or is_sent(f[1], idx))]
        chosen = {}
        if days:
            cutoff = time.time() - days * 86400
            for m, rel, size in oldest_first:
                if m >= cutoff:
                    break
                chosen[rel] = size
        if maxpct:
            d = disk_usage()
            if d:
                need = d["used"] - d["total"] * maxpct / 100 - sum(chosen.values())
                for _m, rel, size in oldest_first:
                    if need <= 0:
                        break
                    if rel not in chosen:
                        chosen[rel] = size
                        need -= size
        items = list(chosen.items())[:MAX_CLEANUP]
        total = sum(s for _r, s in items)
        if dry_run:
            return {"files": len(items), "bytes": total, "dry_run": True,
                    "sample": [r.replace(os.sep, "/") for r, _s in items[:6]],
                    "message": (f"Would delete {len(items)} file(s), {human_size(total)}.{note}" if items
                                else f"Nothing to delete with the current rules.{note}")}
        deleted, freed, _sk = delete_media([r for r, _s in items], protect_favorites=True)
        STATE.set("cleanup_last", {"ts": time.time(), "files": deleted, "bytes": freed})
        if deleted:
            record("cleanup", f"{deleted} file(s), {human_size(freed)}", None if getattr(_req, "ip", None) else "auto")
        return {"files": deleted, "bytes": freed, "dry_run": False,
                "message": f"Deleted {deleted} file(s), freed {human_size(freed)}."}


_dupes = {"state": "idle", "progress": "", "groups": [], "extra_count": 0, "extra_bytes": 0, "ts": 0, "error": ""}
_dupes_lock = threading.Lock()


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(MB), b""):
            h.update(chunk)
    return h.hexdigest()


def dupes_scan_job():
    try:
        data = scan_downloads(force=True)
        by_size = collections.defaultdict(list)
        for m, rel, size in reversed(data["files"]):  # oldest first, so the first copy is kept
            if size > 0 and media_kind(rel):
                by_size[size].append((m, rel))
        cands = {s: g for s, g in by_size.items() if len(g) > 1}
        favs = favorites()
        idx = sent_index()
        total = sum(len(g) for g in cands.values())
        done = 0
        groups = []
        for size, g in cands.items():
            by_hash = collections.defaultdict(list)
            for m, rel in g:
                try:
                    by_hash[_sha256(DOWNLOADS / rel)].append((m, rel))
                except OSError:
                    pass
                done += 1
                if done % 10 == 0:
                    with _dupes_lock:
                        _dupes["progress"] = f"hashing {done}/{total}"
            for lst in by_hash.values():
                if len(lst) > 1:
                    # Prefer keeping a favourite, then the copy already sent to Discord, then the oldest.
                    lst.sort(key=lambda x: (x[1].replace(os.sep, "/") not in favs,
                                            not (idx and is_sent(x[1], idx)), x[0]))
                    extras = [r.replace(os.sep, "/") for _m, r in lst[1:]
                              if r.replace(os.sep, "/") not in favs]
                    if extras:
                        groups.append({"keep": lst[0][1].replace(os.sep, "/"), "extras": extras, "size": size})
        with _dupes_lock:
            _dupes.update(state="done", progress="", groups=groups, ts=time.time(), error="",
                          extra_count=sum(len(g["extras"]) for g in groups),
                          extra_bytes=sum(len(g["extras"]) * g["size"] for g in groups))
    except Exception as e:
        with _dupes_lock:
            _dupes.update(state="error", error=str(e), progress="")


def dupes_status():
    with _dupes_lock:
        d = dict(_dupes)
    d["extra_h"] = human_size(d["extra_bytes"])
    d["groups"] = d["groups"][:30]
    return d


def dupes_start():
    with _dupes_lock:
        if _dupes["state"] == "running":
            return "A scan is already running."
        _dupes.update(state="running", progress="listing files", groups=[], extra_count=0, extra_bytes=0, error="")
    threading.Thread(target=dupes_scan_job, daemon=True).start()
    return "Duplicate scan started."


def dupes_remove():
    with _dupes_lock:
        if _dupes["state"] != "done":
            return "Run a scan first."
        groups = _dupes["groups"]
    rels = []
    for g in groups:
        if not resolve_media(g["keep"].replace("/", os.sep)):
            continue  # original vanished; keep the copies
        for rel in g["extras"]:
            fp = resolve_media(rel.replace("/", os.sep))
            if fp and fp.stat().st_size == g["size"]:
                rels.append(rel)
    deleted, freed, _sk = delete_media(rels, protect_favorites=True)
    with _dupes_lock:
        _dupes.update(state="idle", groups=[], extra_count=0, extra_bytes=0)
    record("remove duplicates", f"{deleted} file(s), {human_size(freed)}")
    return f"Removed {deleted} duplicate(s), freed {human_size(freed)}."


# ================================================================ discord sent-status

_sent_cache = {"mtime": None, "data": None}
MEDIA_NAME_RE = re.compile(r"[^\s/\\|,\t\"']+\.(?:jpe?g|png|webp|gif|avif|mp4|mov|webm|m4v)", re.I)


def sent_index():
    """Index of sent_to_discord_ig.txt. None when the file does not exist (feature off)."""
    try:
        st = SENT_FILE.stat()
    except OSError:
        return None
    if _sent_cache["mtime"] == (st.st_mtime, st.st_size):
        return _sent_cache["data"]
    full, names, stems = set(), set(), set()
    simple, lines, samples = True, 0, []
    try:
        text = SENT_FILE.read_text(errors="ignore")
    except OSError:
        return None
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        lines += 1
        if len(samples) < 50:
            samples.append(s)
        if any(c.isspace() for c in s):
            simple = False
        full.add(s)
        for n in MEDIA_NAME_RE.findall(s):
            names.add(n)
            stems.add(os.path.splitext(n)[0])
        if "/" not in s and "." not in s:      # bare IDs
            stems.add(s)
    style = "name"
    if simple and samples:
        style = "abs" if samples[-1].startswith("/") else ("rel" if "/" in samples[-1] else "name")
    data = {"full": full, "names": names, "stems": stems, "count": lines, "simple": simple,
            "style": style, "samples": samples[-50:]}
    _sent_cache.update(mtime=(st.st_mtime, st.st_size), data=data)
    return data


def is_sent(rel, idx):
    if not idx:
        return False
    rel_s = rel.replace(os.sep, "/")
    name = os.path.basename(rel_s)
    return (name in idx["names"] or rel_s in idx["full"] or str(DOWNLOADS / rel) in idx["full"]
            or os.path.splitext(name)[0] in idx["stems"])


def mark_sent(rel):
    """Append to sent_to_discord_ig.txt in the same format the sender uses (only for one-path-per-line files)."""
    idx = sent_index()
    rel_s = rel.replace(os.sep, "/")
    if idx is None or not idx["simple"]:
        extra = set(STATE.get("dashboard_sent", []) or [])
        extra.add(rel_s)
        STATE.set("dashboard_sent", sorted(extra))
        return False
    line = os.path.basename(rel_s)
    if idx["style"] in ("abs", "rel"):
        prefix = None
        for tok in reversed(idx["samples"]):
            parts = tok.split("/")
            if len(parts) >= 2:
                prefix = "/".join(parts[:-2])   # strip "<user>/<file>"
                break
        if prefix is None:
            return False
        line = (prefix + "/" if prefix else "") + rel_s
    with open(SENT_FILE, "a") as f:
        f.write(line + "\n")
    return True


def media_webhook():
    """Webhook used to (re)send media: the one in .env (same as your sender), else the dashboard override."""
    env = read_env_file()
    _k, hook = _env_pick(env, ["WEBHOOK"], ["DISCORD"], ["WEBHOOK"])
    return hook or SETTINGS.get("discord_webhook")


def discord_upload(rel):
    fp = resolve_media(rel.replace("/", os.sep))
    if not fp:
        return False, "File not found."
    hook = media_webhook()
    if not hook:
        return False, "No Discord webhook found in .env or settings."
    size = fp.stat().st_size
    if size > 25 * MB:
        return False, f"File is {human_size(size)}; Discord webhooks accept up to 25 MB."
    boundary = uuid.uuid4().hex
    owner = owner_of(rel.replace("/", os.sep))
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(fp.stat().st_mtime))
    payload = json.dumps({"content": f"@{owner} · {when} (resent from dashboard)"})
    ctype = mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
    body = io.BytesIO()
    body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
               f"Content-Type: application/json\r\n\r\n{payload}\r\n".encode())
    body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"{fp.name}\"\r\n"
               f"Content-Type: {ctype}\r\n\r\n".encode())
    body.write(fp.read_bytes())
    body.write(f"\r\n--{boundary}--\r\n".encode())
    req = urllib.request.Request(hook + ("&" if "?" in hook else "?") + "wait=true", data=body.getvalue(),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                          "User-Agent": "StoryVaultDashboard (local, 1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=120):
            pass
    except urllib.error.HTTPError as e:
        return False, f"Discord error {e.code}: {e.reason}"
    except Exception as e:
        return False, f"Could not reach Discord: {e}"
    appended = mark_sent(rel)
    record("resend to discord", rel)
    return True, "Sent to Discord." + ("" if appended else " (Marked as sent in the dashboard only.)")


_unsent_cache = {"key": None, "per_user": {}, "total": 0}


def unsent_counts(data):
    idx = sent_index()
    if idx is None:
        return None
    extra = set(STATE.get("dashboard_sent", []) or [])
    key = (data["ts"], _sent_cache["mtime"], len(extra))
    if _unsent_cache["key"] == key:
        return _unsent_cache
    per, total = {}, 0
    for _m, rel, _s in data["files"]:
        if media_kind(rel) and not is_sent(rel, idx) and rel.replace(os.sep, "/") not in extra:
            u = owner_of(rel)
            per[u] = per.get(u, 0) + 1
            total += 1
    _unsent_cache.update(key=key, per_user=per, total=total)
    return _unsent_cache


# ================================================================ board health

_dmesg_cache = {"ts": 0, "count": 0, "lines": []}
IO_ERR_RE = re.compile(r"(mmc\d*:.*error|I/O error|EXT4-fs error|blk_update_request|Buffer I/O error|"
                       r"critical medium error|read-only file ?system|Remounting filesystem read-only)", re.I)


def _dmesg_errors():
    if time.time() - _dmesg_cache["ts"] < 300:
        return _dmesg_cache
    out = ""
    for cmd in (["dmesg", "--level=err,crit,alert,emerg"], ["dmesg"]):
        try:
            r = subprocess.run(cmd, text=True, capture_output=True, timeout=10)
            if r.returncode == 0:
                out = r.stdout
                break
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
    hits = [l.strip() for l in out.splitlines() if IO_ERR_RE.search(l)]
    _dmesg_cache.update(ts=time.time(), count=len(hits), lines=hits[-5:])
    return _dmesg_cache


def board_health():
    temps = []
    for z in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
        try:
            v = int(z.read_text().strip())
            if v > 0:
                temps.append(v / 1000 if v > 1000 else float(v))
        except (OSError, ValueError):
            pass
    mem = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            mem[k] = int(v.split()[0]) * 1024
    except (OSError, ValueError):
        pass
    total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
    swap_t, swap_f = mem.get("SwapTotal", 0), mem.get("SwapFree", 0)
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError):
        uptime = 0
    load = os.getloadavg()
    ro = False
    try:
        target = os.path.realpath(BASE)
        best = ""
        for line in Path("/proc/mounts").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 4 and target.startswith(parts[1]) and len(parts[1]) >= len(best):
                best, ro = parts[1], "ro" in parts[3].split(",")
    except OSError:
        pass
    dm = _dmesg_errors()
    return {
        "temp": round(max(temps), 1) if temps else None,
        "mem_pct": round((total - avail) * 100 / total) if total else None,
        "mem_used_h": human_size(total - avail), "mem_total_h": human_size(total),
        "swap_pct": round((swap_t - swap_f) * 100 / swap_t) if swap_t else None,
        "load": [round(x, 2) for x in load], "cpus": os.cpu_count() or 1,
        "uptime": uptime, "readonly": ro, "io_errors": dm["count"], "io_lines": dm["lines"],
    }


# ================================================================ instagram session check

def instagram_cookies():
    """{name: value} for instagram.com cookies in cookies.txt."""
    out = {}
    if not COOKIES.exists():
        return out
    for line in COOKIES.read_text(errors="ignore").splitlines():
        parts = line.split("\t")
        if len(parts) >= 7 and "instagram.com" in parts[0] and parts[5]:
            out[parts[5]] = parts[6].strip()
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None   # surface 3xx as HTTPError so we can read where Instagram sends us


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect)
VIEWER_RE = re.compile(r'"(?:viewerId|viewer_id|ds_user_id)"\s*:\s*"(\d+)"')


def _ig_get(url, headers):
    """GET without following redirects. Returns (status, location, set_cookie_text, body)."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with _NO_REDIRECT.open(req, timeout=20) as r:
            return r.status, "", " ".join(r.headers.get_all("Set-Cookie") or []), r.read(800_000).decode(errors="ignore")
    except urllib.error.HTTPError as e:
        try:
            body = e.read(100_000).decode(errors="ignore")
        except Exception:
            body = ""
        hdrs = e.headers
        return (e.code, (hdrs.get("Location") or "") if hdrs else "",
                " ".join(hdrs.get_all("Set-Cookie") or []) if hdrs else "", body)


def _session_killed(set_cookie):
    low = set_cookie.lower()
    return 'sessionid=""' in low or "sessionid=deleted" in low or "sessionid=;" in low


def _download_evidence():
    """Did downloads keep working recently without login errors?"""
    data = scan_downloads()
    last_file = next((m for m, rel, _s in data["files"] if media_kind(rel)), None)
    errs = STATE.get("user_errors", {}) or {}
    last_auth = max([e.get("ts") or 0 for e in errs.values() if e.get("kind") == "auth"] or [0])
    runs = STATE.get("user_runs", {}) or {}
    last_ok_run = max([r["ts"] for r in runs.values() if r.get("status") in ("ok", "empty")] or [0])
    last_good = max(last_file or 0, last_ok_run)
    return last_good, last_auth


def session_check(source="auto"):
    """Is the Instagram session alive? Only explicit signals count as 'logged out'."""
    ck = instagram_cookies()
    now = time.time()
    sid = ck.get("sessionid", "")
    if not sid:
        res = {"state": "logged_out", "msg": "No sessionid in cookies.txt."}
    else:
        # A browser sends more than sessionid; add what we can derive so Instagram treats us like one.
        if "ds_user_id" not in ck:
            uid = urllib.parse.unquote(sid).split(":", 1)[0]
            if uid.isdigit():
                ck["ds_user_id"] = uid
        uid = ck.get("ds_user_id", "")
        cookie = "; ".join(f"{k}={v}" for k, v in ck.items())
        base_h = {"Cookie": cookie, "User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
        api_h = dict(base_h, **{"X-IG-App-ID": "936619743392459", "X-Requested-With": "XMLHttpRequest",
                                "Referer": "https://www.instagram.com/", "Accept": "*/*"})
        if ck.get("csrftoken"):
            api_h["X-CSRFToken"] = ck["csrftoken"]
        res = None
        try:
            code, loc, setck, body = _ig_get("https://www.instagram.com/api/v1/accounts/current_user/?edit=true", api_h)
            low = body.lower()
            if _session_killed(setck):
                res = {"state": "logged_out", "msg": "Instagram ended this session (it deleted the sessionid cookie). Paste a fresh one."}
            elif "/accounts/login" in loc:
                res = {"state": "logged_out", "msg": "Instagram redirected to the login page. Paste a fresh sessionid."}
            elif "challenge" in loc or "checkpoint" in low or "challenge_required" in low:
                res = {"state": "challenge", "msg": "Instagram wants a security check. Open Instagram in Safari, confirm it's you, then copy a new sessionid."}
            elif code == 429:
                res = {"state": "rate_limited", "msg": "Instagram rate-limited the check (429). Try again later."}
            elif code == 200:
                try:
                    user = (json.loads(body).get("user") or {}).get("username")
                except ValueError:
                    user = None
                if user:
                    res = {"state": "ok", "msg": f"Logged in as @{user}.", "username": user}
            elif code in (401, 403) and "login_required" in low:
                res = {"state": "logged_out", "msg": "Instagram says login required. Paste a fresh sessionid."}
            if res is None:
                # Unclear (usually a redirect to the home page). Ask the home page who we are.
                code2, loc2, setck2, html = _ig_get("https://www.instagram.com/", base_h)
                m = VIEWER_RE.search(html)
                if _session_killed(setck2):
                    res = {"state": "logged_out", "msg": "Instagram ended this session (it deleted the sessionid cookie). Paste a fresh one."}
                elif "/accounts/login" in loc2:
                    res = {"state": "logged_out", "msg": "Instagram redirected to the login page. Paste a fresh sessionid."}
                elif m and (not uid or m.group(1) == uid):
                    res = {"state": "ok", "msg": f"Logged in (account id {m.group(1)})."}
        except Exception as e:
            res = {"state": "error", "msg": f"Could not reach Instagram: {e}"}
        if res is None:
            last_good, last_auth = _download_evidence()
            if last_good and now - last_good < 26 * 3600 and last_auth < last_good:
                res = {"state": "working", "msg": f"Instagram didn't confirm the login to this check, but stories downloaded "
                                                  f"fine {fmt_ts(last_good)} with no login errors since - the session works."}
            else:
                res = {"state": "unverified", "msg": "Instagram didn't confirm or reject the session (normal for script requests). "
                                                     "Not logged out - the next download run is the real test."}
    res.setdefault("username", "")
    res["ts"] = now
    res["source"] = source
    prev = STATE.get("session_check") or {}
    STATE.set("session_check", res)
    if res["state"] != prev.get("state"):
        record("session check", f"{res['state']}: {res['msg']}", "auto" if source == "auto" else None)
    if res["state"] in ("logged_out", "challenge"):
        send_alert("session", f"Instagram session: {res['msg']}", 6 * 3600)
    return res


# ================================================================ backups

BACKUP_NAME_RE = re.compile(r"^ig-backup-\d{8}-\d{4}\.tar\.gz$")
_backup_lock = threading.Lock()


def backup_dir():
    d = SETTINGS.get("backup_dir")
    return Path(d) if d else BASE / "backups"


def make_backup(source=None):
    with _backup_lock:
        d = backup_dir()
        try:
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
        except OSError as e:
            return False, f"Cannot use backup folder {d}: {e}"
        name = f"ig-backup-{time.strftime('%Y%m%d-%H%M')}.tar.gz"
        out = d / name
        tmp = d / (name + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
                for f in ["targets.txt", "targets.bak", "sent_to_discord_ig.txt", "README.md",
                          "requirements.txt", "cookies.txt", "dashboard.py"]:
                    if (BASE / f).is_file():
                        tar.add(BASE / f, arcname=f)
                for f in sorted(BASE.glob("*.sh")):
                    tar.add(f, arcname=f.name)
                if CONFIG_DIR.is_dir():
                    for f in sorted(CONFIG_DIR.rglob("*")):
                        if f.is_file() and not f.name.endswith(".tmp"):
                            tar.add(f, arcname=str(f.relative_to(BASE)))
                if ARCHIVE_DB.is_file():
                    snap = d / f".archive-{os.getpid()}.sqlite"
                    try:
                        src = sqlite3.connect(f"file:{ARCHIVE_DB}?mode=ro", uri=True, timeout=30)
                        dst = sqlite3.connect(snap)
                        with dst:
                            src.backup(dst)       # consistent copy even while gallery-dl writes
                        src.close()
                        dst.close()
                        tar.add(snap, arcname="archive.sqlite")
                    finally:
                        try:
                            snap.unlink()
                        except OSError:
                            pass
                try:
                    cron = subprocess.run(["crontab", "-l"], capture_output=True, timeout=10).stdout
                except (FileNotFoundError, subprocess.TimeoutExpired):
                    cron = b""
                if cron:
                    info = tarfile.TarInfo("crontab.txt")
                    info.size, info.mtime = len(cron), time.time()
                    tar.addfile(info, io.BytesIO(cron))
            os.replace(tmp, out)
        except Exception as e:
            try:
                tmp.unlink()
            except OSError:
                pass
            send_alert("board", f"Backup failed: {e}", 6 * 3600)
            return False, f"Backup failed: {e}"
        keep = SETTINGS.get("backup_keep")
        olds = sorted(p for p in d.iterdir() if BACKUP_NAME_RE.match(p.name))
        for old in olds[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass
        size = out.stat().st_size
        STATE.set("backup_last", {"ts": time.time(), "name": name, "size": size})
        record("backup", f"{name} ({human_size(size)})", source)
        return True, f"Backup saved: {name} ({human_size(size)})."


def list_backups():
    d = backup_dir()
    out = []
    try:
        for p in sorted(d.iterdir(), reverse=True):
            if BACKUP_NAME_RE.match(p.name):
                st = p.stat()
                out.append({"name": p.name, "size": human_size(st.st_size), "ts": st.st_mtime})
    except OSError:
        pass
    return out


# ================================================================ target notes & labels

def target_meta():
    return STATE.get("target_meta", {}) or {}


def set_target_meta(user, note, labels):
    meta = target_meta()
    clean = []
    for l in labels or []:
        l = re.sub(r"[^\w .-]", "", str(l)).strip()[:20]
        if l and l.lower() not in [c.lower() for c in clean]:
            clean.append(l)
    note = str(note or "").strip()[:200]
    key = next((k for k in meta if k.lower() == user.lower()), user)
    if note or clean:
        meta[key] = {"note": note, "labels": clean[:8]}
    else:
        meta.pop(key, None)
    STATE.set("target_meta", meta)


def all_labels():
    seen = {}
    for m in target_meta().values():
        for l in m.get("labels", []):
            seen.setdefault(l.lower(), l)
    return sorted(seen.values(), key=str.lower)


def users_with_label(label):
    return {u.lower() for u, m in target_meta().items() if label.lower() in [l.lower() for l in m.get("labels", [])]}



# ================================================================ monitor (background thread)

class Monitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.cycle = None
        self.manual_until = 0
        self.cookie_ok_prev = None
        self.started = time.time()
        self.markers_seen = STATE.get("markers_seen", 0) or 0   # last time a CYCLE_/USER_ marker appeared
        self.rate_hits = collections.deque()
        self.rate_level = 0
        self.pause = None              # {"until", "minutes", "level", "started"}
        self.temps = collections.deque(maxlen=120)
        self.io_errors_prev = None

    # --- cycles
    def ensure_cycle(self, now, approx=False, exact=False):
        with self.lock:
            if self.cycle is None:
                self.cycle = {"start": now, "last_active": now, "users": set(), "approx": approx,
                              "exact": exact, "files_reported": None}
            self.cycle["last_active"] = now

    def finish_cycle(self):
        with self.lock:
            c, self.cycle = self.cycle, None
            self.rate_level = 0
        if not c:
            return
        data = scan_downloads(force=True)
        got = [(m, s) for m, rel, s in data["files"]
               if c["start"] - 5 <= m <= c["last_active"] + 60 and media_kind(rel)]
        files = c["files_reported"] if c.get("files_reported") is not None else len(got)
        rec = {"start": c["start"], "end": c["last_active"], "duration": round(c["last_active"] - c["start"]),
               "users": len(c["users"]), "files": files, "bytes": sum(s for _m, s in got),
               "approx": c["approx"], "exact": c.get("exact", False)}
        cycles = (STATE.get("cycles", []) or []) + [rec]
        STATE.set("cycles", cycles[-60:])
        mins = rec["duration"] // 60
        send_alert("cycle", f"Cycle finished: {rec['files']} new file(s), {human_size(rec['bytes'])}, "
                            f"{rec['users']} user(s), took {mins} min.", 0)

    def markers_mode(self):
        return time.time() - self.markers_seen < 3 * 86400

    def saw_marker(self, now):
        if now - self.markers_seen > 600:
            STATE.set("markers_seen", now)
        self.markers_seen = now

    def cycle_info(self, run_count):
        now = time.time()
        with self.lock:
            cyc = dict(self.cycle) if self.cycle else None
            pause = dict(self.pause) if self.pause else None
        hist = STATE.get("cycles", []) or []
        last = hist[-1] if hist else None
        cron = cron_info()
        nxt = None
        if pause:
            status = "paused"
        elif cyc:
            status = "running"
        elif run_count > 0:
            status = "checking"
        else:
            status = "waiting"
        if not cyc and last:
            base = last["end"] if SETTINGS.get("next_from") == "end" else last["start"]
            nxt = next_cron_slot(base + SETTINGS.get("cycle_hours") * 3600, cron["minute"])
        return {
            "status": status,
            "current": ({"start": cyc["start"], "users": sorted(cyc["users"]), "approx": cyc["approx"],
                         "exact": cyc.get("exact", False)} if cyc else None),
            "last": last,
            "next": nxt,
            "overdue": bool(nxt and now > nxt + OVERDUE_GRACE),
            "history": hist[-14:],
            "cycle_hours": SETTINGS.get("cycle_hours"),
            "cron": cron,
            "markers": self.markers_mode(),
            "pause": pause,
        }

    # --- rate-limit backoff (SIGSTOP / SIGCONT the whole run)
    def _run_pids(self):
        procs = list_procs()
        pids = set()
        for root in top_level_runs(procs):
            pids.add(root)
            pids.update(descendants(procs, root))
        for pid, p in procs.items():
            if is_script(p["argv"], "download-stories-gdl.sh") or is_gdl_worker(p["argv"]):
                pids.add(pid)
                pids.update(descendants(procs, pid))
        pids.discard(os.getpid())
        return pids

    def pause_run(self, reason):
        pids = self._run_pids()
        if not pids:
            return False
        minutes = min(240, SETTINGS.get("rate_pause_minutes") * (2 ** self.rate_level))
        for pid in pids:
            try:
                os.kill(pid, signal.SIGSTOP)
            except (ProcessLookupError, PermissionError):
                pass
        now = time.time()
        with self.lock:
            self.pause = {"until": now + minutes * 60, "minutes": minutes, "level": self.rate_level, "started": now}
            self.rate_level += 1
        STATE.set("rate_pause", self.pause)
        record("rate-limit pause", f"{minutes} min ({reason})", "auto")
        send_alert("rate", f"Instagram is rate-limiting ({reason}). Paused the download run for {minutes} min.", 0)
        return True

    def resume_run(self, source="auto"):
        for pid in self._run_pids():
            try:
                os.kill(pid, signal.SIGCONT)
            except (ProcessLookupError, PermissionError):
                pass
        was = self.pause
        with self.lock:
            self.pause = None
            self.rate_hits.clear()
        STATE.set("rate_pause", None)
        if was:
            record("rate-limit resume", "resumed early" if source != "auto" else "pause finished",
                   None if source != "auto" else "auto")
        return bool(was)

    def note_rate_hit(self, now):
        if not SETTINGS.get("rate_backoff") or self.pause:
            return
        self.rate_hits.append(now)
        while self.rate_hits and now - self.rate_hits[0] > 600:
            self.rate_hits.popleft()
        if len(self.rate_hits) >= SETTINGS.get("rate_pause_after"):
            self.rate_hits.clear()
            self.pause_run(f"{SETTINGS.get('rate_pause_after')}x 429 within 10 min")

    # --- log lines
    def user_result(self, user, status, files, now, line):
        runs = STATE.get("user_runs", {}) or {}
        runs[user] = {"ts": now, "status": status, "files": files}
        STATE.set("user_runs", runs)
        if status in ("notfound", "missing") and SETTINGS.get("auto_skip_notfound"):
            self.auto_skip(user)

    def auto_skip(self, u):
        if skip_target(u):
            print(f"auto-skip: @{u} does not exist, commented out of targets.txt", flush=True)
            record("auto-skip", f"@{u} (user not found)", "auto")
            send_alert("skip", f"@{u} could not be found on Instagram - skipped it in targets.txt. "
                               f"Re-enable it from the dashboard if this was a mistake.", 0)

    def on_lines(self, lines, live):
        errs = None
        now = time.time()
        for line in lines:
            # --- structured markers
            if CYCLE_START_RE.search(line):
                if live:
                    self.saw_marker(now)
                    with self.lock:
                        old = self.cycle
                    if old:
                        self.finish_cycle()
                    self.ensure_cycle(parse_line_ts(line) or now, exact=True)
                continue
            if CYCLE_END_RE.search(line):
                if live:
                    self.saw_marker(now)
                    with self.lock:
                        if self.cycle:
                            self.cycle["last_active"] = now
                    self.finish_cycle()
                continue
            m = USER_DONE_RE.search(line)
            if m:
                user = m.group(1)
                kv = {k.lower(): v.strip('"') for k, v in KV_RE.findall(m.group(2))}
                try:
                    files = int(kv.get("files", "0"))
                except ValueError:
                    files = 0
                status = kv.get("status", "ok").lower()
                if live:
                    self.saw_marker(now)
                    self.user_result(user, status, files, now, line)
                    with self.lock:
                        if self.cycle:
                            self.cycle["users"].add(user)
                            self.cycle["last_active"] = now
                            self.cycle["files_reported"] = (self.cycle["files_reported"] or 0) + files
                continue
            m = USER_START_RE.search(line) or RUN_LINE_RE.search(line)
            if m:
                LOG.current_user = m.group(1)
                if live:
                    if USER_START_RE.search(line):
                        self.saw_marker(now)
                    if not self.markers_mode():
                        self.ensure_cycle(now)
                    with self.lock:
                        if self.cycle:
                            self.cycle["users"].add(m.group(1))
                            self.cycle["last_active"] = now
                continue
            # --- errors
            kind = classify_line(line)
            if kind and kind != "warning" and LOG.current_user:
                if errs is None:
                    errs = STATE.get("user_errors", {}) or {}
                errs[LOG.current_user] = {"msg": line.strip()[-240:], "kind": kind,
                                          "ts": parse_line_ts(line) or (now if live else None)}
            if not live:
                continue
            if kind == "missing" and LOG.current_user and SETTINGS.get("auto_skip_notfound"):
                self.auto_skip(LOG.current_user)
            elif kind == "auth":
                send_alert("session", f"Instagram session problem:\n{line.strip()[-300:]}", 6 * 3600)
            elif kind == "rate":
                self.note_rate_hit(now)
        if errs is not None:
            STATE.set("user_errors", errs)

    # --- periodic checks
    def tick_procs(self):
        procs = list_procs()
        runs = top_level_runs(procs)
        now = time.time()
        gdl = any(is_script(p["argv"], "download-stories-gdl.sh") or is_gdl_worker(p["argv"])
                  for p in procs.values())
        with self.lock:
            paused = self.pause is not None
            has_cycle = self.cycle is not None
        if paused:
            if now >= self.pause["until"]:
                self.resume_run("auto")
            elif has_cycle:
                self.ensure_cycle(now)      # a paused cycle is still a cycle
            return
        if gdl and (not self.markers_mode() or has_cycle):
            self.ensure_cycle(now, approx=(now - self.started < 10))
            user = proc_active_user(procs)
            if user:
                with self.lock:
                    if self.cycle:
                        self.cycle["users"].add(user)
        elif not gdl:
            with self.lock:
                done = False
                if self.cycle:
                    gap = 1800 if self.cycle.get("exact") else CYCLE_IDLE_GAP   # exact cycles end on CYCLE_END
                    done = now - self.cycle["last_active"] > gap
            if done:
                self.finish_cycle()
        if len(runs) > 1 and now > self.manual_until:
            send_alert("duplicates", f"{len(runs)} copies of run-23h.sh are running at once "
                                     f"(PIDs {', '.join(map(str, runs))}).", 3600)

    def tick_slow(self):
        now = time.time()
        d = disk_usage()
        if d and d["pct"] >= SETTINGS.get("disk_alert_pct"):
            send_alert("disk", f"Disk is {d['pct']}% full on {d['mount']} ({d['free_h']} free).", 12 * 3600)
        ok, stat, info = get_cookie_meta()
        if self.cookie_ok_prev is not None and self.cookie_ok_prev and not ok:
            send_alert("session_cookie", f"Session cookie: {stat} ({info}).", 6 * 3600)
        self.cookie_ok_prev = ok
        info = self.cycle_info(len(top_level_runs(list_procs())))
        if info["overdue"]:
            cron = info["cron"]
            hint = "" if cron["present"] else " The run-23h.sh cron entry is missing!"
            send_alert("overdue", f"No download cycle since {fmt_ts(info['last']['start'])}; "
                                  f"expected around {fmt_ts(info['next'])}.{hint}", 6 * 3600)
        # board
        b = board_health()
        if b["temp"] is not None:
            self.temps.append((now, b["temp"]))
            if b["temp"] >= SETTINGS.get("temp_alert_c"):
                send_alert("board", f"Board is running hot: {b['temp']} °C.", 3600)
        if b["readonly"]:
            send_alert("board", "The filesystem holding ig-downloader is READ-ONLY (SD card trouble?).", 6 * 3600)
        if self.io_errors_prev is not None and b["io_errors"] > self.io_errors_prev:
            send_alert("board", "New storage I/O errors in dmesg:\n" + "\n".join(b["io_lines"][-3:]), 6 * 3600)
        self.io_errors_prev = b["io_errors"]
        # session check
        hours = SETTINGS.get("session_check_hours")
        last = STATE.get("session_check") or {}
        if hours and not info["current"] and not self.pause and now - self.started > 300 \
                and now - (last.get("ts") or 0) >= hours * 3600:
            threading.Thread(target=session_check, daemon=True).start()
        # nightly backup
        lt = time.localtime()
        bl = STATE.get("backup_last") or {}
        if SETTINGS.get("backup_enabled") and lt.tm_hour == SETTINGS.get("backup_hour") \
                and time.strftime("%Y%m%d", time.localtime(bl.get("ts") or 0)) != time.strftime("%Y%m%d", lt):
            threading.Thread(target=make_backup, args=("auto",), daemon=True).start()
        msg = rotate_log()
        if msg:
            record("log rotate", msg, "auto")
            print(msg, flush=True)

    def run(self):
        # Never leave a run frozen if the dashboard restarted mid-pause.
        if STATE.get("rate_pause"):
            self.resume_run("auto")
        last_proc = last_slow = 0
        last_clean = time.time() - 3600 + 120   # first auto-cleanup 2 minutes after start
        while True:
            try:
                lines, initial = LOG.poll()
                if lines:
                    self.on_lines(lines, live=not initial)
                now = time.time()
                if now - last_proc >= 5:
                    self.tick_procs()
                    last_proc = now
                if now - last_slow >= 60:
                    self.tick_slow()
                    last_slow = now
                if now - last_clean >= 3600:
                    last_clean = now
                    if SETTINGS.get("retention_days") or SETTINGS.get("disk_max_pct"):
                        res = cleanup(dry_run=False)
                        if res.get("files"):
                            print("auto-cleanup:", res["message"], flush=True)
            except Exception as e:
                print("monitor error:", repr(e), flush=True)
            time.sleep(2)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="monitor").start()


MONITOR = Monitor()


# ================================================================ status building

def extract_alerts(lines):
    out = [l for l in lines if classify_line(l)]
    return out[-25:]


def build_health(active_targets, data):
    meta = {k.lower(): v for k, v in target_meta().items()}
    runs_all = {k.lower(): v for k, v in (STATE.get("user_runs", {}) or {}).items()}
    uns = unsent_counts(data)
    per = data["per_user"]
    per_lower = {k.lower(): k for k in per}
    errs = STATE.get("user_errors", {}) or {}
    errs_lower = {k.lower(): v for k, v in errs.items()}
    names = [t.lstrip("@").split()[0] for t in active_targets]
    seen = {n.lower() for n in names}
    skipped_lower = {u.lower() for u in skipped_targets()}
    extra = [u for u in sorted(per, key=str.lower)
             if u.lower() not in seen and u.lower() not in skipped_lower and u != "-"]
    now = time.time()
    rows = []
    for u in names + extra:
        p = per.get(per_lower.get(u.lower(), ""), None)
        err = errs_lower.get(u.lower())
        last = p["last"] if p else None
        run = runs_all.get(u.lower())
        state, note = "ok", ""
        err_newer = err and (err.get("ts") is None or not last or err["ts"] >= last)
        if err_newer and run and run.get("status") in ("ok", "empty") and (not err.get("ts") or run["ts"] > err["ts"]):
            err_newer = False   # a clean run happened after the error
        if run and run.get("status") in ("error", "rate", "auth") and (not last or run["ts"] >= last):
            state = "err"
        if state == "err":
            pass
        elif err_newer and err["kind"] in ("auth", "error", "rate"):
            state = "err"
        elif err_newer and err["kind"] in ("private", "notfound", "missing"):
            state = "warn"
        elif not last:
            state, note = "idle", "no files yet"
        elif now - last > 48 * 3600:
            state, note = "warn", "nothing new in 48h"
        rows.append({
            "user": u, "in_targets": u.lower() in seen, "state": state, "note": note,
            "count": p["count"] if p else 0, "today": p["today"] if p else 0,
            "size": human_size(p["bytes"]) if p else "-", "last": last,
            "error": err if err_newer else None,
            "run": run, "meta": meta.get(u.lower()),
            "unsent": (uns["per_user"].get(per_lower.get(u.lower(), u), 0) if uns else None),
        })
    for u, line in skipped_targets().items():
        if u.lower() in seen:
            continue
        p = per.get(per_lower.get(u.lower(), ""), None)
        rows.append({
            "user": u, "in_targets": True, "state": "skipped", "note": line.lstrip("# "),
            "count": p["count"] if p else 0, "today": p["today"] if p else 0,
            "size": human_size(p["bytes"]) if p else "-", "last": p["last"] if p else None,
            "error": errs_lower.get(u.lower()),
            "run": runs_all.get(u.lower()), "meta": meta.get(u.lower()),
            "unsent": (uns["per_user"].get(per_lower.get(u.lower(), u), 0) if uns else None),
        })
    return rows


def build_status():
    procs = list_procs()
    runs = top_level_runs(procs)
    targets = TARGETS.read_text(errors="ignore") if TARGETS.exists() else ""
    active_targets = [l.strip() for l in targets.splitlines() if l.strip() and not l.strip().startswith("#")]
    data = scan_downloads()
    uns = unsent_counts(data)
    c_ok, c_stat, c_info = get_cookie_meta()
    lines = LOG.last(200)
    alerts = extract_alerts(lines)
    total_files = sum(1 for _m, rel, _s in data["files"] if media_kind(rel))
    today = sum(p["today"] for p in data["per_user"].values())
    try:
        log_size = human_size(LOG_FILE.stat().st_size)
    except OSError:
        log_size = "-"
    return {
        "now": time.time(),
        "procs": relevant_procs_text(procs),
        "run_count": len(runs),
        "active_user": proc_active_user(procs) or "",
        "targets": targets,
        "target_count": len(active_targets),
        "alerts": "\n".join(alerts),
        "alert_count": len(alerts),
        "recent": recent_downloads(data),
        "file_count": total_files,
        "files_today": today,
        "cookie_ok": c_ok,
        "cookie_status": c_stat,
        "cookie_info": c_info,
        "disk": disk_usage(),
        "scripts": get_scripts_health(),
        "health": build_health(active_targets, data),
        "cycle": MONITOR.cycle_info(len(runs)),
        "log_size": log_size,
        "log_files": log_files_info(),
        "thumbs": {"image": PIL_OK, "video": bool(FFMPEG)},
        "board": board_health(),
        "temps": [round(t, 1) for _ts, t in list(MONITOR.temps)[-60:]],
        "session_check": STATE.get("session_check"),
        "sent": ({"known": True, "unsent": uns["total"], "lines": sent_index()["count"]} if uns else {"known": False}),
        "backup_last": STATE.get("backup_last"),
        "labels": all_labels(),
    }


def _day_bounds(day, end=False):
    try:
        t = time.strptime(day, "%Y-%m-%d")
    except (ValueError, TypeError):
        return None
    base = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    return base + 86400 if end else base


def get_gallery(user="", kind="", limit=48, offset=0, force=False, q="", date_from="", date_to="",
                fav=False, sent="", label=""):
    data = scan_downloads(force=force)
    users = sorted({owner_of(rel) for _m, rel, _s in data["files"] if os.sep in rel}, key=str.lower)
    favs = favorites()
    idx = sent_index()
    extra_sent = set(STATE.get("dashboard_sent", []) or [])
    lo = _day_bounds(date_from) if date_from else None
    hi = _day_bounds(date_to, end=True) if date_to else None
    label_users = users_with_label(label) if label else None
    ql = q.lower().strip()
    matched = []
    for mtime, rel, size in data["files"]:
        k = media_kind(rel)
        if not k or (kind and k != kind):
            continue
        if hi is not None and mtime >= hi:
            continue
        if lo is not None and mtime < lo:
            break                      # files are newest-first
        owner = owner_of(rel)
        if user and owner.lower() != user.lower():
            continue
        if label_users is not None and owner.lower() not in label_users:
            continue
        rs = rel.replace(os.sep, "/")
        if ql and ql not in rs.lower():
            continue
        if fav and rs not in favs:
            continue
        is_s = (is_sent(rel, idx) or rs in extra_sent) if idx is not None else None
        if sent == "sent" and is_s is not True:
            continue
        if sent == "unsent" and is_s is not False:
            continue
        matched.append((mtime, rel, size, k, is_s))
    page = matched[offset:offset + limit]
    items = [{
        "path": rel.replace(os.sep, "/"), "user": owner_of(rel), "type": k, "size": human_size(size),
        "bytes": size, "day": time.strftime("%Y-%m-%d", time.localtime(m)),
        "time": time.strftime("%H:%M", time.localtime(m)),
        "fav": rel.replace(os.sep, "/") in favs, "sent": is_s,
    } for m, rel, size, k, is_s in page]
    return {"items": items, "total": len(matched), "offset": offset, "has_more": offset + limit < len(matched),
            "users": users, "labels": all_labels(), "thumbs": {"image": PIL_OK, "video": bool(FFMPEG)},
            "sent_known": idx is not None, "can_resend": bool(media_webhook()),
            "oldest": time.strftime("%Y-%m-%d", time.localtime(data["files"][-1][0])) if data["files"] else None}


def get_activity(days=30, user=""):
    data = scan_downloads()
    lt = time.localtime()
    today0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    start = today0 - (days - 1) * 86400
    buckets = collections.OrderedDict()
    for i in range(days):
        t = time.localtime(start + i * 86400 + 3 * 3600)  # +3h dodges DST edges
        buckets[time.strftime("%Y-%m-%d", t)] = [0, 0]
    for m, rel, size in data["files"]:
        if m < start:
            break
        if not media_kind(rel) or (user and owner_of(rel).lower() != user.lower()):
            continue
        d = time.strftime("%Y-%m-%d", time.localtime(m))
        if d in buckets:
            buckets[d][0] += 1
            buckets[d][1] += size
    return [{"date": d, "count": c, "bytes": b} for d, (c, b) in buckets.items()]



# ================================================================ skipping targets

SKIP_RE = re.compile(r"^#\s*\[skipped[^\]]*\]\s*@?([A-Za-z0-9._]+)\s*$")
_targets_lock = threading.Lock()


def skipped_targets(text=None):
    if text is None:
        text = TARGETS.read_text(errors="ignore") if TARGETS.exists() else ""
    out = {}
    for line in text.splitlines():
        m = SKIP_RE.match(line.strip())
        if m:
            out[m.group(1)] = line.strip()
    return out


def skip_target(user, reason="user not found"):
    """Comment the user out of targets.txt so the next cycle ignores them."""
    with _targets_lock:
        if not TARGETS.exists():
            return False
        lines = TARGETS.read_text(errors="ignore").splitlines()
        changed = False
        for i, line in enumerate(lines):
            s = line.strip()
            if s and not s.startswith("#") and s.lstrip("@").lower() == user.lower():
                lines[i] = f"# [skipped {time.strftime('%Y-%m-%d')}: {reason}] {s.lstrip('@')}"
                changed = True
        if changed:
            TARGETS.write_text("\n".join(lines) + "\n")
            if reason == "manual":
                record("skip target", f"@{user}")
        return changed


def enable_target(user):
    with _targets_lock:
        if not TARGETS.exists():
            return False
        lines = TARGETS.read_text(errors="ignore").splitlines()
        changed = False
        for i, line in enumerate(lines):
            m = SKIP_RE.match(line.strip())
            if m and m.group(1).lower() == user.lower():
                lines[i] = m.group(1)
                changed = True
        if changed:
            TARGETS.write_text("\n".join(lines) + "\n")
    if changed:
        record("re-enable target", f"@{user}")
        errs = STATE.get("user_errors", {}) or {}
        errs = {k: v for k, v in errs.items() if k.lower() != user.lower()}
        STATE.set("user_errors", errs)
    return changed

# ================================================================ actions

def force_run():
    procs = list_procs()
    running = top_level_runs(procs)
    if running:
        return f"run-23h.sh is already running (PID {', '.join(map(str, running))}). Stop it first to avoid a duplicate run."
    if not RUN_SCRIPT.exists():
        return f"{RUN_SCRIPT} not found."
    try:
        logf = open(LOG_FILE, "ab")
        p = subprocess.Popen(
            [str(RUN_SCRIPT)], cwd=str(BASE), env={**os.environ, "FORCE_RUN": "1"},
            stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
        )
        logf.close()
    except PermissionError:
        return f"{RUN_SCRIPT.name} is not executable (chmod +x it)."
    except OSError as e:
        return f"Failed to start: {e}"
    threading.Thread(target=p.wait, daemon=True).start()
    record("force run", f"PID {p.pid}")
    return f"Started FORCE_RUN=1 run-23h.sh in background (PID {p.pid})."


def kill_duplicates():
    MONITOR.manual_until = time.time() + 30
    record("kill duplicates")
    if KILL_DUP_SCRIPT.exists() and os.access(KILL_DUP_SCRIPT, os.X_OK):
        return sh(str(KILL_DUP_SCRIPT)) or "Duplicate check completed."
    procs = list_procs()
    runs = top_level_runs(procs)
    if len(runs) <= 1:
        return "No duplicates found."
    keep, extras = runs[0], runs[1:]
    for pid in extras:
        kill_tree(procs, pid)
    return f"Kept oldest run-23h.sh (PID {keep}); stopped {len(extras)} duplicate(s): {', '.join(map(str, extras))}."


def stop_all():
    MONITOR.manual_until = time.time() + 30
    MONITOR.resume_run("manual")
    procs = list_procs()
    killed = 0
    for pid in top_level_runs(procs):
        killed += kill_tree(procs, pid)
    procs = list_procs()
    for pid, p in procs.items():
        if is_script(p["argv"], "download-stories-gdl.sh") or is_gdl_worker(p["argv"]):
            killed += kill_tree(procs, pid)
    record("stop all", f"{killed} process(es)")
    return f"Stopped all scripts and gallery-dl workers ({killed} process(es) signalled)."


def test_user(user):
    if not GDL_SCRIPT.exists():
        return f"{GDL_SCRIPT} not found."
    try:
        p = subprocess.Popen([str(GDL_SCRIPT), user], cwd=str(BASE), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    except PermissionError:
        return f"{GDL_SCRIPT.name} is not executable (chmod +x it)."
    try:
        out, _ = p.communicate(timeout=60)
        return (out or "").strip() or f"(no output, exit code {p.returncode})"
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        out, _ = p.communicate()
        return ((out or "").strip() + "\n\n[Timed out after 60s - process stopped]").strip()


def normalize_targets(text):
    out, seen, dropped = [], set(), []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            out.append(line)
            continue
        user = line.lstrip("@")
        if not USERNAME_RE.match(user):
            dropped.append(line)
            continue
        if user.lower() in seen:
            continue
        seen.add(user.lower())
        out.append(user)
    return ("\n".join(out) + "\n") if out else "", dropped


def save_cookie(sid, rur):
    sid = re.sub(r"\s", "", sid)
    rur = re.sub(r"\s", "", rur)
    if not sid:
        return False, "Invalid sessionid."
    exp = int(time.time()) + 365 * 86400
    lines = COOKIES.read_text(errors="ignore").splitlines() if COOKIES.exists() else ["# Netscape HTTP Cookie File"]
    new_lines, seen_sid, seen_rur = [], False, False
    for line in lines:
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5] == "sessionid":
            if seen_sid:
                continue
            parts[4], parts[6] = str(exp), sid
            new_lines.append("\t".join(parts))
            seen_sid = True
        elif len(parts) >= 7 and parts[5] == "rur" and rur:
            if seen_rur:
                continue
            parts[6] = rur
            new_lines.append("\t".join(parts))
            seen_rur = True
        else:
            new_lines.append(line)
    if not seen_sid:
        new_lines.append(f".instagram.com\tTRUE\t/\tTRUE\t{exp}\tsessionid\t{sid}")
    if rur and not seen_rur:
        new_lines.append(f".instagram.com\tTRUE\t/\tTRUE\t0\trur\t{rur}")
    COOKIES.parent.mkdir(parents=True, exist_ok=True)
    tmp = COOKIES.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(new_lines) + "\n")
    os.replace(tmp, COOKIES)
    os.chmod(COOKIES, 0o600)
    record("save cookie", f"sessionid ...{sid[-6:]}")
    res = session_check("save")
    if res["state"] in ("ok", "working"):
        return True, f"Cookie saved and verified - {res['msg']}"
    if res["state"] in ("unverified", "error", "rate_limited"):
        return True, f"Cookie saved. {res['msg']}"
    return True, f"Saved, but the check says: {res['msg']}"


# ================================================================ HTTP

HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Story Vault — Control Room</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,400;12..96,600;12..96,800&family=IBM+Plex+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<style>
  :root {
    --bg:#0a0a0b; --panel:#121214; --panel2:#17171a; --line:#232327; --line2:#323238;
    --text:#ecebe4; --dim:#8d8c86; --faint:#56554f;
    --acc:#e4ff4f; --acc-ink:#0a0a0b;
    --ok:#5fe390; --warn:#ffb443; --err:#ff5a3c;
    --display:"Bricolage Grotesque", "Avenir Next", "Segoe UI", system-ui, sans-serif;
    --mono:"IBM Plex Mono", ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  }
  * { box-sizing:border-box; }
  html { scroll-behavior:smooth; scroll-padding-top:24px; }
  body {
    margin:0; color:var(--text); font-family:var(--mono); font-size:13px; line-height:1.5;
    background:
      radial-gradient(900px 500px at 85% -10%, rgba(228,255,79,.07), transparent 60%),
      radial-gradient(700px 400px at -10% 110%, rgba(255,90,60,.05), transparent 60%),
      var(--bg);
    min-height:100vh;
  }
  body::before {
    content:""; position:fixed; inset:0; pointer-events:none; z-index:0; opacity:.5;
    background-image:linear-gradient(var(--line) 1px, transparent 1px), linear-gradient(90deg, var(--line) 1px, transparent 1px);
    background-size:48px 48px;
    mask-image:radial-gradient(ellipse at 60% 0%, #000 0%, transparent 70%);
    -webkit-mask-image:radial-gradient(ellipse at 60% 0%, #000 0%, transparent 70%);
  }
  ::selection { background:var(--acc); color:var(--acc-ink); }
  ::-webkit-scrollbar { width:8px; height:8px; }
  ::-webkit-scrollbar-thumb { background:var(--line2); border-radius:8px; }
  ::-webkit-scrollbar-track { background:transparent; }

  .app { position:relative; z-index:1; display:grid; grid-template-columns:232px 1fr; min-height:100vh; }

  /* ---------- sidebar */
  aside {
    position:sticky; top:0; height:100vh; border-right:1px solid var(--line);
    background:rgba(10,10,11,.82); backdrop-filter:blur(8px);
    display:flex; flex-direction:column; padding:22px 18px; gap:28px;
  }
  .brand { display:flex; align-items:center; gap:12px; }
  .mark {
    width:40px; height:40px; background:var(--acc); color:var(--acc-ink); display:grid; place-items:center;
    font-family:var(--display); font-weight:800; font-size:17px; letter-spacing:-.04em; flex:none;
    clip-path:polygon(0 0, 100% 0, 100% 72%, 72% 100%, 0 100%);
  }
  .brand b { display:block; font-family:var(--display); font-size:17px; font-weight:800; letter-spacing:-.02em; white-space:nowrap; }
  .brand small { color:var(--faint); font-size:10.5px; text-transform:uppercase; letter-spacing:.14em; }
  nav { display:flex; flex-direction:column; gap:2px; }
  nav a {
    display:flex; align-items:center; gap:12px; padding:9px 10px; color:var(--dim); text-decoration:none;
    border-left:2px solid transparent; font-size:12px; text-transform:uppercase; letter-spacing:.1em;
    transition:color .15s, background .15s, border-color .15s; white-space:nowrap;
  }
  nav a span { color:var(--faint); font-size:10.5px; }
  nav a:hover { color:var(--text); background:var(--panel); }
  nav a.on { color:var(--text); border-left-color:var(--acc); background:linear-gradient(90deg, rgba(228,255,79,.08), transparent); }
  nav a.on span { color:var(--acc); }
  nav a .dot { width:6px; height:6px; border-radius:50%; background:var(--err); margin-left:auto; display:none; }
  nav a .dot.show { display:block; }
  .side-foot { margin-top:auto; display:flex; flex-direction:column; gap:14px; }
  .sync { display:flex; align-items:center; gap:8px; color:var(--dim); font-size:11px; }
  .pulse { width:8px; height:8px; border-radius:50%; background:var(--ok); animation:pulse 2s infinite; flex:none; }
  .pulse.off { background:var(--faint); animation:none; }
  .pulse.bad { background:var(--err); animation:none; }
  .pulse.wait { background:var(--warn); animation:none; }
  @keyframes pulse { 0%{box-shadow:0 0 0 0 rgba(95,227,144,.55)} 70%{box-shadow:0 0 0 8px rgba(95,227,144,0)} 100%{box-shadow:0 0 0 0 rgba(95,227,144,0)} }

  .switch { display:flex; align-items:center; justify-content:space-between; gap:10px; cursor:pointer; color:var(--dim); font-size:11px; text-transform:uppercase; letter-spacing:.1em; user-select:none; }
  .switch input { display:none; }
  .switch i { position:relative; width:34px; height:18px; border:1px solid var(--line2); border-radius:20px; background:var(--panel); transition:.2s; flex:none; }
  .switch i::after { content:""; position:absolute; top:2px; left:2px; width:12px; height:12px; border-radius:50%; background:var(--faint); transition:.2s; }
  .switch input:checked + i { border-color:var(--acc); }
  .switch input:checked + i::after { left:18px; background:var(--acc); }

  /* ---------- main */
  main { padding:30px 36px 80px; display:flex; flex-direction:column; gap:22px; min-width:0; }
  .top { display:flex; justify-content:space-between; align-items:flex-end; gap:20px; flex-wrap:wrap; padding-bottom:6px; }
  .eyebrow { color:var(--faint); font-size:11px; text-transform:uppercase; letter-spacing:.18em; }
  .eyebrow em { color:var(--acc); font-style:normal; }
  h1 { margin:6px 0 4px; font-family:var(--display); font-weight:800; font-size:clamp(34px, 4.6vw, 58px); line-height:.95; letter-spacing:-.045em; }
  h1 span { color:transparent; -webkit-text-stroke:1px var(--line2); }
  .now { color:var(--dim); font-size:12px; }
  .now b { color:var(--acc); font-weight:500; }
  .actions { display:flex; gap:8px; flex-wrap:wrap; }
  .sec-title { display:flex; align-items:baseline; gap:14px; margin-top:18px; }
  .sec-title h3 { margin:0; font-family:var(--display); font-size:13px; font-weight:600; text-transform:uppercase; letter-spacing:.2em; color:var(--dim); }
  .sec-title::after { content:""; flex:1; height:1px; background:var(--line); }

  button {
    position:relative; overflow:hidden; font-family:var(--mono); font-size:11.5px; font-weight:600;
    text-transform:uppercase; letter-spacing:.1em; color:var(--text); background:var(--panel);
    border:1px solid var(--line2); padding:10px 14px; cursor:pointer; transition:color .18s, border-color .18s, transform .08s;
    isolation:isolate; white-space:nowrap;
  }
  button::before { content:""; position:absolute; inset:0; z-index:-1; background:var(--text); transform:scaleX(0); transform-origin:left; transition:transform .22s cubic-bezier(.6,0,.2,1); }
  button:hover:not(:disabled) { color:var(--acc-ink); border-color:var(--text); }
  button:hover:not(:disabled)::before { transform:scaleX(1); }
  button:active { transform:translateY(1px); }
  button:disabled { opacity:.4; cursor:not-allowed; }
  button.primary { background:var(--acc); color:var(--acc-ink); border-color:var(--acc); }
  button.warn:hover:not(:disabled) { border-color:var(--warn); } button.warn::before { background:var(--warn); }
  button.danger { color:var(--err); border-color:rgba(255,90,60,.45); }
  button.danger:hover:not(:disabled) { color:var(--acc-ink); border-color:var(--err); } button.danger::before { background:var(--err); }
  button.ghost { background:transparent; }
  button.sm { padding:6px 10px; font-size:10.5px; }
  button.on { border-color:var(--acc); color:var(--acc); }

  /* ---------- stats */
  .stats { display:grid; grid-template-columns:repeat(4, minmax(0,1fr)); border:1px solid var(--line); background:var(--panel); }
  .stat { padding:18px 20px 16px; border-right:1px solid var(--line); position:relative; min-width:0; }
  .stat:last-child { border-right:none; }
  .stat label { color:var(--faint); font-size:10.5px; text-transform:uppercase; letter-spacing:.16em; display:flex; justify-content:space-between; }
  .stat .v { font-family:var(--display); font-weight:800; font-size:40px; letter-spacing:-.04em; line-height:1.05; margin-top:8px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; color:var(--text); }
  .stat .s { color:var(--dim); font-size:11.5px; margin-top:4px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .stat::after { content:""; position:absolute; left:0; bottom:-1px; height:2px; width:0; transition:width .4s; }
  .stat.ok .v { color:var(--ok); } .stat.warn .v { color:var(--warn); } .stat.err .v { color:var(--err); } .stat.acc .v { color:var(--acc); }
  .stat.ok::after { width:100%; background:var(--ok); } .stat.warn::after { width:100%; background:var(--warn); }
  .stat.err::after { width:100%; background:var(--err); } .stat.acc::after { width:100%; background:var(--acc); }

  /* ---------- panels */
  .grid { display:grid; grid-template-columns:repeat(2, minmax(0,1fr)); gap:22px; }
  .grid.wl { grid-template-columns:minmax(0,1.35fr) minmax(0,1fr); }
  .panel { position:relative; background:var(--panel); border:1px solid var(--line); padding:18px; display:flex; flex-direction:column; gap:14px; min-width:0; }
  .panel::before, .panel::after { content:""; position:absolute; width:9px; height:9px; border-color:var(--acc); border-style:solid; opacity:0; transition:opacity .2s; }
  .panel::before { top:-1px; left:-1px; border-width:1px 0 0 1px; }
  .panel::after { bottom:-1px; right:-1px; border-width:0 1px 1px 0; }
  .panel:hover::before, .panel:hover::after { opacity:1; }
  .ph { display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
  .ph .idx { color:var(--acc); font-size:11px; }
  .ph h2 { margin:0; font-family:var(--display); font-size:19px; font-weight:600; letter-spacing:-.02em; flex:1; white-space:nowrap; }
  .tag { font-size:10.5px; text-transform:uppercase; letter-spacing:.12em; padding:3px 8px; border:1px solid currentColor; color:var(--dim); white-space:nowrap; }
  .tag.ok { color:var(--ok); } .tag.warn { color:var(--warn); } .tag.err { color:var(--err); } .tag.acc { color:var(--acc); }
  .hint { color:var(--faint); font-size:11.5px; }
  .hint b { color:var(--dim); font-weight:500; }
  .hint code { color:var(--dim); background:var(--bg); padding:1px 5px; border:1px solid var(--line); word-break:break-all; }

  .field { display:flex; flex-direction:column; gap:6px; min-width:0; }
  .field > span { color:var(--faint); font-size:10.5px; text-transform:uppercase; letter-spacing:.14em; }
  input, textarea, select {
    width:100%; background:var(--bg); color:var(--text); border:1px solid var(--line2); padding:10px 12px;
    font-family:var(--mono); font-size:12.5px; outline:none; border-radius:0; transition:border-color .15s, box-shadow .15s;
  }
  input:focus, textarea:focus, select:focus { border-color:var(--acc); box-shadow:0 0 0 3px rgba(228,255,79,.1); }
  input::placeholder, textarea::placeholder { color:var(--faint); }
  input[type=number] { -moz-appearance:textfield; }
  textarea { min-height:200px; resize:vertical; line-height:1.7; }
  select { appearance:none; -webkit-appearance:none; padding-right:30px; cursor:pointer; width:auto;
    background-image:linear-gradient(45deg, transparent 50%, var(--dim) 50%), linear-gradient(135deg, var(--dim) 50%, transparent 50%);
    background-position:calc(100% - 15px) 50%, calc(100% - 10px) 50%; background-size:5px 5px; background-repeat:no-repeat; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:stretch; }
  .row > input { flex:1; min-width:150px; width:auto; }
  .row.end { justify-content:flex-end; }
  .row.between { justify-content:space-between; align-items:center; }
  .fields { display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); gap:12px; }

  .term { margin:0; background:#070708; border:1px solid var(--line); padding:12px 14px; overflow:auto; max-height:320px; font-size:12px; line-height:1.65; white-space:pre-wrap; word-break:break-word; color:#c9c8c0; }
  .term.tall { max-height:480px; min-height:480px; }
  .term .l { display:block; padding-left:10px; border-left:2px solid transparent; }
  .term .l.err { color:var(--err); border-left-color:var(--err); background:rgba(255,90,60,.05); }
  .term .l.warn { color:var(--warn); border-left-color:var(--warn); }
  .term .l.ok { color:var(--ok); }
  .term .l.acc { color:var(--acc); }
  .term .l.fresh { animation:flash 1.2s ease-out; }
  @keyframes flash { from { background:rgba(228,255,79,.12); } to { background:transparent; } }
  .term .empty { color:var(--faint); }
  .term .pid { color:var(--faint); margin-right:10px; }
  .term .hl { color:var(--acc); }

  .list { display:flex; flex-direction:column; max-height:480px; overflow:auto; border:1px solid var(--line); }
  .list .it { display:grid; grid-template-columns:118px 1fr; gap:12px; padding:8px 12px; border-bottom:1px solid var(--line); font-size:12px; color:var(--text); text-decoration:none; transition:background .12s; }
  .list .it:last-child { border-bottom:none; }
  .list .it:hover { background:var(--panel2); }
  .list .it time { color:var(--faint); }
  .list .it span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .list .it span b { color:var(--acc); font-weight:500; }
  .list .empty { padding:14px; color:var(--faint); }

  .kv { display:grid; grid-template-columns:repeat(auto-fit, minmax(120px, 1fr)); border:1px solid var(--line); }
  .kv div { padding:10px 12px; border-right:1px solid var(--line); border-bottom:1px solid var(--line); margin:0 -1px -1px 0; min-width:0; }
  .kv span { display:block; color:var(--faint); font-size:10px; text-transform:uppercase; letter-spacing:.14em; }
  .kv b { display:block; font-weight:500; margin-top:3px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }

  /* ---------- cycle */
  .cyc-big { font-family:var(--display); font-weight:800; font-size:38px; letter-spacing:-.04em; line-height:1; }
  .cyc-big.run { color:var(--acc); } .cyc-big.late { color:var(--err); }
  .cyc-sub { color:var(--dim); font-size:12px; margin-top:6px; }
  .spark { display:flex; align-items:flex-end; gap:4px; height:54px; border-bottom:1px solid var(--line2); }
  .spark i { flex:1; background:var(--line2); min-height:2px; position:relative; transition:background .15s; }
  .spark i:hover { background:var(--acc); }
  .spark i.last { background:var(--acc); }

  /* ---------- health table */
  .tbl-wrap { overflow-x:auto; border:1px solid var(--line); }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th { text-align:left; color:var(--faint); font-weight:500; font-size:10.5px; text-transform:uppercase; letter-spacing:.14em; padding:10px 12px; border-bottom:1px solid var(--line2); white-space:nowrap; background:var(--panel2); }
  td { padding:10px 12px; border-bottom:1px solid var(--line); white-space:nowrap; }
  tr:last-child td { border-bottom:none; }
  tbody tr { cursor:pointer; transition:background .12s; }
  tbody tr:hover { background:var(--panel2); }
  td.num { text-align:right; font-variant-numeric:tabular-nums; } th.num { text-align:right; }
  td.issue { white-space:normal; color:var(--dim); max-width:280px; min-width:160px; font-size:11.5px; }
  th, td { padding-left:10px; padding-right:10px; }
  td.issue > .clamp { display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
  td.issue em { white-space:nowrap; }
  td.issue em { font-style:normal; font-size:10px; letter-spacing:.12em; text-transform:uppercase; padding:1px 6px; border:1px solid currentColor; margin-right:6px; }
  .st { display:inline-flex; align-items:center; gap:8px; }
  .st i { width:8px; height:8px; border-radius:50%; background:var(--faint); flex:none; }
  .st.skipped { color:var(--faint); } .st.skipped i { background:transparent; border:1px solid var(--faint); }
  .st.ok i { background:var(--ok); } .st.warn i { background:var(--warn); } .st.err i { background:var(--err); box-shadow:0 0 0 3px rgba(255,90,60,.18); }
  .st b { font-weight:600; }
  .muted { color:var(--faint); }
  .issue-err { color:var(--err); } .issue-warn { color:var(--warn); }

  /* ---------- chart */
  .chart { position:relative; }
  .chart svg { display:block; width:100%; height:200px; }
  .chart .tip { position:absolute; pointer-events:none; background:var(--panel2); border:1px solid var(--line2); padding:6px 9px; font-size:11px; white-space:nowrap; transform:translate(-50%, -110%); display:none; }
  .chart .tip b { color:var(--acc); font-weight:600; }
  .chart-sum { display:flex; gap:22px; flex-wrap:wrap; }
  .chart-sum div span { display:block; color:var(--faint); font-size:10px; text-transform:uppercase; letter-spacing:.14em; }
  .chart-sum div b { font-family:var(--display); font-size:24px; font-weight:800; letter-spacing:-.03em; }

  /* ---------- meter / chips */
  .meter { display:flex; flex-direction:column; gap:8px; }
  .meter .bar { height:10px; background:var(--bg); border:1px solid var(--line2); position:relative; overflow:hidden; }
  .meter .bar i { position:absolute; inset:0 auto 0 0; width:0; background:repeating-linear-gradient(135deg, var(--acc) 0 6px, #c4dd3a 6px 12px); transition:width .6s cubic-bezier(.2,.8,.2,1); }
  .meter .bar.hot i { background:repeating-linear-gradient(135deg, var(--err) 0 6px, #d9452a 6px 12px); }
  .meter .bar .lim { position:absolute; top:-2px; bottom:-2px; width:2px; background:var(--warn); display:none; }
  .meter .nums { display:flex; justify-content:space-between; color:var(--dim); font-size:11.5px; gap:8px; }
  .meter .big { font-family:var(--display); font-size:34px; font-weight:800; letter-spacing:-.04em; color:var(--text); line-height:1; }
  .chips { display:flex; flex-direction:column; gap:6px; }
  .chip { display:flex; justify-content:space-between; gap:10px; padding:8px 10px; border:1px solid var(--line); font-size:12px; min-width:0; }
  .chip > span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .chip em { font-style:normal; font-size:10.5px; letter-spacing:.12em; text-transform:uppercase; white-space:nowrap; }
  .chip.ok em { color:var(--ok); } .chip.warn em { color:var(--warn); } .chip.err em { color:var(--err); }
  .chip small { color:var(--faint); margin-left:8px; }

  /* ---------- gallery */
  .gal-scroll { max-height:min(1100px, 85vh); overflow-y:auto; margin-right:-8px; padding-right:8px; }
  .gallery { display:grid; grid-template-columns:repeat(auto-fill, minmax(150px, 1fr)); gap:12px; }
  .day-h { grid-column:1/-1; display:flex; align-items:baseline; gap:12px; margin-top:8px; position:sticky; top:0; z-index:2; padding:8px 0; background:linear-gradient(var(--panel) 70%, transparent); }
  .day-h b { font-family:var(--display); font-size:17px; font-weight:600; letter-spacing:-.02em; }
  .day-h span { color:var(--faint); font-size:11px; }
  .day-h::after { content:""; flex:1; height:1px; background:var(--line); }
  .day-h:first-child { margin-top:0; }
  .tile { position:relative; aspect-ratio:9/16; background:#070708; border:1px solid var(--line); overflow:hidden; cursor:zoom-in; }
  .tile img, .tile video { width:100%; height:100%; object-fit:cover; display:block; transition:transform .5s cubic-bezier(.2,.8,.2,1), filter .3s; filter:saturate(.85); }
  .tile:hover img, .tile:hover video { transform:scale(1.045); filter:saturate(1.05); }
  .tile .prev { position:absolute; inset:0; }
  .tile .cap { position:absolute; inset:auto 0 0 0; padding:26px 9px 8px; background:linear-gradient(transparent, rgba(0,0,0,.88)); font-size:10.5px; color:#d8d7cf; }
  .tile .cap b { display:block; color:var(--text); font-weight:600; font-size:11.5px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .tile .kind { position:absolute; top:8px; left:8px; font-size:10px; letter-spacing:.12em; padding:3px 6px; background:var(--acc); color:var(--acc-ink); font-weight:600; z-index:1; }
  .tile .chk { position:absolute; top:8px; right:8px; width:22px; height:22px; border:1.5px solid rgba(255,255,255,.8); background:rgba(0,0,0,.35); display:none; place-items:center; color:var(--acc-ink); font-weight:800; font-size:13px; z-index:1; }
  .selecting .tile { cursor:pointer; }
  .selecting .tile .chk { display:grid; }
  .tile.sel { outline:2px solid var(--acc); outline-offset:-2px; }
  .tile.sel .chk { background:var(--acc); border-color:var(--acc); }
  .tile.sel img, .tile.sel video { opacity:.65; }
  .gal-empty { grid-column:1/-1; padding:50px; text-align:center; color:var(--faint); border:1px dashed var(--line2); }
  .selbar { display:none; align-items:center; gap:10px; padding:10px 12px; border:1px solid var(--acc); background:rgba(228,255,79,.05); flex-wrap:wrap; }
  .selbar.show { display:flex; }
  .selbar b { color:var(--acc); margin-right:auto; }
  #galSentinel { height:40px; display:grid; place-items:center; color:var(--faint); font-size:11px; }

  #lightbox { position:fixed; inset:0; z-index:60; display:none; background:rgba(5,5,6,.96); backdrop-filter:blur(6px); }
  #lightbox.open { display:grid; grid-template-rows:auto 1fr auto; animation:fade .18s ease-out; }
  @keyframes fade { from { opacity:0 } to { opacity:1 } }
  .lb-top, .lb-bot { display:flex; justify-content:space-between; align-items:center; gap:12px; padding:14px 20px; color:var(--dim); font-size:12px; flex-wrap:wrap; }
  .lb-top b { color:var(--text); font-family:var(--display); font-size:18px; font-weight:600; }
  .lb-stage { display:grid; grid-template-columns:64px 1fr 64px; align-items:center; min-height:0; }
  #lbMedia { display:grid; place-items:center; min-height:0; height:100%; }
  #lbMedia img, #lbMedia video { max-width:100%; max-height:calc(100vh - 140px); display:block; box-shadow:0 30px 80px rgba(0,0,0,.6); }
  .lb-nav { height:100%; border:none; background:transparent; font-size:30px; color:var(--dim); }
  .lb-bot a { color:var(--acc); text-decoration:none; border-bottom:1px solid currentColor; }
  .kbd { border:1px solid var(--line2); padding:1px 6px; font-size:10.5px; color:var(--dim); }

  /* ---------- dupes */
  .dupe-list { display:flex; flex-direction:column; gap:6px; max-height:220px; overflow:auto; }
  .dupe-list div { border:1px solid var(--line); padding:7px 10px; font-size:11.5px; }
  .dupe-list div span { display:block; color:var(--faint); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .dupe-list div b { color:var(--ok); font-weight:500; }
  .big-num { font-family:var(--display); font-size:34px; font-weight:800; letter-spacing:-.04em; line-height:1; }

  /* ---------- round 2 */
  .lbl { display:inline-block; font-size:10px; letter-spacing:.08em; text-transform:uppercase; padding:1px 6px; margin-left:6px; border:1px solid var(--line2); color:var(--dim); vertical-align:1px; }
  .lbl.f { cursor:pointer; padding:4px 9px; margin:0; }
  .lbl.f.on { border-color:var(--acc); color:var(--acc); }
  .tnote { display:block; color:var(--faint); font-size:11px; font-weight:400; max-width:240px; overflow:hidden; text-overflow:ellipsis; }
  td.run { font-size:11.5px; }
  td.run .ok { color:var(--ok); } td.run .err { color:var(--err); } td.run .warn { color:var(--warn); }
  .iconbtn { background:transparent; border:1px solid var(--line2); color:var(--dim); padding:4px 8px; font-size:12px; letter-spacing:0; }
  .tile .star { position:absolute; top:6px; right:6px; z-index:2; width:28px; height:28px; display:grid; place-items:center; font-size:15px; color:rgba(255,255,255,.75); background:rgba(0,0,0,.35); border:none; padding:0; opacity:0; transition:opacity .15s; letter-spacing:0; }
  .tile:hover .star, .tile .star.on { opacity:1; }
  .tile .star.on { color:var(--acc); }
  .tile .star::before { display:none; }
  .selecting .tile .star { display:none; }
  .tile .dc { position:absolute; right:7px; bottom:52px; z-index:1; font-size:9.5px; letter-spacing:.1em; padding:2px 5px; border:1px solid currentColor; }
  .tile .dc.sent { color:#9aa7ff; } .tile .dc.unsent { color:var(--warn); }
  .board { display:grid; grid-template-columns:repeat(4, minmax(0,1fr)); border:1px solid var(--line); }
  .board > div { padding:10px 12px; border-right:1px solid var(--line); min-width:0; }
  .board > div:last-child { border-right:none; }
  .board span { display:block; color:var(--faint); font-size:10px; text-transform:uppercase; letter-spacing:.14em; }
  .board b { display:block; font-family:var(--display); font-size:22px; font-weight:800; letter-spacing:-.03em; margin-top:2px; white-space:nowrap; }
  .board small { color:var(--dim); font-size:11px; }
  .board .hot { color:var(--err); } .board .warmish { color:var(--warn); }
  .tspark { display:flex; align-items:flex-end; gap:1px; height:30px; }
  .tspark i { flex:1; background:var(--line2); min-height:1px; }
  .tspark i.hot { background:var(--err); }
  .hist { max-height:420px; overflow:auto; border:1px solid var(--line); }
  .hist .r { display:grid; grid-template-columns:130px 160px 1fr 150px; gap:12px; padding:8px 12px; border-bottom:1px solid var(--line); font-size:12px; align-items:baseline; }
  .hist .r:last-child { border-bottom:none; }
  .hist .r time { color:var(--faint); }
  .hist .r b { font-weight:500; color:var(--acc); }
  .hist .r .d { color:var(--dim); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .hist .r .src { color:var(--faint); font-size:11px; text-align:right; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .hist .r.auto b { color:#9aa7ff; }
  .bk { display:flex; flex-direction:column; gap:6px; max-height:220px; overflow:auto; }
  .bk a { display:flex; justify-content:space-between; gap:10px; padding:8px 10px; border:1px solid var(--line); color:var(--text); text-decoration:none; font-size:12px; }
  .bk a:hover { border-color:var(--acc); }
  .bk a span { color:var(--faint); }
  .sess { display:flex; align-items:center; gap:12px; padding:12px; border:1px solid var(--line); }
  .sess .dotbig { width:12px; height:12px; border-radius:50%; background:var(--faint); flex:none; }
  .sess.ok .dotbig { background:var(--ok); box-shadow:0 0 0 4px rgba(95,227,144,.15); }
  .sess.err .dotbig { background:var(--err); box-shadow:0 0 0 4px rgba(255,90,60,.15); }
  .sess.warn .dotbig { background:var(--warn); }
  .sess div { flex:1; min-width:0; }
  .sess b { display:block; } .sess small { color:var(--faint); }
  .pausebar { display:none; align-items:center; gap:12px; padding:12px 14px; border:1px solid var(--warn); background:rgba(255,180,67,.06); }
  .pausebar.show { display:flex; }
  .pausebar b { color:var(--warn); flex:1; }
  #editor { position:fixed; inset:0; z-index:70; display:none; place-items:center; background:rgba(5,5,6,.75); backdrop-filter:blur(3px); }
  #editor.open { display:grid; animation:fade .15s; }
  #editor .box { width:min(460px, calc(100vw - 40px)); background:var(--panel); border:1px solid var(--line2); border-top:3px solid var(--acc); padding:22px; display:flex; flex-direction:column; gap:14px; }
  #editor h3 { margin:0; font-family:var(--display); font-size:22px; letter-spacing:-.02em; }
  @media (max-width: 760px) {
    .board { grid-template-columns:repeat(2, minmax(0,1fr)); }
    .board > div:nth-child(2) { border-right:none; }
    .board > div:nth-child(-n+2) { border-bottom:1px solid var(--line); }
    .hist .r { grid-template-columns:1fr; gap:2px; }
    .hist .r .src { text-align:left; }
  }

  /* ---------- toasts / confirm */
  #toasts { position:fixed; right:20px; bottom:20px; z-index:80; display:flex; flex-direction:column; gap:8px; max-width:min(420px, calc(100vw - 40px)); }
  .toast { background:var(--panel2); border:1px solid var(--line2); border-left:3px solid var(--acc); padding:12px 14px; font-size:12px; box-shadow:0 12px 40px rgba(0,0,0,.5); animation:tin .25s cubic-bezier(.2,.8,.2,1); word-break:break-word; }
  .toast.err { border-left-color:var(--err); } .toast.ok { border-left-color:var(--ok); } .toast.warn { border-left-color:var(--warn); }
  .toast.out { opacity:0; transform:translateX(20px); transition:.25s; }
  @keyframes tin { from { opacity:0; transform:translateY(10px); } to { opacity:1; transform:none; } }
  #confirm { position:fixed; inset:0; z-index:70; display:none; place-items:center; background:rgba(5,5,6,.75); backdrop-filter:blur(3px); }
  #confirm.open { display:grid; animation:fade .15s; }
  #confirm .box { width:min(420px, calc(100vw - 40px)); background:var(--panel); border:1px solid var(--line2); border-top:3px solid var(--err); padding:22px; display:flex; flex-direction:column; gap:14px; }
  #confirm h3 { margin:0; font-family:var(--display); font-size:22px; letter-spacing:-.02em; }
  #confirm p { margin:0; color:var(--dim); white-space:pre-line; }

  .reveal { animation:rise .5s cubic-bezier(.2,.8,.2,1) both; }
  @keyframes rise { from { opacity:0; transform:translateY(12px); } to { opacity:1; transform:none; } }

  @media (max-width: 1100px) {
    .grid, .grid.wl { grid-template-columns:1fr; }
    .stats { grid-template-columns:repeat(2, minmax(0,1fr)); }
    .stat:nth-child(2) { border-right:none; }
    .stat:nth-child(-n+2) { border-bottom:1px solid var(--line); }
  }
  @media (max-width: 760px) {
    .app { grid-template-columns:1fr; }
    aside { position:sticky; height:auto; flex-direction:row; align-items:center; padding:12px 14px; gap:14px; z-index:20; border-right:none; border-bottom:1px solid var(--line); overflow-x:auto; }
    .brand div:last-child, .side-foot .switch, nav a span { display:none; }
    nav { flex-direction:row; }
    nav a { border-left:none; border-bottom:2px solid transparent; padding:6px 8px; }
    nav a.on { border-bottom-color:var(--acc); background:none; }
    .side-foot { margin:0 0 0 auto; }
    .sync span:last-child { display:none; }
    main { padding:20px 14px 60px; }
    .stat .v { font-size:24px; }
    .cyc-big { font-size:30px; }
    .gallery { grid-template-columns:repeat(auto-fill, minmax(110px, 1fr)); gap:8px; }
  }
  @media (prefers-reduced-motion: reduce) { * { animation:none !important; transition:none !important; } }
</style>
</head>
<body>
<div class="app">
  <aside>
    <div class="brand">
      <div class="mark">SV</div>
      <div><b>Story Vault</b><small>armbian node</small></div>
    </div>
    <nav id="nav">
      <a href="#overview" class="on"><span>01</span>Overview</a>
      <a href="#health"><span>02</span>Targets<i class="dot" id="navHealthDot"></i></a>
      <a href="#session"><span>03</span>Session<i class="dot" id="navSessionDot"></i></a>
      <a href="#gallery-sec"><span>04</span>Gallery</a>
      <a href="#storage"><span>05</span>Storage</a>
      <a href="#logs"><span>06</span>Logs</a>
      <a href="#settings"><span>07</span>Settings</a>
    </nav>
    <div class="side-foot">
      <label class="switch">Live updates <input type="checkbox" id="liveToggle" checked><i></i></label>
      <div class="sync"><span class="pulse wait" id="pulse"></span><span id="syncText">connecting…</span></div>
    </div>
  </aside>

  <main>
    <!-- ============ overview -->
    <section class="top reveal" id="overview">
      <div>
        <div class="eyebrow">IG story downloader <em>/</em> control</div>
        <h1>Control <span>Room</span></h1>
        <div class="now">Now pulling → <b id="activeUser">—</b></div>
      </div>
      <div class="actions">
        <button class="primary" onclick="action('force_run', this)">▶ Force run</button>
        <button class="warn" onclick="action('kill_dup', this)">Kill duplicates</button>
        <button class="danger" onclick="askStopAll(this)">■ Stop all</button>
        <button class="ghost" title="Refresh now" onclick="manualRefresh()">↻</button>
      </div>
    </section>

    <section class="stats reveal" style="animation-delay:.05s">
      <div class="stat" id="stLoop"><label>Cycle <span id="stLoopTag">cron hourly</span></label><div class="v" id="stLoopV">—</div><div class="s" id="stLoopSub">checking…</div></div>
      <div class="stat" id="stTargets"><label>Targets</label><div class="v" id="stTargetsV">—</div><div class="s" id="stTargetsSub">—</div></div>
      <div class="stat"><label>Files</label><div class="v" id="stFiles">—</div><div class="s" id="stFilesSub">—</div></div>
      <div class="stat" id="stCookie"><label>Session</label><div class="v" id="stCookieV">—</div><div class="s" id="stCookieSub">—</div></div>
    </section>

    <div class="grid wl reveal" style="animation-delay:.1s">
      <div class="panel">
        <div class="ph"><span class="idx">01</span><h2>Download cycle</h2><span class="tag" id="cycMode" title="">inferred</span><span class="tag" id="cycTag">—</span></div>
        <div class="pausebar" id="pauseBar"><b id="pauseText">Paused</b><button class="sm" onclick="action('resume', this)">Resume now</button></div>
        <div>
          <div class="cyc-big" id="cycBig">—</div>
          <div class="cyc-sub" id="cycSub">—</div>
        </div>
        <div class="kv">
          <div><span>Last start</span><b id="cycLastStart">—</b></div>
          <div><span>Duration</span><b id="cycLastDur">—</b></div>
          <div><span>Users</span><b id="cycLastUsers">—</b></div>
          <div><span>New files</span><b id="cycLastFiles">—</b></div>
        </div>
        <div class="field"><span>Last cycles — new files</span><div class="spark" id="cycSpark"></div></div>
      </div>
      <div class="panel">
        <div class="ph"><span class="idx">02</span><h2>Processes</h2><span class="tag" id="procTag">—</span></div>
        <pre class="term" id="procs"><span class="empty">Checking processes…</span></pre>
      </div>
    </div>

    <div class="grid wl">
      <div class="panel">
        <div class="ph"><span class="idx">03</span><h2>Activity</h2>
          <select id="actDays" onchange="loadActivity()"><option value="14">14 days</option><option value="30" selected>30 days</option><option value="60">60 days</option><option value="90">90 days</option></select>
        </div>
        <div class="chart-sum">
          <div><span>Total</span><b id="actTotal">—</b></div>
          <div><span>Per day avg</span><b id="actAvg">—</b></div>
          <div><span>Size</span><b id="actSize">—</b></div>
          <div><span>Empty days</span><b id="actZero">—</b></div>
        </div>
        <div class="chart" id="chart"><svg id="chartSvg" viewBox="0 0 640 200" preserveAspectRatio="none"></svg><div class="tip" id="chartTip"></div></div>
      </div>
      <div class="panel">
        <div class="ph"><span class="idx">04</span><h2>Alerts</h2><span class="tag" id="alertBadge">0</span></div>
        <pre class="term" id="alertsBox"><span class="empty">Scanning log…</span></pre>
      </div>
    </div>

    <!-- ============ targets health -->
    <div class="sec-title" id="health"><h3>Targets</h3></div>
    <div class="panel">
      <div class="ph"><span class="idx">05</span><h2>Target health</h2><span class="tag" id="healthTag">—</span></div>
      <div class="row" id="labelFilter"></div>
      <div class="tbl-wrap">
        <table>
          <thead><tr><th>Target</th><th>Status</th><th>Last story</th><th>Last run</th><th class="num">Today</th><th class="num">Total</th><th class="num" id="thUnsent">Unsent</th><th>Last issue</th><th></th></tr></thead>
          <tbody id="healthBody"><tr><td colspan="9" class="muted">Loading…</td></tr></tbody>
        </table>
      </div>
      <div class="hint">Click a row to open that user's gallery. <b>Red</b> = error newer than their last file · <b>amber</b> = private / not found / nothing new in 48h · users that don't exist are skipped automatically (stays in targets.txt as a comment).</div>
    </div>

    <div class="grid wl">
      <div class="panel">
        <div class="ph"><span class="idx">06</span><h2>Edit targets</h2><span class="tag" id="targetsTag">—</span></div>
        <div class="row">
          <input id="newTarget" placeholder="add @username" spellcheck="false" onkeydown="if(event.key==='Enter')addTarget()">
          <button onclick="addTarget()">+ Add</button>
        </div>
        <textarea id="targetsBox" spellcheck="false"></textarea>
        <div class="row between">
          <span class="hint" id="dirtyHint">one username per line · # for comments</span>
          <button class="primary" onclick="saveTargets()">Save targets</button>
        </div>
      </div>
      <div class="panel">
        <div class="ph"><span class="idx">07</span><h2>System</h2><span class="tag" id="boardTag">—</span></div>
        <div class="board">
          <div><span>CPU temp</span><b id="bTemp">—</b><div class="tspark" id="bTempSpark"></div></div>
          <div><span>RAM</span><b id="bMem">—</b><small id="bMemSub"></small></div>
          <div><span>Load</span><b id="bLoad">—</b><small id="bLoadSub"></small></div>
          <div><span>Uptime</span><b id="bUp">—</b><small id="bUpSub"></small></div>
        </div>
        <div class="chips" id="boardWarn"></div>
        <div class="meter">
          <div class="nums"><span>Disk</span><span id="diskMount">—</span></div>
          <div class="big" id="diskPct">—</div>
          <div class="bar" id="diskBar"><i></i><span class="lim" id="diskLim"></span></div>
          <div class="nums"><span id="diskUsed">—</span><span id="diskFree">—</span></div>
        </div>
        <div class="field"><span>Cron</span><div class="chips" id="cronBox"></div></div>
        <div class="field"><span>Scripts</span><div class="chips" id="scriptsBox"></div></div>
      </div>
    </div>

    <!-- ============ session -->
    <div class="sec-title" id="session"><h3>Session</h3></div>
    <div class="grid">
      <div class="panel">
        <div class="ph"><span class="idx">08</span><h2>Session cookie</h2><span class="tag" id="cookieTag">—</span></div>
        <div class="sess" id="sessBox"><span class="dotbig"></span><div><b id="sessText">Not checked yet</b><small id="sessSub">The dashboard asks Instagram who you're logged in as every few hours.</small></div><button class="sm" onclick="checkSession(this)">Check now</button></div>
        <div class="hint" id="cookieInfo">Reading cookies.txt…</div>
        <label class="field"><span>sessionid</span><input id="sid" placeholder="paste full sessionid" autocomplete="off" spellcheck="false"></label>
        <label class="field"><span>rur — optional</span><input id="rur" placeholder="paste rur value" autocomplete="off" spellcheck="false"></label>
        <div class="row"><button class="primary" onclick="updateCookie(this)">Save &amp; verify</button></div>
        <div class="hint" id="cookieMsg"></div>
      </div>
      <div class="panel">
        <div class="ph"><span class="idx">09</span><h2>Quick test</h2><span class="tag">single user · 60s</span></div>
        <div class="row">
          <input id="testUser" placeholder="@username" spellcheck="false" onkeydown="if(event.key==='Enter')testSingleUser(document.getElementById('testBtn'))">
          <button id="testBtn" onclick="testSingleUser(this)">Run test</button>
        </div>
        <pre class="term" id="testOut"><span class="empty">No test run yet.</span></pre>
      </div>
    </div>

    <!-- ============ gallery -->
    <div class="sec-title" id="gallery-sec"><h3>Gallery</h3></div>
    <div class="panel">
      <div class="ph"><span class="idx">10</span><h2>Media</h2><span class="tag" id="galCount">—</span></div>
      <div class="row">
        <select id="galUser" onchange="loadGallery(true)"><option value="">All users</option></select>
        <select id="galType" onchange="loadGallery(true)">
          <option value="">Images + videos</option>
          <option value="image">Images</option>
          <option value="video">Videos</option>
        </select>
        <select id="galLabel" onchange="loadGallery(true)" style="display:none"><option value="">All labels</option></select>
        <select id="galSent" onchange="loadGallery(true)" style="display:none">
          <option value="">Discord: all</option><option value="sent">Sent</option><option value="unsent">Not sent</option>
        </select>
        <button class="ghost" id="favBtn" onclick="toggleFavFilter()">☆ Favourites</button>
        <button class="ghost" onclick="loadGallery(true, true)">↻ Rescan</button>
        <button class="ghost" id="selBtn" onclick="toggleSelect()">☐ Select</button>
        <button class="ghost" id="zipBtn" onclick="downloadZip()" disabled title="Pick a user first">⇩ ZIP</button>
      </div>
      <div class="row">
        <input id="galQ" placeholder="search file name…" spellcheck="false" style="flex:2">
        <label class="field" style="flex:1;min-width:140px"><input type="date" id="galTo" title="Jump to date (show this day and older)" onchange="loadGallery(true)"></label>
        <label class="field" style="flex:1;min-width:140px"><input type="date" id="galFrom" title="Oldest day to show" onchange="loadGallery(true)"></label>
        <button class="ghost sm" onclick="clearGalFilters()">Clear filters</button>
      </div>
      <div class="hint" id="galHint">Dates: first box jumps to a day (shows it and older), second limits how far back.</div>
      <div class="selbar" id="selbar">
        <b id="selCount">0 selected</b>
        <button class="sm ghost" onclick="selectAllLoaded()">Select all loaded</button>
        <button class="sm ghost" onclick="clearSelection()">Clear</button>
        <button class="sm danger" onclick="deleteSelected()">Delete selected</button>
      </div>
      <div class="gal-scroll" id="galScroll">
        <div class="gallery" id="gallery"></div>
        <div id="galSentinel"></div>
      </div>
    </div>

    <!-- ============ storage -->
    <div class="sec-title" id="storage"><h3>Storage</h3></div>
    <div class="grid">
      <div class="panel">
        <div class="ph"><span class="idx">11</span><h2>Duplicates</h2><span class="tag" id="dupeTag">idle</span></div>
        <div class="hint">Finds byte-identical files (gallery-dl sometimes saves the same story twice). Favourites and the copy already sent to Discord are kept first, otherwise the oldest.</div>
        <div><div class="big-num" id="dupeNum">—</div><div class="hint" id="dupeSub">Run a scan to check.</div></div>
        <div class="dupe-list" id="dupeList"></div>
        <div class="row">
          <button onclick="dupesScan(this)" id="dupeScanBtn">Scan for duplicates</button>
          <button class="danger" onclick="dupesRemove(this)" id="dupeRmBtn" disabled>Remove duplicates</button>
        </div>
      </div>
      <div class="panel">
        <div class="ph"><span class="idx">12</span><h2>Retention</h2><span class="tag" id="retTag">off</span></div>
        <div class="hint">Runs automatically every hour when a rule is set. Only image/video files are touched, oldest first.</div>
        <div class="fields">
          <label class="field"><span>Keep last N days · 0 = off</span><input type="number" id="setRetention" min="0" max="3650"></label>
          <label class="field"><span>Max disk use % · 0 = off</span><input type="number" id="setDiskMax" min="0" max="99"></label>
        </div>
        <label class="switch chip" id="reqSentWrap">Only delete files already sent to Discord<input type="checkbox" id="setReqSent"><i></i></label>
        <div class="row">
          <button onclick="saveRetention(this)">Save rules</button>
          <button class="ghost" onclick="runCleanup(true, this)">Preview</button>
          <button class="danger" onclick="runCleanup(false, this)">Run now</button>
        </div>
        <pre class="term" id="cleanupOut"><span class="empty">No preview yet.</span></pre>
      </div>
    </div>

    <div class="panel">
      <div class="ph"><span class="idx">13</span><h2>Backups</h2><span class="tag" id="bkTag">—</span></div>
      <div class="hint">Nightly archive of targets, config, cookies, scripts, crontab and <b>archive.sqlite</b> (consistent snapshot). Media is not included. Backups contain your session cookie, so they're saved with owner-only permissions. Point the folder at a USB drive to survive an SD-card failure.</div>
      <div class="grid">
        <div class="fields">
          <label class="switch chip">Nightly backup<input type="checkbox" id="setBkOn"><i></i></label>
          <label class="field"><span>At hour (0–23)</span><input type="number" id="setBkHour" min="0" max="23"></label>
          <label class="field"><span>Keep last</span><input type="number" id="setBkKeep" min="1" max="60"></label>
          <label class="field" style="grid-column:1/-1"><span>Folder · blank = ig-downloader/backups</span><input id="setBkDir" placeholder="/mnt/usb/ig-backups" spellcheck="false"></label>
          <div class="row" style="grid-column:1/-1"><button onclick="saveBackupSettings(this)">Save</button><button class="primary" onclick="backupNow(this)">Back up now</button></div>
        </div>
        <div class="field"><span id="bkDirLabel">Saved backups</span><div class="bk" id="bkList"><span class="hint">None yet.</span></div></div>
      </div>
    </div>

    <!-- ============ logs -->
    <div class="sec-title" id="logs"><h3>Logs</h3></div>
    <div class="grid wl">
      <div class="panel">
        <div class="ph"><span class="idx">14</span><h2>Live log</h2><span class="tag" id="logTag">—</span>
          <button class="sm ghost" onclick="trimLog(this)">Trim now</button>
        </div>
        <pre class="term tall" id="logBox"><span class="empty">Loading log…</span></pre>
        <div class="hint" id="logFiles"></div>
      </div>
      <div class="panel">
        <div class="ph"><span class="idx">15</span><h2>Recent downloads</h2></div>
        <div class="list" id="downloadsBox"><div class="empty">Scanning…</div></div>
      </div>
    </div>

    <div class="panel" id="history">
      <div class="ph"><span class="idx">16</span><h2>Action history</h2><input id="histQ" placeholder="filter…" style="max-width:220px" oninput="renderHistory()"></div>
      <div class="hist" id="histBox"><div class="hint" style="padding:12px">Loading…</div></div>
    </div>

    <!-- ============ settings -->
    <div class="sec-title" id="settings"><h3>Settings</h3></div>
    <div class="grid">
      <div class="panel">
        <div class="ph"><span class="idx">17</span><h2>Alerts</h2><span class="tag" id="tgTag">not set</span></div>
        <div class="hint" id="envHint">Telegram credentials are read from <b>/root/.env</b> automatically. Fill these in only to override them.</div>
        <div class="fields">
          <label class="field"><span>Telegram bot token</span><input id="tgToken" placeholder="123456:ABC…" autocomplete="off" spellcheck="false"></label>
          <label class="field"><span>Telegram chat ID</span><input id="tgChat" placeholder="123456789" autocomplete="off" spellcheck="false"></label>
        </div>
        <div class="fields">
          <label class="field"><span>Discord webhook · optional override</span><input id="dcHook" placeholder="https://discord.com/api/webhooks/…" autocomplete="off" spellcheck="false"></label>
        </div>
        <label class="switch chip">Also send alerts to Discord<input type="checkbox" id="alDiscord"><i></i></label>
        <div class="field"><span>Send alerts for</span>
          <div class="chips">
            <label class="switch chip">Session problems (login redirects, expired cookie)<input type="checkbox" id="alSession"><i></i></label>
            <label class="switch chip">Cycle overdue / cron missing<input type="checkbox" id="alOverdue"><i></i></label>
            <label class="switch chip">Duplicate run-23h.sh<input type="checkbox" id="alDup"><i></i></label>
            <label class="switch chip">Disk almost full<input type="checkbox" id="alDisk"><i></i></label>
            <label class="switch chip">Summary after every cycle<input type="checkbox" id="alCycle"><i></i></label>
            <label class="switch chip">A user was auto-skipped<input type="checkbox" id="alSkip"><i></i></label>
            <label class="switch chip">Rate-limit pauses<input type="checkbox" id="alRate"><i></i></label>
            <label class="switch chip">Board: overheating, read-only disk, I/O errors, backup failed<input type="checkbox" id="alBoard"><i></i></label>
          </div>
        </div>
        <div class="row">
          <button class="primary" onclick="saveSettings(this)">Save</button>
          <button onclick="tgTest(this)">Test Telegram</button>
          <button onclick="dcTest(this)">Test Discord</button>
          <button class="ghost danger" onclick="tgClear(this)">Clear overrides</button>
        </div>
        <div class="hint" id="tgLast"></div>
      </div>
      <div class="panel">
        <div class="ph"><span class="idx">18</span><h2>Behaviour</h2></div>
        <div class="fields">
          <label class="field"><span>Disk alert at %</span><input type="number" id="setDiskAlert" min="50" max="100"></label>
          <label class="field"><span>Cycle every N hours</span><input type="number" id="setCycleHours" min="1" max="168"></label>
          <label class="field"><span>23h counted from</span>
            <select id="setNextFrom" style="width:100%"><option value="start">run start</option><option value="end">run end</option></select>
          </label>
          <label class="field"><span>Rotate log at MB · 0 = off</span><input type="number" id="setLogMax" min="0" max="2048"></label>
          <label class="field"><span>Old logs to keep</span><input type="number" id="setLogKeep" min="0" max="20"></label>
          <label class="field"><span>Session check every N h · 0 = off</span><input type="number" id="setSessH" min="0" max="48"></label>
          <label class="field"><span>Temp alert at °C</span><input type="number" id="setTemp" min="50" max="110"></label>
        </div>
        <label class="switch chip">Pause the run when Instagram rate-limits (429)<input type="checkbox" id="setRate"><i></i></label>
        <div class="fields">
          <label class="field"><span>Pause after N × 429 in 10 min</span><input type="number" id="setRateN" min="1" max="20"></label>
          <label class="field"><span>Pause minutes (doubles each time)</span><input type="number" id="setRateMin" min="5" max="240"></label>
        </div>
        <label class="switch chip">Auto-skip users that don't exist (NotFoundError)<input type="checkbox" id="setAutoSkip"><i></i></label>
        <div class="hint">The next-run estimate is the last run + N hours, rounded up to your cron slot. If your script compares against the time a run <b>finished</b>, switch "counted from" to end.</div>
        <div class="row"><button class="primary" onclick="saveSettings(this)">Save</button></div>
      </div>
    </div>
  </main>
</div>

<div id="lightbox">
  <div class="lb-top"><b id="lbTitle">—</b><div class="row"><button class="sm" id="lbFav" onclick="favCurrent()">☆ Favourite</button><button class="sm" id="lbResend" onclick="resendCurrent(this)" style="display:none">↗ Send to Discord</button><button class="sm danger" onclick="deleteCurrent()">Delete</button><button class="sm ghost" onclick="closeLb()">Close ✕</button></div></div>
  <div class="lb-stage">
    <button class="lb-nav" onclick="stepLb(-1)" aria-label="Previous">‹</button>
    <div id="lbMedia" onclick="if (event.target.id === 'lbMedia') closeLb()"></div>
    <button class="lb-nav" onclick="stepLb(1)" aria-label="Next">›</button>
  </div>
  <div class="lb-bot"><span id="lbInfo"></span><span><span class="kbd">←</span> <span class="kbd">→</span> browse &nbsp; <span class="kbd">f</span> favourite &nbsp; <span class="kbd">del</span> delete &nbsp; <span class="kbd">esc</span> close</span></div>
</div>

<div id="confirm">
  <div class="box">
    <h3 id="cfTitle">Are you sure?</h3>
    <p id="cfText"></p>
    <div class="row end">
      <button class="ghost" onclick="closeConfirm(false)">Cancel</button>
      <button class="danger" id="cfYes" onclick="closeConfirm(true)">Confirm</button>
    </div>
  </div>
</div>

<div id="editor">
  <div class="box">
    <h3 id="edTitle">Notes</h3>
    <label class="field"><span>Labels · comma separated</span><input id="edLabels" placeholder="work, friends, check-weekly" spellcheck="false"></label>
    <label class="field"><span>Note</span><textarea id="edNote" style="min-height:90px" maxlength="200"></textarea></label>
    <div class="row end"><button class="ghost" onclick="closeEditor()">Cancel</button><button class="primary" onclick="saveEditor(this)">Save</button></div>
  </div>
</div>

<div id="toasts"></div>

<script>
const $ = (id) => document.getElementById(id);
const S = { status: null, settings: null, logCount: 0 };

// ---------------------------------------------------------------- helpers
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;
    else if (k.startsWith("on")) el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) el.append(c instanceof Node ? c : String(c));
  return el;
}

async function api(path, body) {
  const res = await fetch(path, body ? {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
  } : undefined);
  let data;
  try { data = await res.json(); }
  catch (e) { throw new Error(`HTTP ${res.status}: non-JSON response`); }
  if (!res.ok && data && !data.message && !data.output) data.message = `HTTP ${res.status}`;
  data._ok = res.ok;
  return data;
}

function toast(msg, kind = "") {
  const t = h("div", {class: "toast " + kind}, msg);
  $("toasts").appendChild(t);
  setTimeout(() => { t.classList.add("out"); setTimeout(() => t.remove(), 300); }, 4500);
}

function kindOf(msg) {
  const m = (msg || "").toLowerCase();
  if (/fail|error|invalid|rejected|not found|not executable|could not|doesn't look/.test(m)) return "err";
  if (/already|skipped|check response|but |first|nothing/.test(m)) return "warn";
  return "ok";
}

function setState(el, state) {
  el.classList.remove("ok", "warn", "err", "acc");
  if (state) el.classList.add(state);
}

function ago(ts) {
  if (!ts) return "—";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h " + String(Math.floor(s % 3600 / 60)).padStart(2, "0") + "m ago";
  return Math.floor(s / 86400) + "d ago";
}

function dur(sec) {
  sec = Math.max(0, Math.round(sec));
  const d = Math.floor(sec / 86400), hh = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  if (d) return `${d}d ${hh}h`;
  if (hh) return `${hh}h ${String(m).padStart(2, "0")}m`;
  if (m) return `${m}m ${String(s).padStart(2, "0")}s`;
  return `${s}s`;
}

function clock(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const today = new Date();
  const t = d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", hour12: false});
  if (d.toDateString() === today.toDateString()) return "today " + t;
  const y = new Date(today); y.setDate(today.getDate() - 1);
  if (d.toDateString() === y.toDateString()) return "yesterday " + t;
  const tm = new Date(today); tm.setDate(today.getDate() + 1);
  if (d.toDateString() === tm.toDateString()) return "tomorrow " + t;
  return d.toLocaleDateString([], {month: "short", day: "numeric"}) + " " + t;
}

function humanBytes(n) {
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i ? n.toFixed(1) : n) + " " + u[i];
}

async function withButton(btn, fn) {
  if (btn) btn.disabled = true;
  try { return await fn(); }
  catch (e) { toast(`Request failed: ${e.message}`, "err"); }
  finally { if (btn) btn.disabled = false; }
}

let confirmResolve = null;
function askConfirm(title, text, okLabel = "Confirm") {
  $("cfTitle").textContent = title;
  $("cfText").textContent = text;
  $("cfYes").textContent = okLabel;
  $("confirm").classList.add("open");
  $("cfYes").focus();
  return new Promise((res) => { confirmResolve = res; });
}
function closeConfirm(yes) {
  $("confirm").classList.remove("open");
  if (confirmResolve) confirmResolve(yes);
  confirmResolve = null;
}

// ---------------------------------------------------------------- live connection
let es = null;
function setSync(state, text) {
  $("pulse").className = "pulse " + ({live: "", off: "off", bad: "bad", wait: "wait"}[state] ?? "");
  $("syncText").textContent = text;
}

function connect() {
  if (es) es.close();
  if (!window.EventSource) { setSync("bad", "no live support"); return; }
  setSync("wait", "connecting…");
  es = new EventSource("/api/events");
  es.addEventListener("status", (e) => {
    applyStatus(JSON.parse(e.data));
    setSync("live", "live · " + new Date().toLocaleTimeString([], {hour12: false}));
  });
  es.addEventListener("log", (e) => {
    const d = JSON.parse(e.data);
    appendLog(d.lines, d.reset);
  });
  es.onerror = () => setSync("bad", "reconnecting…");
}

function disconnect() {
  if (es) es.close();
  es = null;
  setSync("off", "paused");
}

async function manualRefresh() {
  try {
    const d = await api("/api/status");
    applyStatus(d);
    appendLog((d.log || "").split("\n").filter(Boolean), true);
    loadActivity();
    toast("Refreshed", "ok");
  } catch (e) { toast(`Dashboard unreachable: ${e.message}`, "err"); }
}

// ---------------------------------------------------------------- rendering: status
function classifyLine(line) {
  const l = line.toLowerCase();
  if (/error|unauthorized|redirect to home|expired|notfound|not found|traceback|failed|checkpoint|login/.test(l)) return "err";
  if (/warn|private|429|rate.?limit/.test(l)) return "warn";
  if (/running |starting|start /.test(l)) return "acc";
  if (/done|finished|saved|complete|success/.test(l)) return "ok";
  return "";
}

function renderLines(el, text, emptyMsg) {
  el.textContent = "";
  if (!text) { el.appendChild(h("span", {class: "empty"}, emptyMsg)); return; }
  const frag = document.createDocumentFragment();
  for (const line of text.split("\n")) frag.appendChild(h("span", {class: "l " + classifyLine(line)}, line || " "));
  el.appendChild(frag);
}

function appendLog(lines, reset) {
  const el = $("logBox");
  const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  if (reset) { el.textContent = ""; S.logCount = 0; }
  if (!lines.length && !S.logCount) { el.textContent = ""; el.appendChild(h("span", {class: "empty"}, "Log is empty.")); return; }
  const empty = el.querySelector(".empty");
  if (empty) empty.remove();
  const frag = document.createDocumentFragment();
  for (const line of lines) frag.appendChild(h("span", {class: "l " + classifyLine(line) + (reset ? "" : " fresh")}, line || " "));
  el.appendChild(frag);
  S.logCount += lines.length;
  while (S.logCount > 600 && el.firstChild) { el.firstChild.remove(); S.logCount--; }
  if (atBottom || reset) el.scrollTop = el.scrollHeight;
}

function renderProcs(text) {
  const el = $("procs");
  el.textContent = "";
  if (!text) { el.appendChild(h("span", {class: "empty"}, "Nothing running. Cron starts run-23h.sh at the top of every hour.")); return; }
  for (const line of text.split("\n")) {
    const sp = line.indexOf(" ");
    const rest = line.slice(sp + 1);
    const m = rest.match(/(run-23h\.sh|download-stories-gdl\.sh|gallery[-_]dl)/);
    const row = h("span", {class: "l"}, h("span", {class: "pid"}, line.slice(0, sp)));
    if (m) row.append(rest.slice(0, m.index), h("span", {class: "hl"}, m[0]), rest.slice(m.index + m[0].length));
    else row.append(rest);
    el.appendChild(row);
  }
}

function renderCycle(c, runCount) {
  S.cycle = c;
  const tag = $("cycTag");
  const last = c.last;
  $("cycLastStart").textContent = last ? clock(last.start) : "—";
  $("cycLastDur").textContent = last ? dur(last.duration) : "—";
  $("cycLastUsers").textContent = last ? last.users : "—";
  $("cycLastFiles").textContent = last ? last.files + (last.bytes ? " · " + humanBytes(last.bytes) : "") : "—";
  const mode = $("cycMode");
  mode.textContent = c.markers ? "exact" : "inferred";
  mode.title = c.markers ? "Your scripts print CYCLE_/USER_ markers, so these numbers are exact." : "Worked out from processes and log lines. Add the script markers for exact numbers.";
  setState(mode, c.markers ? "ok" : "");
  $("pauseBar").classList.toggle("show", !!c.pause);
  if (c.status === "paused") { tag.textContent = "paused · 429"; setState(tag, "warn"); }
  else if (c.status === "running") { tag.textContent = "downloading"; setState(tag, "acc"); }
  else if (c.overdue) { tag.textContent = "overdue"; setState(tag, "err"); }
  else if (c.status === "checking") { tag.textContent = "checking"; setState(tag, "ok"); }
  else { tag.textContent = "waiting"; setState(tag, ""); }

  const spark = $("cycSpark");
  spark.textContent = "";
  const hist = c.history || [];
  const max = Math.max(1, ...hist.map((x) => x.files));
  hist.forEach((x, i) => {
    spark.appendChild(h("i", {
      class: i === hist.length - 1 ? "last" : "",
      style: `height:${Math.max(4, x.files / max * 100)}%`,
      title: `${clock(x.start)} · ${x.files} files · ${dur(x.duration)} · ${x.users} users`,
    }));
  });
  if (!hist.length) spark.appendChild(h("span", {class: "hint", style: "align-self:center"}, "No cycles recorded yet — they appear after the first run the dashboard sees."));

  const cronTag = $("stLoopTag");
  cronTag.textContent = c.cron.present ? (c.cron.minute !== null ? `cron :${String(c.cron.minute).padStart(2, "0")}` : "cron") : "no cron!";
  tickCycle();
}

function tickCycle() {
  const c = S.cycle;
  if (!c) return;
  const now = Date.now() / 1000;
  const big = $("cycBig"), sub = $("cycSub"), stV = $("stLoopV"), stSub = $("stLoopSub"), st = $("stLoop");
  big.className = "cyc-big";
  if (c.pause) {
    const left = c.pause.until - now;
    $("pauseText").textContent = `Paused for Instagram rate limit — resumes in ${dur(left)} (pause #${c.pause.level + 1}, ${c.pause.minutes} min)`;
    big.textContent = dur(Math.max(0, left));
    big.classList.add("late");
    sub.textContent = "run is frozen (SIGSTOP) until the pause ends";
    stV.textContent = "Paused"; stSub.textContent = "rate limit · " + dur(Math.max(0, left)) + " left"; setState(st, "warn");
    return;
  }
  if (c.status === "running" && c.current) {
    big.textContent = dur(now - c.current.start);
    big.classList.add("run");
    sub.textContent = `downloading since ${clock(c.current.start)}${c.current.approx ? " (or earlier)" : ""} · ${c.current.users.length} user(s) so far`;
    stV.textContent = "Downloading"; stSub.textContent = "for " + dur(now - c.current.start); setState(st, "acc");
  } else if (c.next) {
    const left = c.next - now;
    if (left > 0) {
      big.textContent = dur(left);
      sub.textContent = `until next cycle · expected ${clock(c.next)}`;
      stV.textContent = "Waiting"; stSub.textContent = "next in " + dur(left); setState(st, "");
    } else {
      big.textContent = "+" + dur(-left);
      big.classList.toggle("late", c.overdue);
      sub.textContent = c.overdue ? `overdue — expected ${clock(c.next)}. Check cron and the log.` : `due since ${clock(c.next)} — should start at the next cron slot`;
      stV.textContent = c.overdue ? "Overdue" : "Due"; stSub.textContent = "expected " + clock(c.next); setState(st, c.overdue ? "err" : "warn");
    }
  } else {
    big.textContent = c.status === "checking" ? "Checking" : "—";
    sub.textContent = c.cron.present ? "No finished cycle recorded yet. The countdown appears after the first one." : "No run-23h.sh entry in crontab!";
    stV.textContent = c.status === "checking" ? "Checking" : "Waiting"; stSub.textContent = "no history yet"; setState(st, c.cron.present ? "" : "err");
  }
  if (c.status === "checking") { stV.textContent = "Checking"; stSub.textContent = "run-23h.sh is running"; setState(st, "ok"); }
}
setInterval(tickCycle, 1000);

function renderHealth(rows) {
  const body = $("healthBody");
  body.textContent = "";
  let bad = 0, warn = 0, ok = 0;
  if (!rows.length) body.appendChild(h("tr", {}, h("td", {colspan: 9, class: "muted"}, "No targets yet.")));
  const label = {ok: "OK", warn: "Check", err: "Error", idle: "No files", skipped: "Skipped"};
  const sentKnown = rows.some((r) => r.unsent !== null && r.unsent !== undefined);
  $("thUnsent").style.display = sentKnown ? "" : "none";
  const lf = S.labelFilter;
  const kindLabel = {missing: "not found", notfound: "not found", auth: "login", rate: "rate limit", private: "private", error: "error"};
  for (const r of rows) {
    const labels = (r.meta && r.meta.labels) || [];
    if (lf && !labels.some((l) => l.toLowerCase() === lf.toLowerCase())) continue;
    if (r.state === "err") bad++; else if (r.state === "warn") warn++; else if (r.state === "ok") ok++;
    let issue = h("td", {class: "issue muted"}, r.note || "—");
    if (r.error) {
      const sev = ["auth", "error", "rate"].includes(r.error.kind) ? "issue-err" : "issue-warn";
      const short = r.error.msg.replace(/^\[[^\]]*\]\s*/g, "").replace(/^\[[^\]]*\]\s*/g, "");
      issue = h("td", {class: "issue " + sev, title: r.error.msg},
        h("div", {class: "clamp"}, h("em", {}, kindLabel[r.error.kind] || r.error.kind), short,
          h("span", {class: "muted"}, " · " + (r.error.ts ? ago(r.error.ts) : "earlier"))));
    } else if (r.note) issue = h("td", {class: "issue " + (r.state === "skipped" ? "muted" : "issue-warn")}, r.note);
    const act = r.state === "skipped"
      ? h("button", {class: "sm", onclick: (e) => { e.stopPropagation(); setTargetSkip(r.user, false); }}, "Re-enable")
      : r.in_targets ? h("button", {class: "sm ghost", title: "Comment this user out of targets.txt", onclick: (e) => { e.stopPropagation(); setTargetSkip(r.user, true); }}, "Skip") : "";
    let runCell = h("td", {class: "run muted"}, "—");
    if (r.run) {
      const rs = r.run.status;
      const cls = rs === "ok" ? "ok" : rs === "empty" ? "" : ["error", "rate", "auth"].includes(rs) ? "err" : "warn";
      runCell = h("td", {class: "run", title: new Date(r.run.ts * 1000).toLocaleString()},
        h("span", {class: cls}, rs), ` · ${r.run.files} new · ${ago(r.run.ts)}`);
    }
    const editBtn = h("button", {class: "iconbtn", title: "Notes & labels", onclick: (e) => { e.stopPropagation(); openEditor(r.user, r.meta); }}, "✎");
    body.appendChild(h("tr", {onclick: () => openUserGallery(r.user)},
      h("td", {}, h("b", {}, "@" + r.user), ...labels.map((l) => h("span", {class: "lbl"}, l)),
        r.in_targets ? "" : h("span", {class: "muted"}, "  not in targets"),
        r.meta && r.meta.note ? h("span", {class: "tnote", title: r.meta.note}, r.meta.note) : ""),
      h("td", {}, h("span", {class: "st " + r.state}, h("i"), h("b", {}, label[r.state] || r.state))),
      h("td", {title: r.last ? new Date(r.last * 1000).toLocaleString() : ""}, ago(r.last)),
      runCell,
      h("td", {class: "num"}, r.today || h("span", {class: "muted"}, "0")),
      h("td", {class: "num"}, r.count.toLocaleString(), h("span", {class: "tnote", style: "text-align:right"}, r.size)),
      h("td", {class: "num", style: sentKnown ? "" : "display:none"}, r.unsent ? h("span", {style: "color:var(--warn)"}, r.unsent) : h("span", {class: "muted"}, "0")),
      issue,
      h("td", {class: "num", style: "white-space:nowrap"}, editBtn, " ", act),
    ));
  }
  const tag = $("healthTag");
  tag.textContent = bad ? `${bad} error` : warn ? `${warn} to check` : `${ok} ok`;
  setState(tag, bad ? "err" : warn ? "warn" : "ok");
  $("navHealthDot").classList.toggle("show", bad > 0);
  const st = $("stTargets");
  $("stTargetsSub").textContent = `${ok} ok · ${bad + warn} need attention`;
  setState(st, bad ? "err" : warn ? "warn" : rows.length ? "ok" : "");
}

function renderLabelFilter(labels) {
  const box = $("labelFilter");
  box.textContent = "";
  if (!labels || !labels.length) return;
  box.appendChild(h("span", {class: "lbl f" + (S.labelFilter ? "" : " on"), onclick: () => { S.labelFilter = ""; refreshHealth(); }}, "all"));
  for (const l of labels) box.appendChild(h("span", {class: "lbl f" + (S.labelFilter === l ? " on" : ""), onclick: () => { S.labelFilter = l; refreshHealth(); }}, l));
  const gl = $("galLabel");
  const cur = gl.value;
  gl.textContent = "";
  gl.add(new Option("All labels", ""));
  for (const l of labels) gl.add(new Option("#" + l, l));
  gl.value = labels.includes(cur) ? cur : "";
  gl.style.display = "";
}
function refreshHealth() {
  if (!S.status) return;
  renderLabelFilter(S.status.labels);
  renderHealth(S.status.health || []);
}

let edUser = null;
function openEditor(user, meta) {
  edUser = user;
  $("edTitle").textContent = "@" + user;
  $("edLabels").value = ((meta && meta.labels) || []).join(", ");
  $("edNote").value = (meta && meta.note) || "";
  $("editor").classList.add("open");
  $("edLabels").focus();
}
function closeEditor() { $("editor").classList.remove("open"); edUser = null; }
async function saveEditor(btn) {
  if (!edUser) return;
  await withButton(btn, async () => {
    const r = await api("/api/targets/meta", {user: edUser, note: $("edNote").value, labels: $("edLabels").value});
    toast(r.message, r._ok ? "ok" : "err");
    if (r._ok) closeEditor();
  });
}

function renderSession(sc, cookieOk) {
  const box = $("sessBox");
  box.classList.remove("ok", "err", "warn");
  if (!sc) { $("sessText").textContent = "Not checked yet"; return; }
  const map = {ok: "ok", working: "ok", logged_out: "err", challenge: "err", rate_limited: "warn", error: "warn", unverified: "warn"};
  box.classList.add(map[sc.state] || "warn");
  const title = {ok: "Logged in" + (sc.username ? " as @" + sc.username : ""), logged_out: "Logged out", challenge: "Security check needed", rate_limited: "Check rate-limited", error: "Check failed", working: "Working", unverified: "Not confirmed"}[sc.state] || sc.state;
  $("sessText").textContent = title;
  $("sessSub").textContent = `${sc.msg} · checked ${ago(sc.ts)}`;
}

async function checkSession(btn) {
  await withButton(btn, async () => {
    const r = await api("/api/session_check", {});
    toast(r.message, r.result && ["ok", "working"].includes(r.result.state) ? "ok" : r.result && ["logged_out", "challenge"].includes(r.result.state) ? "err" : "warn");
    renderSession(r.result);
  });
}

function renderBoard(b, temps) {
  if (!b) return;
  const lim = (S.settings && S.settings.temp_alert_c) || 80;
  const t = $("bTemp");
  t.textContent = b.temp !== null ? b.temp.toFixed(0) + "°" : "n/a";
  t.className = b.temp >= lim ? "hot" : b.temp >= lim - 10 ? "warmish" : "";
  const sp = $("bTempSpark");
  sp.textContent = "";
  const arr = temps || [];
  if (arr.length > 1) {
    const mn = Math.min(...arr) - 2, mx = Math.max(...arr, mn + 5);
    for (const v of arr.slice(-40)) sp.appendChild(h("i", {class: v >= lim ? "hot" : "", style: `height:${Math.max(4, (v - mn) / (mx - mn) * 100)}%`, title: v + " °C"}));
  }
  $("bMem").textContent = b.mem_pct !== null ? b.mem_pct + "%" : "—";
  $("bMem").className = b.mem_pct >= 92 ? "hot" : b.mem_pct >= 80 ? "warmish" : "";
  $("bMemSub").textContent = `${b.mem_used_h} / ${b.mem_total_h}` + (b.swap_pct ? ` · swap ${b.swap_pct}%` : "");
  $("bLoad").textContent = b.load[0].toFixed(2);
  $("bLoad").className = b.load[0] > b.cpus * 1.5 ? "hot" : b.load[0] > b.cpus ? "warmish" : "";
  $("bLoadSub").textContent = `${b.load[1].toFixed(2)} · ${b.load[2].toFixed(2)} · ${b.cpus} cores`;
  $("bUp").textContent = dur(b.uptime).split(" ")[0];
  $("bUpSub").textContent = dur(b.uptime);
  const w = $("boardWarn");
  w.textContent = "";
  if (b.readonly) w.appendChild(chip("Filesystem is mounted READ-ONLY", "err", "sd card?"));
  if (b.io_errors) w.appendChild(h("div", {class: "chip err", title: b.io_lines.join("\n")}, h("span", {}, `${b.io_errors} storage I/O error(s) in dmesg — latest: ${b.io_lines[b.io_lines.length - 1] || ""}`), h("em", {}, "check")));
  const tag = $("boardTag");
  const bad = b.readonly || b.io_errors || b.temp >= lim;
  tag.textContent = bad ? "attention" : "healthy";
  setState(tag, bad ? "err" : "ok");
}

// ---------------------------------------------------------------- history
let histItems = [];
async function loadHistory() {
  try { histItems = (await api("/api/history")).items; } catch (e) { return; }
  renderHistory();
}
function renderHistory() {
  const box = $("histBox");
  const q = $("histQ").value.toLowerCase().trim();
  box.textContent = "";
  const rows = histItems.filter((x) => !q || (x.action + " " + x.detail + " " + x.source).toLowerCase().includes(q));
  if (!rows.length) { box.appendChild(h("div", {class: "hint", style: "padding:12px"}, q ? "No matches." : "Nothing recorded yet.")); return; }
  for (const x of rows) box.appendChild(h("div", {class: "r" + (x.source === "auto" || x.source === "system" ? " auto" : "")},
    h("time", {title: new Date(x.ts * 1000).toLocaleString()}, clock(x.ts)), h("b", {}, x.action), h("span", {class: "d", title: x.detail}, x.detail || "—"), h("span", {class: "src"}, x.source)));
}

// ---------------------------------------------------------------- backups
async function loadBackups() {
  let d;
  try { d = await api("/api/backups"); } catch (e) { return; }
  $("bkDirLabel").textContent = "Saved in " + d.dir;
  const list = $("bkList");
  list.textContent = "";
  if (!d.items.length) list.appendChild(h("span", {class: "hint"}, "None yet."));
  for (const b of d.items) list.appendChild(h("a", {href: "/api/backup/" + encodeURIComponent(b.name), download: b.name}, b.name, h("span", {}, `${b.size} · ${ago(b.ts)}`)));
  const tag = $("bkTag");
  if (d.last) { tag.textContent = "last " + ago(d.last.ts); setState(tag, Date.now() / 1000 - d.last.ts < 36 * 3600 ? "ok" : "warn"); }
  else { tag.textContent = "none yet"; setState(tag, ""); }
}
async function backupNow(btn) {
  await withButton(btn, async () => {
    toast("Creating backup…", "");
    const r = await api("/api/backup_now", {});
    toast(r.message, r.ok ? "ok" : "err");
    loadBackups(); loadHistory();
  });
}
async function saveBackupSettings(btn) {
  await withButton(btn, async () => {
    const r = await api("/api/settings", {backup_enabled: $("setBkOn").checked, backup_hour: $("setBkHour").value, backup_keep: $("setBkKeep").value, backup_dir: $("setBkDir").value.trim()});
    toast(r.message, r._ok ? "ok" : "err");
    if (r.settings) applySettings(r.settings);
    loadBackups();
  });
}

function renderDisk(d) {
  if (!d) { $("diskPct").textContent = "—"; return; }
  $("diskMount").textContent = d.mount;
  $("diskPct").textContent = d.pct + "%";
  $("diskUsed").textContent = `${d.used_h} used of ${d.total_h}`;
  $("diskFree").textContent = `${d.free_h} free`;
  $("diskBar").querySelector("i").style.width = d.pct + "%";
  const lim = S.settings && S.settings.disk_max_pct;
  const alertAt = S.settings && S.settings.disk_alert_pct;
  $("diskBar").classList.toggle("hot", d.pct >= (alertAt || 85));
  const l = $("diskLim");
  if (lim) { l.style.display = "block"; l.style.left = lim + "%"; l.title = `retention limit ${lim}%`; } else l.style.display = "none";
}

function chip(name, state, label, small) {
  return h("div", {class: "chip " + state}, h("span", {}, name, small ? h("small", {}, small) : null), h("em", {}, label));
}

function renderScripts(rows, cron) {
  const box = $("scriptsBox");
  box.textContent = "";
  for (const r of rows || []) box.appendChild(chip(r.name, r.state === "ok" ? "ok" : r.state === "missing" ? "err" : "warn", r.state, r.mode));
  const cb = $("cronBox");
  cb.textContent = "";
  if (!cron) return;
  if (cron.present) {
    cb.appendChild(chip(cron.line, "ok", "active"));
    if (!cron.flock) cb.appendChild(h("div", {class: "hint"}, "Tip: prefix with ", h("code", {}, "flock -n /tmp/run-23h.lock"), " so a slow run can't overlap the next hour."));
  } else cb.appendChild(chip("crontab -l has no run-23h.sh line", "err", "missing"));
}

function renderDownloads(items) {
  const box = $("downloadsBox");
  box.textContent = "";
  if (!items || !items.length) { box.appendChild(h("div", {class: "empty"}, "No files yet.")); return; }
  for (const it of items) {
    const slash = it.path.indexOf("/");
    const p = slash > 0 ? h("span", {}, h("b", {}, it.path.slice(0, slash)), it.path.slice(slash)) : h("span", {}, it.path);
    box.appendChild(h(it.media ? "a" : "div", it.media ? {class: "it", href: mediaUrl(it.path), target: "_blank", rel: "noopener"} : {class: "it"}, h("time", {}, it.ts), p));
  }
}

function applyStatus(d) {
  S.status = d;
  $("activeUser").textContent = d.active_user ? "@" + d.active_user : (d.cycle.status === "running" ? "between users" : "idle");

  const procCount = d.procs ? d.procs.split("\n").length : 0;
  $("procTag").textContent = d.run_count > 1 ? `duplicate ×${d.run_count}` : `${procCount} proc`;
  setState($("procTag"), d.run_count > 1 ? "err" : procCount ? "ok" : "");
  renderProcs(d.procs);
  renderCycle(d.cycle, d.run_count);
  renderLabelFilter(d.labels);
  renderHealth(d.health || []);
  renderBoard(d.board, d.temps);
  renderSession(d.session_check);

  $("targetsTag").textContent = `${d.target_count} active`;
  $("stTargetsV").textContent = d.target_count;
  $("stFiles").textContent = Number(d.file_count).toLocaleString();
  $("stFilesSub").textContent = `+${d.files_today} today` + (d.disk ? ` · ${d.disk.free_h} free` : "");

  const sc = d.session_check;
  const scOk = sc && ["ok", "working"].includes(sc.state);
  $("stCookieV").textContent = scOk ? (sc.state === "ok" ? "Logged in" : "Working") : d.cookie_status;
  $("stCookieSub").textContent = scOk ? (sc.username ? `@${sc.username} · ` : "") + `checked ${ago(sc.ts)}` : d.cookie_info;
  setState($("stCookie"), d.cookie_ok ? "ok" : "err");
  const scBad = sc && ["logged_out", "challenge"].includes(sc.state);
  $("cookieTag").textContent = scBad ? "logged out" : scOk ? (sc.state === "ok" ? "logged in" : "working") : d.cookie_ok ? "saved" : "check";
  setState($("cookieTag"), scBad || !d.cookie_ok ? "err" : "ok");
  $("cookieInfo").textContent = d.cookie_info;
  $("navSessionDot").classList.toggle("show", !d.cookie_ok);

  $("alertBadge").textContent = `${d.alert_count} alerts`;
  setState($("alertBadge"), d.alert_count > 0 ? "err" : "ok");
  renderLines($("alertsBox"), d.alerts, "All clear — no redirects or errors in the recent log.");

  const tb = $("targetsBox");
  if (!targetsDirty && document.activeElement !== tb) tb.value = d.targets;

  renderDisk(d.disk);
  renderScripts(d.scripts, d.cycle.cron);
  renderDownloads(d.recent);
  $("logTag").textContent = d.log_size;
  $("logFiles").textContent = (d.log_files || []).map((f) => `${f.name} (${f.size})`).join(" · ");
  S.thumbs = d.thumbs;
  if (sc && ["logged_out", "challenge"].includes(sc.state)) {
    $("stCookieV").textContent = sc.state === "challenge" ? "Challenge" : "Logged out";
    $("stCookieSub").textContent = sc.msg;
    setState($("stCookie"), "err");
    $("navSessionDot").classList.add("show");
  }
  $("reqSentWrap").style.display = d.sent && d.sent.known ? "" : "none";
  if (d.sent && d.sent.known) $("stFilesSub").textContent += ` · ${d.sent.unsent} not on Discord`;
}

// ---------------------------------------------------------------- actions
async function action(act, btn) {
  await withButton(btn, async () => {
    const r = await api("/api/action", {action: act});
    toast(r.message, kindOf(r.message));
  });
  setTimeout(loadHistory, 800);
}

async function askStopAll(btn) {
  if (await askConfirm("Stop everything?", "Kills every run-23h.sh, download script and gallery-dl worker.", "Stop all")) action("stop_all", btn);
}

async function testSingleUser(btn) {
  const username = $("testUser").value.trim().replace(/^@/, "");
  if (!username) { toast("Enter a username first.", "warn"); return; }
  renderLines($("testOut"), `Running test for @${username}… (up to 60s)`, "");
  await withButton(btn, async () => {
    const r = await api("/api/test_user", {username});
    renderLines($("testOut"), r.output || r.message || "", "(no output)");
  });
}

let targetsDirty = false;
function markDirty(on) {
  targetsDirty = on;
  $("dirtyHint").textContent = on ? "● unsaved changes" : "one username per line · # for comments";
  $("dirtyHint").style.color = on ? "var(--warn)" : "";
}

async function saveTargets() {
  const targets = $("targetsBox").value;
  try {
    const r = await api("/api/targets", {targets});
    markDirty(false);
    $("targetsBox").value = r.targets ?? targets;
    toast(r.message, kindOf(r.message));
  } catch (e) { toast(`Save failed: ${e.message}`, "err"); }
}

function addTarget() {
  const inp = $("newTarget");
  const val = inp.value.trim().replace(/^@/, "");
  if (!val) return;
  const box = $("targetsBox");
  box.value = (box.value.trim() ? box.value.trim() + "\n" : "") + val + "\n";
  inp.value = "";
  saveTargets();
}

async function updateCookie(btn) {
  const sid = $("sid").value.trim();
  const rur = $("rur").value.trim();
  if (!sid) { toast("Paste a sessionid first.", "warn"); return; }
  $("cookieMsg").textContent = "Saving and testing session…";
  await withButton(btn, async () => {
    const r = await api("/api/cookie", {sid, rur});
    $("cookieMsg").textContent = r.message;
    toast(r.message, kindOf(r.message));
    if (r.saved) { $("sid").value = ""; $("rur").value = ""; }
  });
}

async function setTargetSkip(user, skip) {
  if (skip && !await askConfirm(`Skip @${user}?`, "It is commented out in targets.txt so the next cycle ignores it. You can re-enable it here any time.", "Skip")) return;
  try {
    const r = await api(skip ? "/api/targets/skip" : "/api/targets/enable", {user});
    toast(r.message, r.ok ? "ok" : "warn");
    markDirty(false);
  } catch (e) { toast(e.message, "err"); }
}

async function trimLog(btn) {
  if (!await askConfirm("Trim the log now?", "The current log is archived as stories-23h.log.1.gz (if keeping old logs is on) and emptied.", "Trim log")) return;
  await withButton(btn, async () => { const r = await api("/api/log/rotate", {}); toast(r.message, kindOf(r.message)); });
}

// ---------------------------------------------------------------- activity chart
async function loadActivity() {
  let d;
  try { d = await api("/api/activity?days=" + $("actDays").value); } catch (e) { return; }
  const days = d.days;
  const svg = $("chartSvg");
  const W = 640, H = 200, padB = 22, padT = 10;
  svg.textContent = "";
  const NS = "http://www.w3.org/2000/svg";
  const mk = (tag, attrs) => { const e = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); return e; };
  const max = Math.max(1, ...days.map((x) => x.count));
  const bw = W / days.length;
  for (let g = 1; g <= 3; g++) {
    const y = padT + (H - padB - padT) * (1 - g / 3);
    svg.appendChild(mk("line", {x1: 0, x2: W, y1: y, y2: y, stroke: "#232327", "stroke-dasharray": "2 4"}));
    const t = mk("text", {x: 2, y: y - 3, fill: "#56554f", "font-size": 9, "font-family": "IBM Plex Mono, monospace"});
    t.textContent = Math.round(max * g / 3);
    svg.appendChild(t);
  }
  const tip = $("chartTip");
  days.forEach((x, i) => {
    const bh = (H - padB - padT) * x.count / max;
    const isToday = i === days.length - 1;
    const r = mk("rect", {
      x: i * bw + bw * 0.15, width: bw * 0.7, y: H - padB - bh, height: Math.max(bh, x.count ? 2 : 1),
      fill: isToday ? "#e4ff4f" : x.count ? "#8d8c86" : "#232327",
    });
    const hit = mk("rect", {x: i * bw, width: bw, y: 0, height: H, fill: "transparent"});
    hit.addEventListener("mouseenter", () => {
      r.setAttribute("fill", "#e4ff4f");
      tip.textContent = "";
      tip.append(h("b", {}, x.count + " files"), " · " + humanBytes(x.bytes) + " · " + x.date);
      tip.style.display = "block";
      tip.style.left = ((i + 0.5) / days.length * 100) + "%";
      tip.style.top = ((H - padB - bh) / H * 100) + "%";
    });
    hit.addEventListener("mouseleave", () => { r.setAttribute("fill", isToday ? "#e4ff4f" : x.count ? "#8d8c86" : "#232327"); tip.style.display = "none"; });
    svg.appendChild(r);
    svg.appendChild(hit);
    const step = days.length > 45 ? 14 : 7;
    if ((days.length - 1 - i) % step === 0) {
      const t = mk("text", {x: i * bw + bw / 2, y: H - 6, fill: "#56554f", "font-size": 9, "text-anchor": "middle", "font-family": "IBM Plex Mono, monospace"});
      t.textContent = isToday ? "today" : x.date.slice(5);
      svg.appendChild(t);
    }
  });
  const total = days.reduce((a, x) => a + x.count, 0);
  $("actTotal").textContent = total.toLocaleString();
  $("actAvg").textContent = (total / days.length).toFixed(1);
  $("actSize").textContent = humanBytes(days.reduce((a, x) => a + x.bytes, 0));
  const zero = days.slice(0, -1).filter((x) => !x.count).length;
  $("actZero").textContent = zero;
  $("actZero").style.color = zero > days.length / 3 ? "var(--warn)" : "";
}

// ---------------------------------------------------------------- gallery
const G = { items: [], offset: 0, hasMore: false, loading: false, lastDay: null, selecting: false, selected: new Set(), thumbs: {}, fav: false, canResend: false, reqId: 0 };
let lbIndex = -1;

function mediaUrl(path) { return "/media/" + path.split("/").map(encodeURIComponent).join("/"); }
function thumbUrl(path) { return "/thumb/" + path.split("/").map(encodeURIComponent).join("/"); }

async function loadGallery(reset, fresh) {
  if (G.loading) return;
  if (!reset && !G.hasMore) return;
  G.loading = true;
  if (reset) { G.items = []; G.offset = 0; G.lastDay = null; $("gallery").textContent = ""; $("galScroll").scrollTop = 0; clearSelection(); }
  $("galSentinel").textContent = "loading…";
  const qs = new URLSearchParams({user: $("galUser").value, type: $("galType").value, limit: 48, offset: G.offset,
    q: $("galQ").value.trim(), to: $("galTo").value, from: $("galFrom").value, sent: $("galSent").value, label: $("galLabel").value});
  if (G.fav) qs.set("fav", "1");
  if (fresh) qs.set("fresh", "1");
  const myReq = ++G.reqId;
  let d;
  try { d = await api("/api/gallery?" + qs.toString()); }
  catch (e) { toast(`Gallery failed: ${e.message}`, "err"); G.loading = false; $("galSentinel").textContent = ""; return; }
  if (myReq !== G.reqId) { G.loading = false; return; }
  G.canResend = d.can_resend;
  $("galSent").style.display = d.sent_known ? "" : "none";
  if (d.oldest) { $("galTo").min = d.oldest; $("galFrom").min = d.oldest; }

  const sel = $("galUser");
  const current = sel.value;
  if (reset) {
    sel.textContent = "";
    sel.add(new Option("All users", ""));
    for (const u of d.users) sel.add(new Option("@" + u, u));
    sel.value = d.users.includes(current) ? current : "";
  }
  $("zipBtn").disabled = !sel.value;
  G.thumbs = d.thumbs;
  G.hasMore = d.has_more;
  G.offset += d.items.length;
  $("galCount").textContent = `${G.offset} / ${d.total}`;
  const g = $("gallery");
  if (reset && !d.items.length) g.appendChild(h("div", {class: "gal-empty"}, hasFilters() ? "No matches for these filters." : "Nothing here yet."));
  for (const it of d.items) {
    if (it.day !== G.lastDay) {
      G.lastDay = it.day;
      g.appendChild(h("div", {class: "day-h"}, h("b", {}, dayLabel(it.day)), h("span", {}, it.day)));
    }
    const idx = G.items.length;
    G.items.push(it);
    g.appendChild(makeTile(it, idx));
  }
  $("galSentinel").textContent = G.hasMore ? "" : (G.offset ? "— end —" : "");
  G.loading = false;
  // Keep filling if the sentinel is still on screen.
  requestAnimationFrame(() => { if (G.hasMore && isVisible($("galSentinel"))) loadGallery(false); });
}

function isVisible(el) {
  const r = el.getBoundingClientRect(), box = $("galScroll").getBoundingClientRect();
  return r.top < Math.min(innerHeight, box.bottom) + 400 && r.bottom > 0;
}

function dayLabel(day) {
  const d = new Date(day + "T12:00:00");
  const t = new Date(); t.setHours(12, 0, 0, 0);
  const diff = Math.round((t - d) / 86400000);
  if (diff === 0) return "Today";
  if (diff === 1) return "Yesterday";
  return d.toLocaleDateString([], {weekday: "long", month: "short", day: "numeric"});
}

function makeTile(it, idx) {
  const tile = h("div", {class: "tile", "data-path": it.path, "data-idx": idx});
  tile.onclick = () => G.selecting ? toggleSel(tile, it.path) : openLb(idx);
  let el;
  const useThumb = G.thumbs[it.type];
  if (useThumb) {
    el = h("img", {src: thumbUrl(it.path), loading: "lazy", alt: ""});
    el.onerror = () => {
      el.onerror = null;
      if (it.type === "image") el.src = mediaUrl(it.path);
      else el.replaceWith(videoEl(it));
    };
  } else if (it.type === "image") {
    el = h("img", {src: mediaUrl(it.path), loading: "lazy", alt: ""});
  } else {
    el = videoEl(it);
  }
  tile.appendChild(el);
  if (it.type === "video") {
    tile.appendChild(h("span", {class: "kind"}, "VIDEO"));
    tile.onmouseenter = () => {
      if (G.selecting || tile.querySelector(".prev")) return;
      const v = h("video", {class: "prev", src: mediaUrl(it.path), muted: true, autoplay: true, loop: true, playsinline: true});
      v.muted = true;
      tile.insertBefore(v, tile.children[1]);
    };
    tile.onmouseleave = () => { const v = tile.querySelector(".prev"); if (v) v.remove(); };
  }
  tile.appendChild(h("span", {class: "chk"}, "✓"));
  const star = h("button", {class: "star" + (it.fav ? " on" : ""), title: "Favourite (protected from cleanup)", onclick: (e) => { e.stopPropagation(); toggleFav(it, star); }}, it.fav ? "★" : "☆");
  tile.appendChild(star);
  if (it.sent === true) tile.appendChild(h("span", {class: "dc sent", title: "Sent to Discord"}, "SENT"));
  else if (it.sent === false) tile.appendChild(h("span", {class: "dc unsent", title: "Not sent to Discord yet"}, "NOT SENT"));
  tile.appendChild(h("div", {class: "cap"}, h("b", {}, "@" + it.user), `${it.time} · ${it.size}`));
  if (G.selected.has(it.path)) tile.classList.add("sel");
  return tile;
}

function hasFilters() {
  return !!($("galQ").value.trim() || $("galTo").value || $("galFrom").value || $("galSent").value || $("galLabel").value || G.fav || $("galUser").value || $("galType").value);
}
function clearGalFilters() {
  for (const id of ["galQ", "galTo", "galFrom", "galSent", "galLabel", "galUser", "galType"]) $(id).value = "";
  G.fav = false; $("favBtn").classList.remove("on"); $("favBtn").textContent = "☆ Favourites";
  loadGallery(true);
}
function toggleFavFilter() {
  G.fav = !G.fav;
  $("favBtn").classList.toggle("on", G.fav);
  $("favBtn").textContent = G.fav ? "★ Favourites" : "☆ Favourites";
  loadGallery(true);
}
let qTimer = null;
$("galQ").addEventListener("input", () => { clearTimeout(qTimer); qTimer = setTimeout(() => loadGallery(true), 350); });

async function toggleFav(it, starEl) {
  const on = !it.fav;
  try {
    const r = await api("/api/favorite", {path: it.path, on});
    if (!r.ok) { toast(r.message, "err"); return; }
    it.fav = on;
    if (starEl) { starEl.classList.toggle("on", on); starEl.textContent = on ? "★" : "☆"; }
    const t = $("gallery").querySelector(`.tile[data-path="${CSS.escape(it.path)}"] .star`);
    if (t && t !== starEl) { t.classList.toggle("on", on); t.textContent = on ? "★" : "☆"; }
    if (lbIndex >= 0 && G.items[lbIndex] === it) updateLbButtons(it);
  } catch (e) { toast(e.message, "err"); }
}

function videoEl(it) {
  const v = h("video", {src: mediaUrl(it.path) + "#t=0.5", preload: "metadata", playsinline: true});
  v.muted = true;
  return v;
}

const galObserver = new IntersectionObserver((en) => { if (en[0].isIntersecting) loadGallery(false); }, {root: $("galScroll"), rootMargin: "400px"});
galObserver.observe($("galSentinel"));

function openUserGallery(user) {
  const sel = $("galUser");
  if (![...sel.options].some((o) => o.value === user)) sel.add(new Option("@" + user, user));
  sel.value = user;
  loadGallery(true);
  $("gallery-sec").scrollIntoView();
  $("galScroll").scrollTop = 0;
}

function downloadZip() {
  const u = $("galUser").value;
  if (!u) return;
  const a = h("a", {href: "/api/zip?user=" + encodeURIComponent(u), download: ""});
  document.body.appendChild(a); a.click(); a.remove();
  toast(`Building ZIP for @${u}… the download starts in a moment.`, "ok");
}

// selection
function toggleSelect() {
  G.selecting = !G.selecting;
  $("gallery").classList.toggle("selecting", G.selecting);
  $("selBtn").classList.toggle("on", G.selecting);
  $("selBtn").textContent = G.selecting ? "☑ Selecting" : "☐ Select";
  if (!G.selecting) clearSelection();
  updateSelBar();
}
function toggleSel(tile, path) {
  if (G.selected.has(path)) { G.selected.delete(path); tile.classList.remove("sel"); }
  else { G.selected.add(path); tile.classList.add("sel"); }
  updateSelBar();
}
function selectAllLoaded() {
  for (const t of $("gallery").querySelectorAll(".tile")) { G.selected.add(t.dataset.path); t.classList.add("sel"); }
  updateSelBar();
}
function clearSelection() {
  G.selected.clear();
  for (const t of $("gallery").querySelectorAll(".tile.sel")) t.classList.remove("sel");
  updateSelBar();
}
function updateSelBar() {
  $("selbar").classList.toggle("show", G.selecting);
  $("selCount").textContent = `${G.selected.size} selected`;
}

async function deletePaths(paths) {
  const r = await api("/api/media/delete", {paths});
  toast(r.message, kindOf(r.message));
  for (const p of paths) {
    const t = $("gallery").querySelector(`.tile[data-path="${CSS.escape(p)}"]`);
    if (t) t.remove();
  }
  loadActivity();
  return r;
}

async function deleteSelected() {
  const paths = [...G.selected];
  if (!paths.length) { toast("Nothing selected.", "warn"); return; }
  if (!await askConfirm(`Delete ${paths.length} file(s)?`, "They are removed from the disk permanently.", "Delete")) return;
  try { await deletePaths(paths); G.selected.clear(); updateSelBar(); } catch (e) { toast(e.message, "err"); }
}

// lightbox
function openLb(i) {
  if (!G.items.length) return;
  lbIndex = (i + G.items.length) % G.items.length;
  const it = G.items[lbIndex];
  if (it.deleted) { const dir = i >= lbIndex ? 1 : -1; return; }
  const box = $("lbMedia");
  box.textContent = "";
  const el = it.type === "video"
    ? h("video", {controls: true, autoplay: true, playsinline: true, src: mediaUrl(it.path)})
    : h("img", {alt: "", src: mediaUrl(it.path)});
  box.appendChild(el);
  $("lbTitle").textContent = "@" + it.user;
  updateLbButtons(it);
  const info = $("lbInfo");
  info.textContent = `${lbIndex + 1} / ${G.items.length}${G.hasMore ? "+" : ""} · ${it.day} ${it.time} · ${it.size} · `;
  info.appendChild(h("a", {href: mediaUrl(it.path), download: it.path.split("/").pop()}, "download"));
  $("lightbox").classList.add("open");
  document.body.style.overflow = "hidden";
  if (G.hasMore && lbIndex >= G.items.length - 3) loadGallery(false);
}
function updateLbButtons(it) {
  $("lbFav").textContent = it.fav ? "★ Favourite" : "☆ Favourite";
  $("lbFav").classList.toggle("on", !!it.fav);
  $("lbResend").style.display = G.canResend && it.sent !== true ? "" : "none";
  $("lbResend").textContent = it.sent === false ? "↗ Send to Discord" : "↗ Resend to Discord";
}
function favCurrent() { if (lbIndex >= 0) toggleFav(G.items[lbIndex]); }
async function resendCurrent(btn) {
  if (lbIndex < 0) return;
  const it = G.items[lbIndex];
  await withButton(btn, async () => {
    toast("Uploading to Discord…", "");
    const r = await api("/api/resend", {path: it.path});
    toast(r.message, r.ok ? "ok" : "err");
    if (r.ok) {
      it.sent = true;
      updateLbButtons(it);
      const t = $("gallery").querySelector(`.tile[data-path="${CSS.escape(it.path)}"] .dc`);
      if (t) { t.className = "dc sent"; t.textContent = "SENT"; }
    }
  });
}

function closeLb() {
  $("lightbox").classList.remove("open");
  $("lbMedia").textContent = "";
  document.body.style.overflow = "";
  lbIndex = -1;
}
function stepLb(n) {
  if (lbIndex < 0) return;
  let i = lbIndex;
  for (let k = 0; k < G.items.length; k++) {
    i = (i + n + G.items.length) % G.items.length;
    if (!G.items[i].deleted) return openLb(i);
  }
  closeLb();
}
async function deleteCurrent() {
  if (lbIndex < 0) return;
  const it = G.items[lbIndex];
  if (!await askConfirm("Delete this file?", it.path, "Delete")) return;
  try {
    await deletePaths([it.path]);
    it.deleted = true;
    if (G.items.every((x) => x.deleted)) closeLb(); else stepLb(1);
  } catch (e) { toast(e.message, "err"); }
}

document.addEventListener("keydown", (e) => {
  if ($("editor").classList.contains("open")) {
    if (e.key === "Escape") closeEditor();
    if (e.key === "Enter" && e.target.id === "edLabels") saveEditor();
    return;
  }
  if ($("confirm").classList.contains("open")) {
    if (e.key === "Escape") closeConfirm(false);
    return;
  }
  if (lbIndex < 0) return;
  if (e.key === "Escape") closeLb();
  else if (e.key === "ArrowLeft") stepLb(-1);
  else if (e.key === "ArrowRight") stepLb(1);
  else if (e.key === "Delete") deleteCurrent();
  else if (e.key === "f" || e.key === "F") favCurrent();
});

// ---------------------------------------------------------------- storage
let dupePoll = null;
async function dupesScan(btn) {
  await withButton(btn, async () => {
    const r = await api("/api/dupes", {op: "scan"});
    toast(r.message, kindOf(r.message));
  });
  pollDupes();
}
async function pollDupes() {
  clearTimeout(dupePoll);
  let d;
  try { d = await api("/api/dupes"); } catch (e) { return; }
  renderDupes(d);
  if (d.state === "running") dupePoll = setTimeout(pollDupes, 1000);
}
function renderDupes(d) {
  const tag = $("dupeTag");
  tag.textContent = d.state;
  setState(tag, d.state === "running" ? "acc" : d.state === "error" ? "err" : d.state === "done" ? (d.extra_count ? "warn" : "ok") : "");
  $("dupeScanBtn").disabled = d.state === "running";
  $("dupeRmBtn").disabled = !(d.state === "done" && d.extra_count);
  const list = $("dupeList");
  list.textContent = "";
  if (d.state === "running") { $("dupeNum").textContent = "…"; $("dupeSub").textContent = d.progress || "scanning"; return; }
  if (d.state === "error") { $("dupeNum").textContent = "!"; $("dupeSub").textContent = d.error; return; }
  if (d.state !== "done") { $("dupeNum").textContent = "—"; $("dupeSub").textContent = "Run a scan to check."; return; }
  $("dupeNum").textContent = d.extra_count;
  $("dupeSub").textContent = d.extra_count ? `duplicate file(s) · ${d.extra_h} wasted` : "No duplicates found.";
  for (const g of d.groups) {
    list.appendChild(h("div", {}, h("b", {}, "keep "), g.keep, ...g.extras.map((x) => h("span", {}, "✕ " + x))));
  }
}
async function dupesRemove(btn) {
  const n = $("dupeNum").textContent;
  if (!await askConfirm(`Remove ${n} duplicate(s)?`, "The oldest copy of each file is kept; the others are deleted.", "Remove")) return;
  await withButton(btn, async () => {
    const r = await api("/api/dupes", {op: "remove"});
    toast(r.message, kindOf(r.message));
  });
  pollDupes();
  loadGallery(true);
}

async function saveRetention(btn) {
  await withButton(btn, async () => {
    const r = await api("/api/settings", {retention_days: $("setRetention").value || 0, disk_max_pct: $("setDiskMax").value || 0, retention_require_sent: $("setReqSent").checked});
    toast(r.message, kindOf(r.message));
    if (r.settings) applySettings(r.settings);
  });
}

async function runCleanup(dry, btn) {
  if (!dry) {
    const preview = await api("/api/cleanup", {dry_run: true});
    if (!preview.files) { renderLines($("cleanupOut"), preview.message, ""); toast(preview.message, "warn"); return; }
    if (!await askConfirm("Run cleanup now?", preview.message + "\nThis cannot be undone.", "Delete files")) return;
  }
  await withButton(btn, async () => {
    const r = await api("/api/cleanup", {dry_run: dry});
    const lines = [r.message];
    if (r.sample && r.sample.length) lines.push("", "Oldest first, e.g.:", ...r.sample.map((s) => "  " + s));
    renderLines($("cleanupOut"), lines.join("\n"), "");
    if (!dry) { toast(r.message, "ok"); loadGallery(true); loadActivity(); }
  });
}

// ---------------------------------------------------------------- settings
function applySettings(s) {
  S.settings = s;
  $("tgChat").value = s.tg_chat || "";
  $("tgToken").value = "";
  $("tgToken").placeholder = s.tg_token_hint ? `saved (${s.tg_token_hint}) — paste to replace` : "123456:ABC…";
  const chans = [s.tg_configured ? "telegram" : "", s.alert_discord && s.discord_configured ? "discord" : ""].filter(Boolean);
  $("tgTag").textContent = chans.length ? chans.join(" + ") : "not set";
  setState($("tgTag"), chans.length ? "ok" : "");
  $("alDiscord").checked = s.alert_discord;
  $("dcHook").value = "";
  $("dcHook").placeholder = s.discord_hint ? `saved (${s.discord_hint}) — paste to replace` : (s.discord_source === "env" ? "using the webhook from .env" : "https://discord.com/api/webhooks/…");
  const envHint = $("envHint");
  envHint.textContent = "";
  if (s.env_keys && s.env_keys.length) envHint.append("Using ", h("b", {}, s.env_file), " → ", h("b", {}, s.env_keys.join(", ")), ". Fill a field below only to override it.");
  else envHint.append("Nothing usable found in ", h("b", {}, s.env_file), ". Create a bot with @BotFather and paste the token + chat ID below.");
  $("alSession").checked = s.alert_session;
  $("alOverdue").checked = s.alert_overdue;
  $("alDup").checked = s.alert_duplicates;
  $("alDisk").checked = s.alert_disk;
  $("alCycle").checked = s.alert_cycle_summary;
  $("alSkip").checked = s.alert_skip;
  $("alRate").checked = s.alert_rate;
  $("alBoard").checked = s.alert_board;
  $("setSessH").value = s.session_check_hours;
  $("setTemp").value = s.temp_alert_c;
  $("setRate").checked = s.rate_backoff;
  $("setRateN").value = s.rate_pause_after;
  $("setRateMin").value = s.rate_pause_minutes;
  $("setReqSent").checked = s.retention_require_sent;
  $("setBkOn").checked = s.backup_enabled;
  $("setBkHour").value = s.backup_hour;
  $("setBkKeep").value = s.backup_keep;
  $("setBkDir").value = s.backup_dir || "";
  $("setAutoSkip").checked = s.auto_skip_notfound;
  $("setDiskAlert").value = s.disk_alert_pct;
  $("setCycleHours").value = s.cycle_hours;
  $("setNextFrom").value = s.next_from;
  $("setLogMax").value = s.log_max_mb;
  $("setLogKeep").value = s.log_keep;
  $("setRetention").value = s.retention_days;
  $("setDiskMax").value = s.disk_max_pct;
  const on = s.retention_days || s.disk_max_pct;
  $("retTag").textContent = on ? [s.retention_days ? `${s.retention_days}d` : "", s.disk_max_pct ? `≤${s.disk_max_pct}%` : ""].filter(Boolean).join(" · ") : "off";
  setState($("retTag"), on ? "acc" : "");
  $("tgLast").textContent = [
    s.tg_last ? `Telegram: ${s.tg_last.ok ? "sent" : "failed"} ${ago(s.tg_last.ts)} — ${s.tg_last.msg}` : "",
    s.discord_last ? `Discord: ${s.discord_last.ok ? "sent" : "failed"} ${ago(s.discord_last.ts)} — ${s.discord_last.msg}` : "",
  ].filter(Boolean).join("  ·  ");
  if (s.cleanup_last) $("cleanupOut").textContent === "No preview yet." && renderLines($("cleanupOut"), `Last cleanup ${ago(s.cleanup_last.ts)}: ${s.cleanup_last.files} file(s), ${humanBytes(s.cleanup_last.bytes)}.`, "");
  if (S.status) renderDisk(S.status.disk);
}

async function loadSettings() {
  try { applySettings(await api("/api/settings")); } catch (e) {}
}

async function saveSettings(btn) {
  const body = {
    tg_chat: $("tgChat").value.trim(),
    alert_session: $("alSession").checked, alert_overdue: $("alOverdue").checked,
    alert_duplicates: $("alDup").checked, alert_disk: $("alDisk").checked, alert_cycle_summary: $("alCycle").checked, alert_skip: $("alSkip").checked, alert_discord: $("alDiscord").checked,
    alert_rate: $("alRate").checked, alert_board: $("alBoard").checked,
    session_check_hours: $("setSessH").value, temp_alert_c: $("setTemp").value,
    rate_backoff: $("setRate").checked, rate_pause_after: $("setRateN").value, rate_pause_minutes: $("setRateMin").value, auto_skip_notfound: $("setAutoSkip").checked,
    disk_alert_pct: $("setDiskAlert").value, cycle_hours: $("setCycleHours").value, next_from: $("setNextFrom").value,
    log_max_mb: $("setLogMax").value, log_keep: $("setLogKeep").value,
  };
  const tok = $("tgToken").value.trim();
  if (tok) body.tg_token = tok;
  const hook = $("dcHook").value.trim();
  if (hook) body.discord_webhook = hook;
  await withButton(btn, async () => {
    const r = await api("/api/settings", body);
    toast(r.message, r._ok ? "ok" : "err");
    if (r.settings) { applySettings(r.settings); loadSettings(); }
  });
}

async function tgTest(btn) {
  await withButton(btn, async () => {
    const r = await api("/api/telegram_test", {});
    toast(r.message, r.ok ? "ok" : "err");
    loadSettings();
  });
}

async function dcTest(btn) {
  await withButton(btn, async () => {
    const r = await api("/api/discord_test", {});
    toast(r.message, r.ok ? "ok" : "err");
    loadSettings();
  });
}

async function tgClear(btn) {
  if (!await askConfirm("Clear overrides?", "Removes the token, chat ID and webhook saved in the dashboard. Values from .env are still used.", "Clear")) return;
  await withButton(btn, async () => {
    const r = await api("/api/settings", {tg_clear: true, discord_webhook: ""});
    toast("Overrides cleared.", "ok");
    if (r.settings) applySettings(r.settings);
  });
}

// ---------------------------------------------------------------- nav highlight & boot
const navLinks = [...document.querySelectorAll("#nav a")];
const sections = navLinks.map((a) => document.querySelector(a.getAttribute("href")));
const io = new IntersectionObserver((entries) => {
  for (const en of entries) if (en.isIntersecting)
    navLinks.forEach((a) => a.classList.toggle("on", a.getAttribute("href") === "#" + en.target.id));
}, {rootMargin: "-20% 0px -70% 0px"});
sections.forEach((s) => s && io.observe(s));

$("targetsBox").addEventListener("input", () => markDirty(true));
$("liveToggle").addEventListener("change", () => $("liveToggle").checked ? connect() : disconnect());
document.addEventListener("visibilitychange", () => {
  // Save the board some work when the tab is hidden.
  if (document.hidden) { if (es) { es.close(); es = null; setSync("off", "paused (tab hidden)"); } }
  else if ($("liveToggle").checked && !es) connect();
});

loadSettings();
connect();
loadGallery(true);
loadActivity();
pollDupes();
loadHistory();
loadBackups();
setInterval(loadActivity, 5 * 60 * 1000);
setInterval(() => { if (!document.hidden) loadHistory(); }, 15000);
setInterval(() => { if (!document.hidden) loadBackups(); }, 60000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, data, code=200):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self):
        if not PASSWORD:
            return True
        hdr = self.headers.get("Authorization", "")
        if hdr.startswith("Basic "):
            try:
                _user, _, pw = base64.b64decode(hdr[6:]).decode().partition(":")
                if hmac.compare_digest(pw, PASSWORD):
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="IG Dashboard"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    # ---------- GET
    def do_GET(self):
        _req.ip = self.client_address[0]
        if not self.authorized():
            return
        url = urlparse(self.path)
        path, q = url.path, parse_qs(url.query)
        qv = lambda k, d="": q.get(k, [d])[0]
        try:
            if path == "/":
                raw = HTML.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif path == "/api/status":
                d = build_status()
                d["log"] = "\n".join(LOG.last(200))
                self.send_json(d)
            elif path == "/api/events":
                self.stream_events()
            elif path == "/api/gallery":
                kind = qv("type") if qv("type") in ("image", "video") else ""
                try:
                    limit = max(1, min(500, int(qv("limit", "48"))))
                    offset = max(0, int(qv("offset", "0")))
                except ValueError:
                    limit, offset = 48, 0
                self.send_json(get_gallery(qv("user"), kind, limit, offset, force=qv("fresh") == "1",
                                           q=qv("q")[:100], date_from=qv("from"), date_to=qv("to"),
                                           fav=qv("fav") == "1", sent=qv("sent"), label=qv("label")))
            elif path == "/api/activity":
                try:
                    days = max(7, min(120, int(qv("days", "30"))))
                except ValueError:
                    days = 30
                self.send_json({"days": get_activity(days, qv("user"))})
            elif path == "/api/settings":
                d = SETTINGS.public()
                d["tg_last"] = STATE.get("tg_last")
                d["discord_last"] = STATE.get("discord_last")
                d["cleanup_last"] = STATE.get("cleanup_last")
                self.send_json(d)
            elif path == "/api/dupes":
                self.send_json(dupes_status())
            elif path == "/api/history":
                hist = STATE.get("history", []) or []
                self.send_json({"items": list(reversed(hist[-200:]))})
            elif path == "/api/backups":
                self.send_json({"items": list_backups(), "dir": str(backup_dir()), "last": STATE.get("backup_last")})
            elif path.startswith("/api/backup/"):
                name = unquote(path[len("/api/backup/"):])
                fp = backup_dir() / name
                if not BACKUP_NAME_RE.match(name) or not fp.is_file():
                    self.send_json({"message": "Not found"}, 404)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/gzip")
                    self.send_header("Content-Length", str(fp.stat().st_size))
                    self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                    self.end_headers()
                    with open(fp, "rb") as f:
                        shutil.copyfileobj(f, self.wfile)
            elif path == "/api/zip":
                self.send_zip(qv("user"))
            elif path.startswith("/media/"):
                fp = resolve_media(unquote(path[len("/media/"):]))
                if not fp:
                    self.send_json({"message": "Not found"}, 404)
                else:
                    self.serve_file(fp, mimetypes.guess_type(fp.name)[0] or "application/octet-stream")
            elif path.startswith("/thumb/"):
                fp = resolve_media(unquote(path[len("/thumb/"):]))
                t = make_thumb(fp) if fp else None
                if not t:
                    self.send_json({"message": "No thumbnail"}, 404)
                else:
                    self.serve_file(t, "image/jpeg", cache="private, max-age=604800")
            else:
                self.send_json({"message": "Not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def stream_events(self):
        """Server-Sent Events: status every 3s, new log lines as they arrive."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def send(event, data):
            self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        try:
            init = LOG.since(0)[-200:]
            last_seq = init[-1][0] if init else LOG.head()
            send("log", {"reset": True, "lines": [l for _s, l in init]})
            send("status", build_status())
            last_status = last_ping = time.time()
            while True:
                time.sleep(1)
                new = LOG.since(last_seq)
                if new:
                    last_seq = new[-1][0]
                    send("log", {"reset": False, "lines": [l for _s, l in new][-500:]})
                now = time.time()
                if now - last_status >= 3:
                    send("status", build_status())
                    last_status = now
                elif now - last_ping >= 15:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = now
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def serve_file(self, fp, ctype, cache="private, max-age=3600"):
        size = fp.stat().st_size
        start, end, partial = 0, size - 1, False
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", "").strip())
        if m and size > 0 and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            partial = True
        length = end - start + 1 if size else 0
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache)
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(fp, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def send_zip(self, user):
        if not USERNAME_RE.match(user or ""):
            self.send_json({"message": "Pick a user first."}, 400)
            return
        data = scan_downloads()
        rels = [rel for _m, rel, _s in data["files"] if media_kind(rel) and owner_of(rel).lower() == user.lower()]
        if not rels:
            self.send_json({"message": "No files for that user."}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         f'attachment; filename="{user}-{time.strftime("%Y%m%d")}.zip"')
        self.end_headers()
        # Stored (no compression): media is already compressed and the SBC CPU is slow.
        with zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
            for rel in rels:
                fp = resolve_media(rel)
                if fp:
                    z.write(fp, arcname=rel.replace(os.sep, "/"))

    def do_HEAD(self):
        """Answer HEAD (curl -I, uptime monitors) without a body."""
        _req.ip = self.client_address[0]
        if PASSWORD and not self.headers.get("Authorization", "").startswith("Basic "):
            self.authorized()
            return
        if not self.authorized():
            return
        path = urlparse(self.path).path
        if path in ("/", "/api/status"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if path == "/" else "application/json")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    # ---------- POST
    def do_POST(self):
        _req.ip = self.client_address[0]
        if not self.authorized():
            return
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self.send_json({"message": "Content-Type must be application/json"}, 415)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, json.JSONDecodeError):
            self.send_json({"message": "Invalid JSON body"}, 400)
            return

        path = urlparse(self.path).path
        try:
            if path == "/api/action":
                act = body.get("action")
                if act == "force_run":
                    self.send_json({"message": force_run()})
                elif act == "kill_dup":
                    self.send_json({"message": kill_duplicates()})
                elif act == "stop_all":
                    self.send_json({"message": stop_all()})
                elif act == "resume":
                    ok = MONITOR.resume_run("manual")
                    self.send_json({"message": "Resumed the download run." if ok else "Nothing was paused."})
                else:
                    self.send_json({"message": "Unknown action"}, 400)
            elif path == "/api/test_user":
                user = str(body.get("username", "")).strip().lstrip("@")
                if not USERNAME_RE.match(user):
                    self.send_json({"output": "Invalid username."}, 400)
                    return
                self.send_json({"output": test_user(user)})
            elif path == "/api/targets":
                text, dropped = normalize_targets(str(body.get("targets", "")))
                TARGETS.write_text(text)
                record("save targets", f"{sum(1 for l in text.splitlines() if l and not l.startswith('#'))} active")
                msg = "Saved targets.txt."
                if dropped:
                    msg += f" Skipped invalid line(s): {', '.join(dropped)}"
                self.send_json({"message": msg, "targets": text})
            elif path in ("/api/targets/skip", "/api/targets/enable"):
                user = str(body.get("user", "")).strip().lstrip("@")
                if not USERNAME_RE.match(user):
                    self.send_json({"message": "Invalid username."}, 400)
                    return
                if path.endswith("skip"):
                    ok = skip_target(user, "manual")
                    msg = f"@{user} skipped - it stays in targets.txt as a comment." if ok else f"@{user} is not an active target."
                else:
                    ok = enable_target(user)
                    msg = f"@{user} re-enabled." if ok else f"@{user} was not skipped."
                self.send_json({"message": msg, "ok": ok})
            elif path == "/api/cookie":
                saved, msg = save_cookie(str(body.get("sid", "")), str(body.get("rur", "")))
                self.send_json({"message": msg, "saved": saved}, 200 if saved else 400)
            elif path == "/api/settings":
                try:
                    SETTINGS.update(body)
                except ValueError as e:
                    self.send_json({"message": str(e)}, 400)
                    return
                keys = [k for k in body if k not in ("tg_token", "discord_webhook")]
                if "tg_token" in body or "discord_webhook" in body:
                    keys.append("credentials")
                record("settings", ", ".join(keys))
                self.send_json({"message": "Settings saved.", "settings": SETTINGS.public()})
            elif path == "/api/telegram_test":
                ok, msg = tg_send(f"[{HOSTNAME}] Test message from the IG story dashboard.")
                self.send_json({"message": "Telegram: " + msg, "ok": ok}, 200 if ok else 400)
            elif path == "/api/discord_test":
                ok, msg = discord_send(f"[{HOSTNAME}] Test alert from the IG story dashboard.")
                self.send_json({"message": "Discord: " + msg, "ok": ok}, 200 if ok else 400)
            elif path == "/api/log/rotate":
                msg = rotate_log(force=True)
                record("log trim", msg)
                self.send_json({"message": msg})
            elif path == "/api/cleanup":
                self.send_json(cleanup(dry_run=bool(body.get("dry_run", True))))
            elif path == "/api/media/delete":
                paths = body.get("paths") or []
                if not isinstance(paths, list) or not paths:
                    self.send_json({"message": "No files selected."}, 400)
                    return
                deleted, freed, skipped = delete_media([str(p) for p in paths[:2000]])
                record("delete media", f"{deleted} file(s): " + ", ".join(str(p) for p in paths[:5])
                       + (" ..." if len(paths) > 5 else ""))
                msg = f"Deleted {deleted} file(s), freed {human_size(freed)}."
                if skipped:
                    msg += f" Skipped {skipped}."
                self.send_json({"message": msg, "deleted": deleted})
            elif path == "/api/session_check":
                res = session_check("manual")
                self.send_json({"message": res["msg"], "result": res}, 200)
            elif path == "/api/favorite":
                rel = str(body.get("path", ""))
                ok = set_favorite(rel, bool(body.get("on")))
                self.send_json({"message": "Saved." if ok else "File not found.", "ok": ok}, 200 if ok else 404)
            elif path == "/api/resend":
                ok, msg = discord_upload(str(body.get("path", "")))
                invalidate_scan()
                self.send_json({"message": msg, "ok": ok}, 200 if ok else 400)
            elif path == "/api/backup_now":
                ok, msg = make_backup()
                self.send_json({"message": msg, "ok": ok}, 200 if ok else 500)
            elif path == "/api/targets/meta":
                user = str(body.get("user", "")).strip().lstrip("@")
                if not USERNAME_RE.match(user):
                    self.send_json({"message": "Invalid username."}, 400)
                    return
                labels = body.get("labels") or []
                if isinstance(labels, str):
                    labels = [l for l in re.split(r"[,\s]+", labels) if l]
                set_target_meta(user, body.get("note", ""), labels)
                record("target notes", f"@{user}")
                self.send_json({"message": f"Saved notes for @{user}.", "labels": all_labels()})
            elif path == "/api/dupes":
                op = body.get("op")
                if op == "scan":
                    self.send_json({"message": dupes_start()})
                elif op == "remove":
                    self.send_json({"message": dupes_remove()})
                else:
                    self.send_json({"message": "Unknown op"}, 400)
            else:
                self.send_json({"message": "Not found"}, 404)
        except Exception as e:
            self.send_json({"message": f"Server error: {e}"}, 500)


if __name__ == "__main__":
    import sys
    if HOST_WARNING:
        print("WARNING:", HOST_WARNING, flush=True)
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as e:
        print(f"ERROR: cannot listen on {HOST}:{PORT} - {e}. "
              f"Is another copy already running? (check: ss -ltnp | grep {PORT})", flush=True)
        sys.exit(1)
    server.daemon_threads = True
    MONITOR.start()
    auth = "Basic auth ON" if PASSWORD else "no password (set DASH_PASSWORD)"
    extras = f"thumbs: images={'on' if PIL_OK else 'off (apt install python3-pil)'}, " \
             f"videos={'on' if FFMPEG else 'off (apt install ffmpeg)'}"
    print(f"Dashboard running on http://{HOST}:{PORT} [{auth}] [{extras}]", flush=True)
    server.serve_forever()
