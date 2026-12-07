"""Remote access from a phone through Tailscale (`tailscale serve` → 127.0.0.1).

The server keeps listening on 127.0.0.1 only. A request is *remote* when it names the configured `*.ts.net`
host or carries any proxy header; a remote request needs remote access switched on, a PIN login, and is not
allowed to touch secrets or the Mac itself. Configuration lives in remote.json next to settings.json.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..settings import settings_path

DEFAULT_PORT = 8765
COOKIE = "fm_remote"
SESSION_DAYS = 30
MIN_PIN = 6
MAX_PIN = 128
MAX_FAILS = 5
LOCK_SECONDS = 15 * 60
MAX_SESSIONS = 20
_ITERATIONS = 200_000
_HOST_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+ts\.net(?::\d{1,5})?$")
_PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip")
_TAILSCALE_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def config_path(settings_file: Path | None = None) -> Path:
    return (settings_file or settings_path()).with_name("remote.json")


def load_config(path: Path | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"enabled": False, "host": "", "port": DEFAULT_PORT, "pin": "", "sessions": {}}
    try:
        raw = json.loads((path or config_path()).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data.update(raw)
    except (OSError, ValueError):
        pass
    if not isinstance(data.get("sessions"), dict):
        data["sessions"] = {}
    return data


def normalize_host(value: str) -> str:
    """`https://Mac.tail1234.ts.net/` → `mac.tail1234.ts.net`. "" stays ""; anything but *.ts.net is refused."""
    host = (value or "").strip().lower()
    host = re.sub(r"^https?://", "", host).split("/")[0].rstrip(".")
    host = host.removesuffix(":443")
    if host and not _HOST_RE.match(host):
        raise ValueError("Tên máy phải có dạng ten-may.tailxxxx.ts.net (tên miền Tailscale của Mac).")
    return host


def tailscale_binary() -> str | None:
    return shutil.which("tailscale") or (_TAILSCALE_APP if os.access(_TAILSCALE_APP, os.X_OK) else None)


def detect_host() -> str:
    """This Mac's Tailscale name, "" when Tailscale is missing or signed out."""
    binary = tailscale_binary()
    if not binary:
        return ""
    try:
        out = subprocess.run([binary, "status", "--json"], capture_output=True, text=True, timeout=5,
                             stdin=subprocess.DEVNULL).stdout
        return normalize_host(str(json.loads(out)["Self"]["DNSName"]))
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return ""


def _hash_pin(pin: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), _ITERATIONS).hex()
    return f"{salt}${digest}"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Locked(Exception):
    def __init__(self, wait: int) -> None:
        super().__init__(wait)
        self.wait = wait


class KeepAwake:
    """Hold `caffeinate` while remote access is on, so the Mac does not idle-sleep. `-w` ends it with us."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None

    def set(self, on: bool) -> None:
        running = self.proc is not None and self.proc.poll() is None
        if on and not running and sys.platform == "darwin" and os.access("/usr/bin/caffeinate", os.X_OK):
            self.proc = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif not on and running:
            self.proc.terminate()
            self.proc.wait(timeout=5)
            self.proc = None

    @property
    def active(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


class Remote:
    def __init__(self, path: Path, port: int, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.port = port  # the port this server really listens on
        self.clock = clock
        self.lock = threading.Lock()
        self.fails = 0
        self.locked_until = 0.0
        self.awake = KeepAwake()
        self.live = False  # True once a real server runs (not in tests / queue restore): only then keep awake

    def config(self) -> dict[str, Any]:
        return load_config(self.path)

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)

    def activate(self) -> None:
        self.live = True
        self.sync_awake()

    def sync_awake(self) -> None:
        if self.live:
            self.awake.set(bool(self.config()["enabled"]))

    # ---- which requests are remote ----

    def is_remote(self, headers: Any) -> bool:
        if any(h in headers for h in _PROXY_HEADERS) or any(k.lower().startswith("tailscale-") for k in headers.keys()):
            return True
        return headers.get("host", "").lower().removesuffix(":443").endswith(".ts.net")

    def host_allowed(self, headers: Any, cfg: dict[str, Any]) -> bool:
        host = headers.get("host", "").lower().removesuffix(":443")
        return bool(cfg["enabled"] and cfg["host"] and cfg["pin"] and host == cfg["host"])

    # ---- configuration (Mac only) ----

    def update(self, *, enabled: bool | None = None, host: str | None = None, pin: str | None = None,
               port: int | None = None, logout_all: bool = False) -> None:
        with self.lock:
            cfg = self.config()
            if host is not None:
                cfg["host"] = normalize_host(host)
            if port is not None:
                if not 1024 <= port <= 65535:
                    raise ValueError("Cổng phải từ 1024 đến 65535.")
                cfg["port"] = port
            if pin:
                if not MIN_PIN <= len(pin) <= MAX_PIN:
                    raise ValueError(f"Mã PIN / mật khẩu cần ít nhất {MIN_PIN} ký tự.")
                cfg["pin"] = _hash_pin(pin)
                cfg["sessions"] = {}
                self.fails, self.locked_until = 0, 0.0
            if enabled is not None:
                cfg["enabled"] = bool(enabled)
            if cfg["enabled"] and not (cfg["host"] and cfg["pin"]):
                raise ValueError("Cần nhập tên máy Tailscale và đặt mã PIN trước khi bật truy cập từ xa.")
            if logout_all or not cfg["enabled"]:
                cfg["sessions"] = {}
            self._save(cfg)
        self.sync_awake()

    # ---- login ----

    def login(self, pin: str) -> str | None:
        """A new session token, None for a wrong PIN. Raises Locked after too many wrong PINs.

        The lock is global (every proxied request comes from 127.0.0.1) and held while hashing, so parallel
        guesses cannot get past the limit."""
        with self.lock:
            now = self.clock()
            if now < self.locked_until:
                raise Locked(int(self.locked_until - now) + 1)
            cfg = self.config()
            salt = cfg["pin"].partition("$")[0]
            if not (salt and len(pin) <= MAX_PIN and secrets.compare_digest(_hash_pin(pin, salt), cfg["pin"])):
                self.fails += 1
                if self.fails >= MAX_FAILS:
                    self.fails, self.locked_until = 0, now + LOCK_SECONDS
                    raise Locked(LOCK_SECONDS)
                return None
            self.fails = 0
            token = secrets.token_urlsafe(32)
            live = {k: v for k, v in cfg["sessions"].items() if v > now}
            live[_digest(token)] = now + SESSION_DAYS * 86400
            cfg["sessions"] = dict(sorted(live.items(), key=lambda kv: kv[1])[-MAX_SESSIONS:])
            self._save(cfg)
            return token

    def valid_session(self, token: str | None, cfg: dict[str, Any]) -> bool:
        return bool(token) and cfg["sessions"].get(_digest(token), 0) > self.clock()

    def logout(self, token: str | None) -> None:
        if not token:
            return
        with self.lock:
            cfg = self.config()
            if cfg["sessions"].pop(_digest(token), None) is not None:
                self._save(cfg)


# ---- what a phone may not do, and what it must confirm ----

def forbidden(method: str, path: str, body: Any) -> str | None:
    """Why this remote request may only be done on the Mac, or None."""
    if method in ("GET", "HEAD"):
        return None
    if path == "/api/settings" and not (isinstance(body, dict) and set(body) <= {"theme"}):
        return "Cài đặt và API key chỉ đổi được trên máy Mac."
    if path in ("/api/env/login", "/api/muse/login"):
        return "Đăng nhập Flow / Muse chỉ làm được trên máy Mac."
    if path == "/api/backups/restore":
        return "Khôi phục backup chỉ làm được trên máy Mac."
    if path == "/api/remote":
        return "Cấu hình truy cập từ xa chỉ đổi được trên máy Mac."
    if re.fullmatch(r"/api/projects/[^/]+/reveal", path):
        return "Mở thư mục chỉ có tác dụng trên máy Mac."
    return None


def confirmation(method: str, path: str, body: Any) -> str | None:
    """The question a phone must answer before this request runs, or None."""
    data = body if isinstance(body, dict) else {}
    if method == "DELETE" and re.fullmatch(r"/api/(projects|analyses|crawls|clones)/[^/]+", path):
        return "Bạn đang xoá từ xa. Tiếp tục xoá?"
    if method != "POST":
        return None
    if re.fullmatch(r"/api/projects/[^/]+/publish", path) and data.get("dry_run") is not True:
        return "Video sẽ được đăng công khai lên tài khoản của bạn. Đăng ngay?"
    credit = "Việc này tạo video và có thể tốn credit. Bắt đầu?"
    if re.fullmatch(r"/api/projects/[^/]+/run", path) and (
            not isinstance(body, dict) or data.get("action") in ("video", "make")):
        return credit
    if re.fullmatch(r"/api/projects/(?:[^/]+/)?autopilot", path):
        return "Tạo tự động toàn bộ phim: tốn credit, và tự đăng nếu bạn đã bật tự động đăng. Bắt đầu?"
    if re.fullmatch(r"/api/clones/[^/]+/(run|redo)", path):
        return credit
    return None


def login_page() -> str:
    return (Path(__file__).parent / "static" / "login.html").read_text(encoding="utf-8")
