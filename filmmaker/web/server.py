"""FastAPI backend for the local UI.

Runs on 127.0.0.1 only. Every request must use a localhost Host header (blocks
DNS-rebinding), and every non-GET API call must carry the per-launch token that
is embedded in the page, so other websites cannot start paid renders.
"""

from __future__ import annotations

import contextvars
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import uuid
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal

import yaml
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from .. import ai as ai_mod
from .. import durations as dur
from .. import autopilot, film_chat, flow_caps, formats, qc, social, manual_clip, model_change, model_meta, retirement
from .. import progress as prog
from .. import script_library
from .. import rules as rules_mod
from ..assemble import AssembleError, assemble, subtitle_paths
from ..backup import AutoBackup, BackupError, Rclone, check_name, check_remote, last_backup
from ..settings import DEFAULT_BACKUP_REMOTE, settings_path
from ..gflow import Gflow, GflowError, _extract_json, _split
from .. import gflow as gflow_mod
from ..pipeline import DONE, Pipeline, RunOptions, State
from ..storyboard import (CAMERA_PRESETS, NO_DIALOGUE, NO_SUBTITLES, Scene, Storyboard, clean_dialogue_language, clean_language,
                          load_storyboard, merge_subtitles_raw, save_storyboard)
from ..thumbnail import ThumbnailError
from .. import crawler as cr
from .. import video_analysis as va
from .. import clone as cl
from . import remote as remote_mod
from . import ui_prefs

STATIC = Path(__file__).parent / "static"
TEMPLATE = Path(__file__).parent.parent / "templates" / "storyboard.yaml"
SETTINGS_PATH = settings_path()
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac"}
BOARD_MAX_BYTES = 256 * 1024  # PUT /board body limit


# --- settings -----------------------------------------------------------------

THEMES = ("auto", "light", "dark")

DEFAULT_SETTINGS = {"profile": "", "pause_min": 8, "pause_max": 20, "retries": 2, "anthropic_api_key": "",
                    "planner": "auto",  # auto | claude_code | api
                    "gemini_api_key": "",
                    "gemini_backend": "auto",  # auto | gemini_api | gemini_agy | gemini_cli
                    "flow_ui": True,  # image-to-video through the Flow chat page when gflow refuses it
                    "flow_ui_max_credits": 0,  # reject Flow's offer above this (0 = no limit)
                    "flow_ui_window": "hidden",  # show | hidden | headless
                    "backup_remote": DEFAULT_BACKUP_REMOTE,  # rclone remote:folder (Google Drive)
                    "auto_backup": False,  # back up after every rendered clip and at the end of each job
                    "auto_qc": True,  # OpenMontage + AI QC of every new clip after a render
                    "pre_qc": True,  # ViMax pre-render QC: parallel keyframe candidates + VLM selection before paid video
                    "keyframe_candidates": 2,  # ViMax best-of-k candidate keyframes per scene (1..4)
                    "qc_gate_assembly": True,  # exclude QC FAIL clips from final stitched/edited film
                    "fb_page_id": "", "fb_access_token": "",
                    "yt_client_id": "", "yt_client_secret": "", "yt_refresh_token": "",
                    "yt_privacy": "public", "auto_publish": False, "auto_publish_platforms": [],
                    "theme": "auto"}  # auto | light | dark


def _raw_settings() -> dict[str, Any]:
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def load_settings() -> dict[str, Any]:
    data = dict(DEFAULT_SETTINGS)
    data.update(_raw_settings())
    if data.get("theme") not in THEMES:
        data["theme"] = "auto"
    return data


# ---- Flow credit balance: the last real reading, minus an estimate for every clip rendered since ----


def _ledger_path() -> Path:
    return SETTINGS_PATH.with_name("flow_credits.json")


def _read_ledger() -> dict[str, Any]:
    try:
        data = json.loads(_ledger_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("balance"), (int, float)) else {}
    except (OSError, ValueError):
        return {}


def _write_ledger(data: dict[str, Any]) -> None:
    _ledger_path().parent.mkdir(parents=True, exist_ok=True)
    _ledger_path().write_text(json.dumps(data, indent=1), encoding="utf-8")


_ledger_lock = threading.Lock()


def credit_view() -> dict[str, Any] | None:
    """{balance read from Flow, estimate now, spent since, unpriced clips, checked_at}; None if never read."""
    d = _read_ledger()
    if not d:
        return None
    spent = float(d.get("spent") or 0)
    return {"balance": d["balance"], "estimate": round(d["balance"] - spent, 1), "spent": round(spent, 1),
            "clips": int(d.get("clips") or 0), "unpriced": int(d.get("unpriced") or 0),
            "checked_at": d.get("checked_at")}


def record_balance(balance: float) -> dict[str, Any] | None:
    with _ledger_lock:
        _write_ledger({"balance": balance, "checked_at": time.time(), "spent": 0, "clips": 0, "unpriced": 0})
    return credit_view()


def record_spend(cost: float | None) -> None:
    """One clip was rendered on Flow: take its estimated price off the balance (no reading yet: nothing to do)."""
    with _ledger_lock:
        d = _read_ledger()
        if not d:
            return
        d["clips"] = int(d.get("clips") or 0) + 1
        if cost is None:
            d["unpriced"] = int(d.get("unpriced") or 0) + 1
        else:
            d["spent"] = float(d.get("spent") or 0) + float(cost)
        _write_ledger(d)


_settings_lock = threading.Lock()


def save_settings(data: dict[str, Any]) -> None:
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=SETTINGS_PATH.parent, prefix=SETTINGS_PATH.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2))
        try:
            os.chmod(tmp, 0o600)  # holds the API key
        except OSError:
            pass
        os.replace(tmp, SETTINGS_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- background jobs ----------------------------------------------------------


class Stopped(Exception):
    pass


@dataclass
class Job:
    id: str
    kind: str
    project: str | None
    title: str
    status: str = "running"  # running | done | failed | stopped
    lines: list[str] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)
    started: float = field(default_factory=time.time)
    finished: float | None = None
    stop_requested: bool = False
    # Per-item progress (char:<name>, kf:<sid>, vid:<sid>), written by the pipeline thread via set_progress.
    progress: dict[str, dict] = field(default_factory=dict)
    stage: dict[str, Any] = field(default_factory=dict)  # autopilot: the step now running
    replay: dict[str, Any] | None = None  # the request that started it: used to start it again after a restart
    _plock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def set_progress(self, key: str, item: dict | None) -> None:
        with self._plock:
            if item is None:
                self.progress.pop(key, None)
            else:
                self.progress[key] = dict(item)

    def log(self, msg: str) -> None:
        for line in str(msg).splitlines() or [""]:
            self.lines.append(line)

    def sleep(self, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            if self.stop_requested:
                return
            time.sleep(min(0.5, end - time.time()))

    def public(self, since: int = 0) -> dict[str, Any]:
        with self._plock:
            snapshot = {k: dict(v) for k, v in self.progress.items()}
        return {
            "id": self.id, "kind": self.kind, "project": self.project, "title": self.title,
            "status": self.status, "lines": self.lines[since:], "total": len(self.lines),
            "result": self.result, "started": self.started, "finished": self.finished,
            "stop_requested": self.stop_requested,
            "progress": prog.public_view(snapshot, prog.now()),
            "stage": dict(self.stage),
        }


#: The request that started a job (method, path, JSON body), set by the guard middleware: a job keeps it so the
#: queue can be rebuilt after the app was quit or restarted.
_REQUEST: contextvars.ContextVar[dict | None] = contextvars.ContextVar("filmmaker_request", default=None)
#: Never started again by themselves after a restart: an upload is public, a plan makes a new project each time.
NO_REPLAY = {"publish", "plan", "clone_init"}
QUEUE_FILE = ".job-queue.json"
#: Below this much free space a job warns in its log and the top bar shows it (F5: the disk was 98-99 % full).
LOW_DISK_GB = 10.0


def disk_free_gb(path: Path) -> float | None:
    try:
        return round(shutil.disk_usage(path).free / 1e9, 1)
    except OSError:
        return None


class Jobs:
    """One job at a time: gflow drives a single browser profile. A job started while another runs waits its turn
    in the queue. The running job and the queue are written to `<workspace>/.job-queue.json`, so quitting or
    restarting the app does not lose them: the next launch starts them again (each step skips what is done)."""

    def __init__(self, state_file: Path | None = None) -> None:
        self.lock = threading.Lock()
        self.jobs: dict[str, Job] = {}
        self.current: Job | None = None
        self.pending: list[tuple[Job, Callable[[Job], dict | None]]] = []
        self.state_file = state_file
        self.restoring = False

    def start(self, kind: str, title: str, project: str | None, fn: Callable[[Job], dict | None],
              *, queue: bool = True) -> Job:
        req = _REQUEST.get()
        replay = req if (req and kind not in NO_REPLAY) else None
        with self.lock:
            busy = bool(self.current and self.current.status == "running")
            if busy and not queue:
                raise HTTPException(409, detail={"message": f"Đang có việc chạy: {self.current.title}. Chờ xong hoặc bấm Dừng.",
                                                 "reason": "job_running"})
            if busy and project and any(j.kind == kind and j.project == project and (j.replay or {}).get("body") == (replay or {}).get("body")
                            for j in [self.current, *(j for j, _ in self.pending)]):
                raise HTTPException(409, detail={"message": "Việc này đang chạy hoặc đã nằm trong hàng đợi.",
                                                 "reason": "job_running"})
            job = Job(id=uuid.uuid4().hex[:10], kind=kind, project=project, title=title, replay=replay)
            self.jobs[job.id] = job
            if busy:
                job.status = "queued"
                job.log(f"Đã xếp vào hàng đợi (vị trí {len(self.pending) + 1}).")
                self.pending.append((job, fn))
                self._save()
                return job
            self.current = job
            self._save()
        self._launch(job, fn)
        return job

    def queued(self) -> list[dict[str, Any]]:
        with self.lock:
            return [{"id": j.id, "title": j.title, "kind": j.kind, "project": j.project} for j, _ in self.pending]

    def cancel(self, jid: str) -> bool:
        """Take a job that has not started out of the queue."""
        with self.lock:
            for i, (job, _) in enumerate(self.pending):
                if job.id == jid:
                    del self.pending[i]
                    job.status, job.finished = "stopped", time.time()
                    job.log("⏸ Đã gỡ khỏi hàng đợi, chưa làm gì.")
                    self._save()
                    return True
        return False

    def cancel_project(self, project: str) -> None:
        for job, _ in list(self.pending):
            if job.project == project:
                self.cancel(job.id)

    def remember(self, job: Job, replay: dict | None) -> None:
        """Change how `job` is started again after a restart (e.g. once a new film has its project)."""
        with self.lock:
            job.replay = replay
            self._save()

    def _save(self) -> None:
        """Write the running job and the queue (caller holds the lock). Not while the saved ones are being started
        again, or the file would lose the ones not re-added yet."""
        if not self.state_file or self.restoring:
            return
        items = [self.current] if (self.current and self.current.status == "running") else []
        items += [j for j, _ in self.pending]
        data = [{**j.replay, "title": j.title, "kind": j.kind} for j in items if j.replay]
        try:
            if data:
                tmp = self.state_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
                tmp.replace(self.state_file)
            else:
                self.state_file.unlink(missing_ok=True)
        except OSError:
            pass

    def saved(self) -> list[dict[str, Any]]:
        if not self.state_file or not self.state_file.is_file():
            return []
        try:
            data = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return []
        return [d for d in data if isinstance(d, dict) and d.get("method") == "POST" and str(d.get("path", "")).startswith("/api/")]

    def _next(self, done: Job, status: str) -> None:
        """Publish `done`'s status and, in the same lock, hand over to the next queued job (so no other start
        can slip in between, and a poller that sees `done` finished already sees the next one as current)."""
        with self.lock:
            following = None
            if self.current is done and self.pending:
                following = self.pending.pop(0)
                self.current = following[0]
                self.current.status, self.current.started = "running", time.time()
            done.status = status
            self._save()
        if following:
            self._launch(*following)

    def _launch(self, job: Job, fn: Callable[[Job], dict | None]) -> None:
        body = (job.replay or {}).get("body") or {}
        if isinstance(body, dict) and (body.get("force") or body.get("confirm_resend")):
            # Paid scenes rendered again on purpose: once started, a restart must not send them a second time.
            self.remember(job, None)

        def runner() -> None:
            status = "failed"
            free = disk_free_gb(self.state_file.parent) if self.state_file else None
            if free is not None and free < LOW_DISK_GB:
                job.log(f"⚠ Ổ đĩa chỉ còn {free} GB trống: mỗi phim cần khoảng 1 GB (clip, khung hình QC, bản ghép). "
                        "Hết chỗ giữa chừng thì clip tải về bị hỏng; hãy dọn bớt trước khi làm nhiều phim.")
            try:
                job.result = fn(job) or {}
                status = "stopped" if job.stop_requested else ("failed" if job.result.get("error") else "done")
            except Stopped:
                status = "stopped"
            except Exception as exc:  # report anything to the UI instead of dying silently
                job.log(f"LỖI: {exc}")
                if not isinstance(exc, (GflowError, AssembleError, ThumbnailError, BackupError, RuntimeError, ValueError)):
                    job.log(traceback.format_exc())
                job.result = {"error": str(exc)}
                status = "failed"
            finally:
                job.finished = time.time()
                self._next(job, status)

        threading.Thread(target=runner, daemon=True).start()


# --- helpers ------------------------------------------------------------------


def slugify(text: str) -> str:
    text = text.replace("đ", "d").replace("Đ", "D")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:50] or "phim"


def _clean(value: Any) -> Any:
    """Drop empty strings / None so the YAML stays tidy and optional fields stay optional."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if v is not None and v != ""}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, str):
        return value.strip() if "\n" not in value else value.rstrip()
    return value


def _validation_errors(exc: ValidationError) -> list[str]:
    out = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e.get("loc", ()))
        msg = e.get("msg", "").removeprefix("Value error, ")
        out.append(f"{loc}: {msg}" if loc else msg)
    return out


class SaveBody(BaseModel):
    storyboard: dict[str, Any]


class RulesPreviewBody(BaseModel):
    prompt_rules: dict[str, Any] | None = None
    scene_id: str | None = None


class YamlBody(BaseModel):
    text: str


class SocialBody(BaseModel):
    platforms: list[str] = ["tiktok", "facebook", "instagram"]
    languages: list[str] = ["Vietnamese"]
    note: str = ""
    pictures: bool = True


class QCBody(BaseModel):
    only: list[str] = []
    force: bool = False
    local_only: bool = False
    keyframes: bool = False


class SelectKeyframeBody(BaseModel):
    index: int


class RewriteBody(BaseModel):
    restage: bool = False  # re-stage the shot (new framing, no chaining), not just reword it


class AskBody(BaseModel):
    question: str
    pictures: bool = True  # send portraits, cover and a contact sheet of the film along


class TranslateBody(BaseModel):
    texts: list[str] = []
    target: str = "vi"
    source: str = "auto"


class NewProject(BaseModel):
    title: str = "Phim mới"
    source: str = "blank"  # blank | template
    ai_model: str | None = None  # None / claude (default) | gemini-pro
    engine: Literal["flow", "muse"] = "flow"  # who makes the pictures and the videos


#: A Muse clip is always this long; scenes of a Muse film ask for it so the duration check never blocks them.
MUSE_SECONDS = 10


def apply_engine(data: Any, engine: str) -> None:
    """Make a new film's pictures and videos on `engine`: "muse" = Meta Muse for both (video model and image
    model "muse", every scene 10 s); "flow" leaves the Flow defaults. `data` is a storyboard dict or object."""
    if engine != "muse":
        return
    def put(obj: Any, key: str, value: Any) -> None:
        if isinstance(obj, dict):
            obj[key] = value
        else:
            setattr(obj, key, value)
    put(data, "model", gflow_mod.MUSE_MODEL)
    put(data, "image_model", gflow_mod.MUSE_MODEL)
    scenes = data.get("scenes") if isinstance(data, dict) else getattr(data, "scenes", None)
    for sc in scenes or []:
        put(sc, "model", None)
        put(sc, "duration", MUSE_SECONDS)


class CloneStartBody(BaseModel):
    url: str
    mode: Literal["regen", "edit"] = "regen"
    model: str | None = None


class CloneSaveBody(BaseModel):
    cast: list[dict[str, Any]] | None = None
    extra: str | None = None
    segments: list[dict[str, Any]] | None = None


class CloneRunBody(BaseModel):
    only: list[str] | None = None
    agree_rights: bool = False


class CloneRedoBody(BaseModel):
    segment: str
    keyframe: bool = False


class CloneStitchBody(BaseModel):
    allow_missing: bool = False


class AnalyzeBody(BaseModel):
    url: str
    use_rea: bool = True  # also run rea-video when it is installed
    ai_model: str | None = None


class CrawlBody(BaseModel):
    urls: str | list[str]
    top_n: int = cr.DEFAULT_TOP
    per_source: bool = False
    scan_limit: int = cr.DEFAULT_SCAN_LIMIT
    shorts_only: bool = False
    min_duration: float | None = None
    max_duration: float | None = None
    cookies_from_browser: str | None = None
    download: bool = False


class CrawlAnalyzeBody(BaseModel):
    urls: list[str]
    use_rea: bool = True
    force: bool = False
    open_single: bool = False
    ai_model: str | None = None


class StyleFilmBody(BaseModel):
    idea: str = ""  # empty: AI invents a new story in the same format
    scenes: int | None = None  # None: suggested from the reference
    language: str = "Vietnamese"  # subtitle (narration) language
    dialogue_language: str | None = None
    mode: Literal["style", "same"] = "style"  # same: remake the reference, only the characters are new
    ai_model: str | None = None


class PlanBody(BaseModel):
    idea: str
    scenes: int = 6
    aspect: str = "16:9"
    language: str = "Vietnamese"  # subtitle (narration) language
    dialogue_language: str | None = None  # language every character speaks; "none" = no dialogue
    # Film format chosen in "Phim mới" (filmmaker/formats.py). None / short_drama = the drama flow above;
    # any other format = basic text -> image -> video, with `language` as the language of the words.
    format: str | None = None
    audio: str = "silent"
    visual_style: str = "realistic"
    custom_style: str = ""
    genres: list[str] = []
    ai_model: str | None = None  # None / claude (default) | gemini-pro
    engine: Literal["flow", "muse"] = "flow"  # who makes the pictures and the videos
    # A script from the library ("Kho kịch bản", filmmaker/script_library.py): its folder name. The storyboard
    # follows that script; `idea` is then an optional extra note.
    script: str | None = None


def _credits(out: Path) -> str | None:
    """Credits of the web music / sounds in the last CapCut edit (what to paste under the video)."""
    try:
        return (out / "edit_assets" / "CREDITS.txt").read_text(encoding="utf-8")
    except OSError:
        return None


def _capcut_installed(settings: dict[str, Any]) -> bool:
    from ..capcut import installed

    return installed(settings.get("capcut_drafts_dir") or None)


class RunBody(BaseModel):
    action: str  # dry | keyframes | video | stitch | make
    only: list[str] = []
    force: list[str] = []
    force_keyframes: list[str] = []
    retry_unknown: bool = False  # ignored on the web: only `confirm_resend` resends an interrupted scene
    confirm_resend: list[str] = []  # interrupted ("submitting") scenes the user ticked to send again
    fail_fast: bool = False
    music: str | None = None
    volume: float = 0.25
    burn_subtitles: bool = False
    burn_language: str | None = None  # vi | th | en: which subtitle track to burn in (default: narration's)
    allow_missing: bool = False
    remake_thumbnail: bool = False  # action=thumbnail: new picture on Flow, not just the title
    engine: str = "auto"  # action=edit: auto | ai | rules
    replan: bool = False  # action=edit: ignore the saved edit plan, let the agent make a new one
    smart_edit: bool = False  # action=make: finish with the editor agent instead of a plain stitch
    open_capcut: bool = True  # action=capcut: bring CapCut up when the project is written
    keyframe_candidates: int | None = None  # ViMax parallel keyframe candidates (1..4)
    pre_qc: bool | None = None  # ViMax pre-render QC gate before paid video API
    skip_qc_failed: bool | None = None  # OpenMontage + AI QC gate: exclude FAIL clips from final assembly


class PublishBody(BaseModel):
    platforms: list[str] = ["facebook_reel", "youtube"]
    privacy: str | None = None
    title: str = ""
    description: str = ""
    force: bool = False
    dry_run: bool = False


class AutoBody(BaseModel):
    review: bool = True  # AI agents review storyboard, keyframes, clips and the finished film
    burn_subtitles: bool = True
    rerender_budget: int = 3  # clips the clip review may render again (credits)
    auto_rerender_qc: bool = False
    keyframe_candidates: int | None = None
    skip_qc_failed: bool | None = None
    music: str | None = None
    publish_platforms: list[str] = []


class AutoPlanBody(PlanBody, AutoBody):
    scenes: int = 10


class RestoreBody(BaseModel):
    name: str


class PortraitBody(BaseModel):
    names: list[str] = []  # empty = every character without a reference image
    force: bool = False  # remake even if the character already has one


class LocationImagesBody(BaseModel):
    names: list[str] = []  # empty = every location without a reference image
    force: bool = False  # remake even if the location already has one


class ModelChangeBody(BaseModel):
    target: str
    scenes: list[str] | None = None  # set = single-scene mode
    include: list[str] = []  # project mode: also switch these scenes, whatever their group
    rounding: str | None = None  # up | down | empty
    base: str | None = None  # content hash from the preview (required to apply)


class RoundBody(BaseModel):
    direction: str | None = None  # "up" | "down"
    base: str | None = None  # from durations/preview


class FinalSettings(BaseModel):
    music: str | None = None
    volume: float = 0.25
    burn_subtitles: bool = False
    burn_language: str | None = None  # vi | th | en: which subtitle track to burn in (default: narration's)
    allow_missing: bool = False
    smart_edit: bool = True
    skip_qc_failed: bool = True


# --- app ----------------------------------------------------------------------


def create_app(workspace: Path, *, port: int = 8765, token: str | None = None) -> FastAPI:
    workspace = workspace.expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    token = token or secrets.token_urlsafe(24)
    jobs = Jobs(workspace / QUEUE_FILE)
    app = FastAPI(title="Film Maker", docs_url=None, redoc_url=None)
    app.state.token = token
    app.state.jobs = jobs
    models_cache: dict[str, Any] = {}
    sb_locks: dict[str, threading.RLock] = {}
    sb_locks_guard = threading.Lock()

    def sb_lock(pid: str) -> threading.RLock:
        """Per-project lock around writes to storyboard.yaml (endpoints run in a threadpool)."""
        with sb_locks_guard:
            return sb_locks.setdefault(pid, threading.RLock())

    app.state.sb_lock = sb_lock
    claude_cache: dict[str, Any] = {}
    gemini_cache: dict[str, Any] = {}
    agy_cache: dict[str, Any] = {}

    def claude_code(refresh: bool = False) -> dict[str, Any]:
        from ..planner import claude_code_status

        if refresh or not claude_cache:
            claude_cache.clear()
            claude_cache.update(claude_code_status())
        return dict(claude_cache)

    def gemini_cli(refresh: bool = False) -> dict[str, Any]:
        if refresh or not gemini_cache:
            gemini_cache.clear()
            gemini_cache.update(ai_mod.gemini_cli_status())
        return dict(gemini_cache)

    def agy_cli(refresh: bool = False) -> dict[str, Any]:
        if refresh or not agy_cache:
            agy_cache.clear()
            agy_cache.update(ai_mod.agy_status())
        return dict(agy_cache)

    def planner_backend() -> str | None:
        """Which backend Claude will use right now, or None if neither works."""
        s = load_settings()
        has_key = bool(s.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY"))
        cc = claude_code()
        cc_ok = cc["available"] and cc["logged_in"]
        choice = s.get("planner") or "auto"
        if choice == "claude_code":
            return "claude_code" if cc["available"] else None
        if choice == "api":
            return "api" if has_key else None
        return "claude_code" if cc_ok else ("api" if has_key else ("claude_code" if cc["available"] else None))

    def gemini_backend() -> str | None:
        """Which backend Gemini Pro will use right now, or None if neither works."""
        s = load_settings()
        has_key = bool(s.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
        gc = gemini_cli()
        has_cli = bool(gc["available"] and gc["logged_in"])
        choice = s.get("gemini_backend") or "auto"
        if choice in ("gemini_api", "api"):
            return "gemini_api" if has_key else None
        ag = agy_cli()
        if choice == "gemini_agy":
            return "gemini_agy" if ag["available"] else None
        if choice == "gemini_cli":
            return "gemini_cli" if gc["available"] else None
        if has_key:
            return "gemini_api"
        if ag["available"] and ag["logged_in"]:
            return "gemini_agy"
        return "gemini_cli" if has_cli else None

    def _ai_model_or_400(value: object) -> str:
        try:
            cleaned = ai_mod.clean_ai_model(value)
        except ValueError as exc:
            raise HTTPException(400, f"Model AI: {exc}.")
        return ai_mod.effective_ai_model(cleaned)

    def _backend_for(model: str) -> str | None:
        return gemini_backend() if model == ai_mod.GEMINI_PRO else planner_backend()

    def _ai_backend_or_400(model: str) -> str:
        b = _backend_for(model)
        if not b:
            if model == ai_mod.GEMINI_PRO:
                raise HTTPException(400, ai_mod.not_ready_message(ai_mod.GEMINI_PRO))
            raise HTTPException(400, "Chưa dùng được Claude: cài Claude Code và đăng nhập, hoặc thêm Anthropic API key trong Cài đặt.")
        return b

    def _ai_extra_kw(model: str, s: dict[str, Any] | None = None) -> dict[str, Any]:
        if model != ai_mod.GEMINI_PRO:
            return {}
        s = s if s is not None else load_settings()
        out: dict[str, Any] = {"ai_model": ai_mod.GEMINI_PRO}
        if s.get("gemini_api_key"):
            out["gemini_api_key"] = s["gemini_api_key"]
        return out

    def _via_label(backend: str) -> str:
        if backend in ai_mod.GEMINI_BACKENDS:
            return ai_mod.gemini_backend_label(backend)
        if backend == "claude_code":
            return "Claude Code (gói Claude của bạn)"
        return "Anthropic API"

    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost", "testserver"}
    remote = remote_mod.Remote(remote_mod.config_path(SETTINGS_PATH), port)
    app.state.remote = remote

    async def json_body(request: Request) -> Any:
        try:
            return json.loads(await request.body() or b"null")
        except ValueError:
            return None

    async def remote_guard(request: Request) -> Response | None:
        """The answer that stops a request coming through the proxy, or None to let it through."""
        cfg = remote.config()
        if not remote.host_allowed(request.headers, cfg):
            return JSONResponse({"detail": "host not allowed"}, status_code=403)
        path, method = request.url.path, request.method
        if path == "/remote/login":
            return None
        if not remote.valid_session(request.cookies.get(remote_mod.COOKIE), cfg):
            if path == "/" and method == "GET":
                return HTMLResponse(remote_mod.login_page(), headers={"Cache-Control": "no-store"})
            return JSONResponse({"detail": {"message": "Phiên đăng nhập đã hết. Hãy đăng nhập lại.",
                                            "reason": "remote_login"}}, status_code=401)
        if method in ("GET", "HEAD"):
            return None
        body = await json_body(request) if "json" in request.headers.get("content-type", "") else None
        why = remote_mod.forbidden(method, path, body)
        if why:
            return JSONResponse({"detail": {"message": why, "reason": "remote_forbidden"}}, status_code=403)
        question = remote_mod.confirmation(method, path, body)
        if question and request.headers.get("x-remote-confirm") != "1":
            return JSONResponse({"detail": {"message": question, "reason": "remote_confirm"}}, status_code=428)
        return None

    @app.middleware("http")
    async def guard(request: Request, call_next):
        is_remote = remote.is_remote(request.headers)
        request.state.remote = is_remote
        if is_remote:
            stop = await remote_guard(request)
            if stop is not None:
                return stop
        elif request.headers.get("host", "") not in allowed_hosts:
            return JSONResponse({"detail": "host not allowed"}, status_code=403)
        if request.url.path.startswith("/api/") and request.method not in ("GET", "HEAD"):
            if not secrets.compare_digest(request.headers.get("x-token", ""), token):
                return JSONResponse({"detail": "bad token"}, status_code=403)
            if request.method == "POST" and "json" in request.headers.get("content-type", ""):
                try:
                    body = json.loads(await request.body() or b"null")
                except ValueError:
                    body = None
                _REQUEST.set({"method": "POST", "path": request.url.path, "body": body})
            else:
                _REQUEST.set(None)
        return await call_next(request)

    # ---- paths ----

    def pdir(pid: str) -> Path:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", pid):
            raise HTTPException(404, "không có dự án này")
        d = workspace / pid
        if not (d / "storyboard.yaml").is_file():
            raise HTTPException(404, "không có dự án này")
        return d

    def sb_path(pid: str) -> Path:
        return pdir(pid) / "storyboard.yaml"

    def out_dir(pid: str) -> Path:
        p = sb_path(pid)
        return p.parent / "output" / p.stem  # same layout as the CLI

    def script_folder(body: "PlanBody") -> Path | None:
        """Library script of a "Phim mới" request: its folder, with `body.idea` set to the planner input.
        400 for an unknown script."""
        if not body.script:
            return None
        try:
            folder = script_library.folder_of(workspace, body.script)
            text = script_library.read_script(workspace, body.script)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        body.idea = script_library.idea_from_script(text, body.idea)
        return folder

    def film_dir(title: str, folder: Path | None) -> tuple[str, Path]:
        """Where a new film goes: the library script's own folder (brief, script and reviews stay with the
        film) while it has no storyboard yet, else a new folder named after the title."""
        if folder is not None and not (folder / "storyboard.yaml").exists():
            (folder / "assets").mkdir(parents=True, exist_ok=True)
            return folder.name, folder
        return new_project_dir(title)

    def new_project_dir(title: str) -> tuple[str, Path]:
        base = slugify(title)
        pid, n = base, 2
        while (workspace / pid).exists():
            pid, n = f"{base}-{n}", n + 1
        d = workspace / pid
        (d / "assets").mkdir(parents=True)
        return pid, d

    def read_raw(pid: str) -> dict[str, Any]:
        data = yaml.safe_load(sb_path(pid).read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise HTTPException(400, "storyboard.yaml không hợp lệ")
        return data

    def write_raw(pid: str, data: dict[str, Any], *, clean: bool = True) -> None:
        """clean=False dumps `data` as is (rounding durations: the raw dict only differs in `duration`)."""
        text = yaml.safe_dump(_clean(data) if clean else data, allow_unicode=True, sort_keys=False, width=100)
        with sb_lock(pid):
            tmp = sb_path(pid).with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(sb_path(pid))

    def file_url(pid: str, path: Path | str | None) -> str | None:
        if not path:
            return None
        p = Path(path)
        if not p.is_absolute():
            p = pdir(pid) / p
        try:
            rel = p.resolve().relative_to(pdir(pid).resolve())
        except ValueError:
            return None
        if not p.is_file():
            return None
        return f"/api/projects/{pid}/file/{rel.as_posix()}?v={int(p.stat().st_mtime)}"

    def gflow(dry_run: bool = False, log: Callable[[str], None] = lambda *_: None) -> Gflow:
        s = load_settings()
        return Gflow(profile=s.get("profile") or None, dry_run=dry_run, log=log,
                     ui_enabled=bool(s.get("flow_ui", True)), ui_max_credits=int(s.get("flow_ui_max_credits") or 0),
                     ui_window=s.get("flow_ui_window") or "hidden",
                     flow_characters=bool(s.get("flow_characters", True)))

    def _safe_ai_model(raw: dict[str, Any]) -> str:
        try:
            return ai_mod.effective_ai_model(raw.get("ai_model"))
        except ValueError:
            return ai_mod.DEFAULT_AI_MODEL

    def _project_ai_model(pid: str) -> str:
        try:
            return load_storyboard(sb_path(pid)).effective_ai_model
        except Exception:
            try:
                return _safe_ai_model(read_raw(pid))
            except Exception:
                return ai_mod.DEFAULT_AI_MODEL

    # ---- project summary / detail ----

    summary_cache: dict[str, tuple[tuple, dict[str, Any]]] = {}

    def summary(pid: str) -> dict[str, Any]:
        """One row of the project list. Cached until the storyboard, the scene state, the clips, the keyframes or
        the film change: working each one out again (fingerprints, clip checks) made the list take ~7 s with 35
        films (F33) and the app showed "Đang tải…" that long on every start."""
        out = out_dir(pid)

        def stamp(f: Path) -> float:
            try:
                return f.stat().st_mtime
            except OSError:
                return 0.0

        assets = pdir(pid) / "assets"
        pics = sorted(stamp(f) for f in assets.rglob("*") if f.is_file()) if assets.is_dir() else []
        key = (*(stamp(f) for f in (sb_path(pid), out / "state.json", out / "clips", out / "keyframes",
                                    out / "final.mp4")), len(pics), pics[-1] if pics else 0.0)
        hit = summary_cache.get(pid)
        if hit and hit[0] == key:
            return dict(hit[1])
        res = _summary(pid)
        summary_cache[pid] = (key, res)
        return dict(res)

    def _summary(pid: str) -> dict[str, Any]:
        raw = read_raw(pid)
        scenes = raw.get("scenes") or []
        done = 0
        try:
            sb = load_storyboard(sb_path(pid))
            pipe = Pipeline(sb, out_dir(pid), gflow(True))
            done = sum(pipe.is_done(s) for s in sb.scenes)
        except Exception:
            pass
        final = out_dir(pid) / "final.mp4"
        thumb = None
        for s in scenes:
            sid = s.get("id") if isinstance(s, dict) else None
            if sid:
                thumb = file_url(pid, out_dir(pid) / "keyframes" / f"{sid}.png")
                if thumb:
                    break
        return {
            "id": pid, "title": raw.get("title") or pid, "aspect": raw.get("aspect", "16:9"),
            "ai_model": _safe_ai_model(raw),
            "scenes": len(scenes), "done": done, "has_final": final.is_file(), "thumb": thumb,
            "updated": sb_path(pid).stat().st_mtime,
        }

    def qc_view(pid: str, r: dict[str, Any] | None, video: str | None) -> dict[str, Any] | None:
        """The scene's QC for the UI, only when it is about the clip that is there now."""
        if not r or not video:
            return None
        clip = Path(video)
        if not clip.is_absolute():  # the CLI run with a relative --out stores relative paths
            clip = pdir(pid) / clip
        if r.get("sig") != qc.clip_sig(clip):
            return None
        keep = ("verdict", "score", "issues", "picture", "sound", "prompt", "match", "transcript", "language",
                "dialogue_checked", "vlm_checked", "audio", "at")
        view = {k: r.get(k) for k in keep}
        om = r.get("openmontage")
        if isinstance(om, dict):
            om_copy = dict(om)
            om_copy["frame_urls"] = [
                u for fn in (om.get("frame_files") or [])
                if (u := file_url(pid, out_dir(pid) / "qc_frames" / str(fn)))
            ]
            view["openmontage"] = om_copy
        return view

    def keyframe_qc_view(pid: str, r: dict[str, Any] | None, kf: Path) -> dict[str, Any] | None:
        """ViMax pre-render keyframe QC & parallel candidates for the UI."""
        if not r or not kf.is_file() or r.get("sig") != qc.clip_sig(kf):
            return None
        cdir = out_dir(pid) / "keyframes" / "candidates"
        cands = []
        for c in r.get("candidates") or []:
            if not isinstance(c, dict):
                continue
            fn = str(c.get("file") or "")
            cands.append({
                "index": c.get("index"),
                "verdict": c.get("verdict"),
                "score": c.get("score"),
                "issues": c.get("issues") or [],
                "url": file_url(pid, cdir / fn) if fn else None,
            })
        return {
            "best_index": r.get("best_index"),
            "verdict": r.get("verdict"),
            "score": r.get("score"),
            "reason": r.get("reason") or "",
            "issues": r.get("issues") or [],
            "num_candidates": r.get("num_candidates") or len(cands) or 1,
            "vlm_used": bool(r.get("vlm_used")),
            "candidates": cands,
            "at": r.get("at"),
        }

    def detail(pid: str) -> dict[str, Any]:
        raw = read_raw(pid)
        errors: list[str] = []
        scenes: dict[str, Any] = {}
        project_id = None
        clips_rendered = 0  # scenes whose state is DONE (any rendered_as, file or not): they keep their old language
        model_info: dict[str, Any] = {"model_warning": None, "model_note": None, "models_used": {}}
        st_data = State(out_dir(pid) / "state.json").data
        i2v_off = bool(st_data.get("i2v_unsupported"))
        try:
            Storyboard.model_validate(raw)
            sb = load_storyboard(sb_path(pid))
        except ValidationError as exc:
            errors = _validation_errors(exc)
            sb = None
        except Exception as exc:
            errors = [str(exc)]
            sb = None
        if sb:
            pipe = Pipeline(sb, out_dir(pid), gflow(True))
            project_id = sb.project_id or pipe.state.data.get("project_id")
            meta = model_meta.load()
            # While a job runs for this project its clips/<id>.mp4 may be half written: probing it on every
            # poll would cost an ffprobe each time (size changes, so no cache hit) and show "invalid" for a
            # clip still downloading. Nothing can be adopted during a job anyway, so report no clip until it ends.
            busy = bool(jobs.current and jobs.current.status == "running" and jobs.current.project == pid)
            model_info = {"model_warning": retirement.model_warning(pipe, meta),
                          "model_note": retirement.model_note(pipe),
                          "models_used": retirement.models_used(pipe, meta)}
            talk = sb.dialogue_warnings()
            qc_all = qc.load(out_dir(pid))
            kf_qc_all = qc.load_keyframe_qc(out_dir(pid))
            rewrites = ui_prefs.read(pdir(pid)).get("rewrites") or {}
            for s in sb.scenes:
                st = pipe.state.scene(s.id)
                kf = pipe.keyframe_path(s)
                status = pipe.scene_status(s)
                loc = sb.scene_location(s)
                # The previous scene whose keyframe this one starts from: worked out once per scene.
                if s.mode == "keyframe":
                    ref_items, src, _why = pipe.keyframe_ref_items(s)
                else:
                    ref_items, src = sb.scene_ref_items(s), None
                eff = retirement.effective_model(sb, s)
                clips_rendered += status in ("done", "changed")
                scenes[s.id] = {
                    "status": status,
                    "error": st.get("error"),
                    "updated_at": st.get("updated_at"),
                    "keyframe_url": file_url(pid, kf) if s.mode == "keyframe" else None,
                    "keyframe_stale": s.mode == "keyframe" and kf.is_file() and not pipe.has_keyframe(s),
                    "keyframe_qc": keyframe_qc_view(pid, kf_qc_all.get(s.id), kf) if s.mode == "keyframe" else None,
                    "clip_url": file_url(pid, st.get("video")) if st.get("video") else None,
                    "image_url": file_url(pid, s.image) if s.image else None,
                    "end_image_url": file_url(pid, s.end_image) if s.end_image else None,
                    "video_prompt": sb.for_flow_video(sb.text_only_prompt(s) if (i2v_off and sb.fallback_t2v and s.mode == "keyframe") else sb.video_prompt(s), s),
                    "rendered_as": st.get("rendered_as"),
                    "rewrites": len(rewrites.get(s.id) or []) if isinstance(rewrites, dict) else 0,
                    "image_prompt": sb.for_flow(sb.image_prompt(s)) if s.mode == "keyframe" else None,
                    "model": s.model or sb.model,
                    "model_status": meta.status(eff),
                    "model_retires_label": meta.retires_label(eff),
                    # a duration the effective model does not accept (not for done scenes: the clip exists)
                    "bad_duration": ({"duration": s.duration, "model": eff, "allowed": meta.durations(eff)}
                                     if status != "done" and dur.is_bad(sb, s, meta) else None),
                    "refs": [n for n, _ in sb.scene_char_refs(s)],  # character names only
                    "ref_labels": [it.label for it in ref_items],  # every reference image, in sending order
                    "location": loc.name if loc else None,
                    "keyframe_from": st.get("keyframe_from"),
                    "continuity_source": src.id if src else None,
                    "continuity_outdated": pipe.continuity_outdated(s, src),
                    "characters": [c.name for c in sb.scene_characters(s)],
                    "characters_explicit": s.characters is not None,
                    "dialogue_warnings": talk.get(s.id, []),
                    # ffprobe only for "submitting" scenes with a file, never while a job runs here
                    "manual_clip": None if busy else pipe.manual_clip_state(s),
                    "qc": qc_view(pid, qc_all.get(s.id), st.get("video")),
                }
        final = out_dir(pid) / "final.mp4"
        srt = final.with_suffix(".srt")
        thumb_jpg = out_dir(pid) / "thumbnail.jpg"
        thumb_info: dict[str, Any] = {"url": file_url(pid, thumb_jpg), "picture_ready": False, "prompt": None}
        if sb:
            tp = Pipeline(sb, out_dir(pid), gflow(True))
            thumb_info.update(picture_ready=tp.has_thumbnail_image(), prompt=sb.for_flow(sb.thumbnail_prompt()),
                              refs=[n for n, _ in sb.thumbnail_refs()])
        thumb_info["suggestions"] = saved_titles(pid)
        return {
            **summary(pid),
            "storyboard": raw,
            "yaml": sb_path(pid).read_text(encoding="utf-8"),
            "errors": errors,
            "scene_state": scenes,
            "clips_rendered": clips_rendered,
            "project_id": project_id,
            "final_url": file_url(pid, final),
            "final_size": final.stat().st_size if final.is_file() else None,
            "srt_url": file_url(pid, srt),
            "srt_urls": {code: file_url(pid, path) for code, path in subtitle_paths(final).items()},
            "final_prefs": ui_prefs.read(pdir(pid)).get("final", {}),
            "i2v_unsupported": i2v_off,
            "i2v_error": st_data.get("i2v_error"),
            "characters_state": characters_state(pid, raw, sb),
            "locations_state": locations_state(pid, raw, sb),
            "thumbnail": thumb_info,
            "backup": last_backup(out_dir(pid)),
            "autopilot": autopilot.load_public(out_dir(pid)),
            **model_info,
            "path": str(pdir(pid)),
        }

    def characters_state(pid: str, raw: dict[str, Any], sb: Storyboard | None) -> list[dict[str, Any]]:
        out = []
        for i, c in enumerate(raw.get("characters") or []):
            c = c if isinstance(c, dict) else {}
            model = sb.characters[i] if sb and i < len(sb.characters) else None
            out.append({
                "name": c.get("name") or "",
                "image_url": file_url(pid, c.get("image")) if c.get("image") else None,
                "image_missing": bool(c.get("image")) and not file_url(pid, c.get("image")),
                "portrait_prompt": sb.for_flow(sb.portrait_prompt(model)) if (sb and model and model.description.strip()) else None,
            })
        return out

    def locations_state(pid: str, raw: dict[str, Any], sb: Storyboard | None) -> list[dict[str, Any]]:
        out = []
        raw_locs = raw.get("locations") if isinstance(raw.get("locations"), list) else []
        models = (sb.locations or []) if sb else []
        for i, loc in enumerate(raw_locs):
            loc = loc if isinstance(loc, dict) else {}
            model = models[i] if i < len(models) else None
            out.append({
                "name": loc.get("name") or "",
                "image_url": file_url(pid, loc.get("image")) if loc.get("image") else None,
                "image_missing": bool(loc.get("image")) and not file_url(pid, loc.get("image")),
                "image_prompt": sb.for_flow(sb.location_prompt(model)) if (sb and model and (
                    model.description.strip() or (model.image_prompt or "").strip())) else None,
            })
        return out

    # ---- static page ----

    # ---- remote access (phone through Tailscale) ----

    def remote_status(request: Request) -> dict[str, Any]:
        if request.state.remote:
            return {"remote": True}
        cfg = remote.config()
        host = cfg["host"]
        return {"remote": False, "enabled": bool(cfg["enabled"]), "host": host, "port": cfg["port"],
                "current_port": remote.port, "pin_set": bool(cfg["pin"]),
                "detected_host": "" if host else remote_mod.detect_host(),
                "tailscale": bool(remote_mod.tailscale_binary()), "keep_awake": remote.awake.active,
                "url": f"https://{host}/" if host else "",
                "command": f"tailscale serve --bg {cfg['port']}",
                "sessions": sum(1 for v in cfg["sessions"].values() if v > remote.clock())}

    @app.get("/api/remote")
    def get_remote(request: Request) -> dict[str, Any]:
        return remote_status(request)

    @app.put("/api/remote")
    def put_remote(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        try:
            remote.update(
                enabled=bool(body["enabled"]) if "enabled" in body else None,
                host=str(body["host"]) if "host" in body else None,
                port=int(body["port"]) if body.get("port") else None,
                pin=str(body["pin"]) if body.get("pin") else None,
                logout_all=bool(body.get("logout_all")))
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc))
        return remote_status(request)

    @app.post("/remote/login")
    def remote_login(request: Request, body: dict[str, Any]) -> Response:
        if not request.state.remote:
            raise HTTPException(404)
        try:
            session = remote.login(str(body.get("pin") or ""))
        except remote_mod.Locked as exc:
            return JSONResponse({"detail": f"Nhập sai quá nhiều lần. Thử lại sau {(exc.wait + 59) // 60} phút."},
                                status_code=429, headers={"Retry-After": str(exc.wait)})
        if not session:
            return JSONResponse({"detail": "Sai mã PIN / mật khẩu."}, status_code=401)
        res = JSONResponse({"ok": True})
        res.set_cookie(remote_mod.COOKIE, session, max_age=remote_mod.SESSION_DAYS * 86400, path="/",
                       httponly=True, secure=True, samesite="strict")
        return res

    @app.post("/api/remote/logout")
    def remote_logout(request: Request) -> Response:
        remote.logout(request.cookies.get(remote_mod.COOKIE))
        res = JSONResponse({"ok": True})
        res.delete_cookie(remote_mod.COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return res

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> str:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        raw = _raw_settings()
        s = load_settings()
        theme = s.get("theme") if s.get("theme") in THEMES else "auto"
        saved_theme = theme if (raw.get("theme") in THEMES or theme != "auto") else ""
        if saved_theme in ("light", "dark"):
            html = html.replace('<html lang="vi">', f'<html lang="vi" data-theme="{saved_theme}">', 1)
        html = html.replace("__THEME__", saved_theme)
        html = html.replace("__REMOTE__", "1" if request.state.remote else "")
        return html.replace("__TOKEN__", token)

    @app.get("/static/{name}")
    def static(name: str):
        p = (STATIC / name).resolve()
        if p.parent != STATIC.resolve() or not p.is_file():
            raise HTTPException(404)
        return FileResponse(p, headers={"Cache-Control": "no-cache"})

    # ---- environment / settings ----

    gflow_version: dict[str, Any] = {}

    def gflow_ver(g: Gflow, refresh: bool) -> str | None:
        if refresh or "v" not in gflow_version:
            v = None
            if g.available():
                try:
                    proc = subprocess.run([*_split(g.binary), "--version"], capture_output=True, text=True, timeout=30)
                    m = re.search(r"\d+\.\d+[\w.]*", proc.stdout + proc.stderr)
                    v = m.group(0) if m else None
                except (OSError, subprocess.TimeoutExpired):
                    pass
            gflow_version["v"] = v
        return gflow_version["v"]

    @app.get("/api/env")
    def env(refresh: bool = False) -> dict[str, Any]:
        s = load_settings()
        g = gflow()
        cc = claude_code(refresh=refresh)
        gc = gemini_cli(refresh=refresh)
        ag = agy_cli(refresh=refresh)
        pb = planner_backend()
        gb = gemini_backend()
        has_gkey = bool(s.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
        return {
            "gflow": shutil.which(g.binary.split()[0]) if g.available() else None,
            "gflow_version": gflow_ver(g, refresh),
            "flow_ui": g.ui_available(),
            "ffmpeg": shutil.which("ffmpeg"),
            "ffprobe": shutil.which("ffprobe"),
            "capcut": _capcut_installed(s),
            "credit_balance": credit_view(),
            "anthropic_key": bool(s.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY")),
            "claude_code": cc,
            "planner": pb,
            "gemini_key": has_gkey,
            "gemini_cli": gc,
            "gemini_agy": ag,
            "gemini_backend": gb,
            "default_ai_model": ai_mod.DEFAULT_AI_MODEL,
            "ai_models": [
                {"key": "claude", "label": "Claude", "default": True, "ready": bool(pb), "backend": pb},
                {"key": "gemini-pro", "label": "Gemini Pro", "default": False, "ready": bool(gb), "backend": gb},
            ],
            "workspace": str(workspace),
            "disk_free_gb": disk_free_gb(workspace),
            "profile": s.get("profile") or None,
            "platform": sys.platform,
            "formats": formats.public(),
            "camera_presets": {k: [{"value": v, "label": l} for v, l in opts] for k, opts in CAMERA_PRESETS.items()},
            "video_analysis": {"ytdlp": bool(va.ytdlp_command()), "rea_video": bool(va.rea_binary())},
            "crawler": {"ytdlp": bool(va.ytdlp_command()), "playwright": bool(cr.playwright_python()),
                        "browsers": list(cr.BROWSER_CHOICES)},
            "qc": qc.status(),
        }

    @app.post("/api/env/auth")
    def auth_status() -> dict[str, Any]:
        g = gflow()
        if not g.available():
            return {"ok": False, "text": "Không thấy lệnh gflow."}
        try:
            res = g.auth_status()
        except subprocess.TimeoutExpired:
            return {"ok": False, "text": "Hết thời gian kiểm tra đăng nhập."}
        text = (res.stdout.strip() or res.stderr.strip())
        m = re.search(r"verified as (\S+?@\S+?)\.?\s*$", text, re.M)
        if m or (res.returncode == 0 and "could not verify" not in text.lower()):
            return {"ok": res.returncode == 0, "account": m.group(1) if m else None, "text": text[-2000:]}
        # F3: gflow's own session probe can fail by itself (AssertionError inside gflow-cli 0.101) while the session
        # works. Reading the credit balance needs a live session too: if that works, the account is signed in.
        try:
            payload = g.run_json("credits", "user")
        except GflowError:
            return {"ok": False, "account": None, "text": text[-2000:]}
        balance = payload.get("credits") if isinstance(payload, dict) else None
        if isinstance(balance, (int, float)) and not isinstance(balance, bool):
            record_balance(balance)
        return {"ok": True, "account": None,
                "text": f"Đã đăng nhập (đọc được số credit: {balance}). Bước kiểm tra riêng của gflow bị lỗi:\n{text[-1500:]}"}

    @app.post("/api/env/login")
    def login() -> dict[str, Any]:
        g = gflow()
        if not g.available():
            raise HTTPException(400, "Không thấy lệnh gflow.")
        subprocess.Popen(g._cmd("auth", "login", "--browser", "chrome"), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return {"ok": True}

    @app.post("/api/env/credits")
    def credits() -> dict[str, Any]:
        g = gflow()
        if not g.available():
            raise HTTPException(400, "Không thấy lệnh gflow.")
        try:
            payload = g.run_json("credits", "user")
        except GflowError as exc:
            hint = (exc.payload.get("error") or {}).get("remediation_hint") if exc.payload else None
            return {"ok": False, "error": str(exc), "hint": hint}
        balance = payload.get("credits") if isinstance(payload, dict) else None
        view = record_balance(balance) if isinstance(balance, (int, float)) and not isinstance(balance, bool) else None
        return {"ok": True, "data": payload, "balance": view}

    @app.get("/api/credits")
    def credit_balance() -> dict[str, Any]:
        return {"balance": credit_view()}

    def raw_models() -> dict[str, Any] | None:
        """`gflow models --json`, cached for the process. None (and nothing cached) if gflow fails."""
        if models_cache:
            return models_cache
        g = gflow()
        if not g.available():
            return None
        try:
            proc = subprocess.run(g._cmd("models", "--json"), capture_output=True, text=True, timeout=10)
            data = _extract_json(proc.stdout) or {}
            video = [{"alias": m["aliases"][0], "max_duration": m.get("max_duration")}
                     for m in data.get("video", {}).get("models", []) if m.get("aliases")]
            image = [{"alias": m["aliases"][0], "label": m.get("label", "").split(" (")[0]}
                     for m in data.get("image", {}).get("models", []) if m.get("aliases")]
        except (OSError, subprocess.TimeoutExpired, KeyError, TypeError, AttributeError, IndexError):
            return None
        if not (video and image):
            return None
        models_cache.update({"video": video, "image": image})
        return models_cache

    @app.get("/api/models")
    def models() -> dict[str, Any]:
        # The metadata is merged after the cache and re-read on every call, so edits show at once.
        raw = raw_models()
        meta = model_meta.load()
        src = raw if raw is not None else meta.fallback
        video = []
        src_video = list(src.get("video") or [])
        if not any(gflow_mod.is_muse(m.get("alias")) for m in src_video):  # not a Flow model: gflow never lists it
            src_video.append({"alias": gflow_mod.MUSE_MODEL, "max_duration": 10})
        src_image = [dict(m) for m in src.get("image") or []]
        if not any(gflow_mod.is_muse(m.get("alias")) for m in src_image):
            src_image.append({"alias": gflow_mod.MUSE_MODEL, "label": "Muse Image (Meta)"})
        for m in src_video:
            alias = m.get("alias")
            video.append({**m, "info": meta.info(alias), "status": meta.status(alias),
                          "retires_label": meta.retires_label(alias)})
        return {
            "video": video,
            "image": src_image,
            "source": "gflow" if raw is not None else "fallback",
            "today": meta.today.isoformat(),
            "plan": meta.plan,
            "default_video_model": meta.default_video_model,
            "metadata_error": meta.error_text,
        }

    @app.post("/api/translate")
    async def translate(body: TranslateBody) -> dict[str, Any]:
        """Quick machine translation for the per-scene "Dịch sang tiếng Việt" button.

        Uses a free, key-less machine-translation endpoint (no AI / LLM, no Flow credits),
        with an offline glossary fallback. Runs in a worker thread so the blocking HTTP call
        does not stall the event loop."""
        from .. import translate as tr_mod

        texts = [str(t or "") for t in (body.texts or [])][:80]
        if not any(t.strip() for t in texts):
            return {"translations": [], "engine": "none"}
        target = (body.target or "vi").strip()[:8] or "vi"
        source = (body.source or "auto").strip()[:8] or "auto"
        return await run_in_threadpool(tr_mod.translate_texts, texts, target, source)

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        s = load_settings()
        key = s.get("anthropic_api_key") or ""
        s["anthropic_api_key"] = ""
        s["anthropic_key_set"] = bool(key)
        s["anthropic_key_hint"] = f"…{key[-4:]}" if key else ""
        s["anthropic_key_from_env"] = bool(os.environ.get("ANTHROPIC_API_KEY")) and not key
        gkey = s.get("gemini_api_key") or ""
        s["gemini_api_key"] = ""
        s["gemini_key_set"] = bool(gkey)
        s["gemini_key_hint"] = f"…{gkey[-4:]}" if gkey else ""
        s["gemini_key_from_env"] = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")) and not gkey
        for sec in ("fb_access_token", "yt_client_secret", "yt_refresh_token"):
            val = s.get(sec) or ""
            s[sec] = ""
            s[f"{sec}_set"] = bool(val)
            s[f"{sec}_hint"] = f"…{val[-4:]}" if len(val) >= 4 else ("***" if val else "")
        return s

    @app.put("/api/settings")
    def put_settings(body: dict[str, Any]) -> dict[str, Any]:
        with _settings_lock:
            s = load_settings()
            if body.get("planner") in ("auto", "claude_code", "api"):
                s["planner"] = body["planner"]
            if body.get("gemini_backend") in ("auto", *ai_mod.GEMINI_BACKENDS):
                s["gemini_backend"] = body["gemini_backend"]
            if body.get("theme") in THEMES:
                s["theme"] = body["theme"]
            for k in ("profile", "pause_min", "pause_max", "retries", "flow_ui", "flow_ui_max_credits", "flow_ui_window",
                      "auto_backup", "auto_qc", "pre_qc", "keyframe_candidates", "qc_gate_assembly",
                      "fb_page_id", "yt_client_id", "yt_privacy", "auto_publish", "auto_publish_platforms"):
                if k in body:
                    s[k] = body[k]
            if "backup_remote" in body:
                try:
                    s["backup_remote"] = check_remote(str(body["backup_remote"] or DEFAULT_BACKUP_REMOTE))
                except BackupError as exc:
                    raise HTTPException(400, str(exc))
            s["auto_backup"] = bool(s.get("auto_backup"))
            s["auto_qc"] = bool(s.get("auto_qc", True))
            s["pre_qc"] = bool(s.get("pre_qc", True))
            s["keyframe_candidates"] = max(1, min(4, int(s.get("keyframe_candidates") or 2)))
            s["qc_gate_assembly"] = bool(s.get("qc_gate_assembly", True))
            s["auto_publish"] = bool(s.get("auto_publish"))
            if isinstance(s.get("auto_publish_platforms"), list):
                s["auto_publish_platforms"] = [p for p in s["auto_publish_platforms"] if p in ("facebook_reel", "facebook_story", "youtube")]
            else:
                s["auto_publish_platforms"] = []
            if s.get("yt_privacy") not in ("public", "unlisted", "private"):
                s["yt_privacy"] = "public"
            if body.get("anthropic_api_key"):
                s["anthropic_api_key"] = body["anthropic_api_key"].strip()
            if body.get("clear_anthropic_key"):
                s["anthropic_api_key"] = ""
            if body.get("gemini_api_key"):
                s["gemini_api_key"] = str(body["gemini_api_key"]).strip()
            if body.get("clear_gemini_key"):
                s["gemini_api_key"] = ""
            for sec in ("fb_access_token", "yt_client_secret", "yt_refresh_token"):
                if body.get(sec):
                    s[sec] = str(body[sec]).strip()
                if body.get(f"clear_{sec}"):
                    s[sec] = ""
            s["pause_min"] = max(0.0, float(s.get("pause_min") or 0))
            s["pause_max"] = max(float(s["pause_min"]), float(s.get("pause_max") or 0))
            s["retries"] = max(0, min(5, int(s.get("retries") or 0)))
            s["flow_ui"] = bool(s.get("flow_ui", True))
            s["flow_ui_max_credits"] = max(0, int(s.get("flow_ui_max_credits") or 0))
            if s.get("flow_ui_window") not in ("show", "hidden", "headless"):
                s["flow_ui_window"] = "hidden"
            if s.get("theme") not in THEMES:
                s["theme"] = "auto"
            save_settings(s)
        return get_settings()

    # ---- projects ----

    # ---- script library ("Kho kịch bản") ----

    @app.get("/api/scripts")
    def list_scripts() -> list[dict[str, Any]]:
        return script_library.list_scripts(workspace)

    @app.get("/api/scripts/{sid}")
    def get_script(sid: str) -> dict[str, Any]:
        try:
            folder = script_library.folder_of(workspace, sid)
            text = script_library.read_script(workspace, sid)
        except ValueError as exc:
            raise HTTPException(404, str(exc))
        return {**(script_library.entry(folder) or {}), "text": text}

    list_lock = threading.Lock()

    @app.get("/api/projects")
    def list_projects() -> list[dict[str, Any]]:
        with list_lock:  # the start-up warm-up and the page's first call share one pass instead of doing it twice
            return _list_projects()

    def _list_projects() -> list[dict[str, Any]]:
        out = []
        for d in workspace.iterdir():
            if d.is_dir() and not d.name.startswith(".") and (d / "storyboard.yaml").is_file():
                try:
                    out.append(summary(d.name))
                except Exception as exc:
                    out.append({"id": d.name, "title": d.name, "scenes": 0, "done": 0, "error": str(exc),
                                "updated": (d / "storyboard.yaml").stat().st_mtime})
        return sorted(out, key=lambda p: -p["updated"])

    @app.post("/api/projects")
    def create_project(body: NewProject) -> dict[str, Any]:
        chosen_model = _ai_model_or_400(body.ai_model)
        title = body.title.strip() or "Phim mới"
        pid, d = new_project_dir(title)
        if body.source == "template":
            data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
            data["title"] = title if body.title.strip() else data["title"]
        else:
            data = {"title": title, "aspect": "16:9", "model": None, "image_model": "nano2", "style": "",
                    "characters": [], "scenes": [{"id": "s01", "mode": "keyframe", "image_prompt": "", "prompt": ""}]}
        if chosen_model == ai_mod.GEMINI_PRO:
            data["ai_model"] = ai_mod.GEMINI_PRO
        data["model"] = model_meta.load().default_video_model  # new projects never start on a retiring model
        apply_engine(data, body.engine)
        (d / "storyboard.yaml").write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return {"id": pid}

    @app.post("/api/projects/import")
    async def import_project(file: UploadFile = File(...)) -> dict[str, Any]:
        try:
            data = yaml.safe_load((await file.read()).decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise HTTPException(400, f"File YAML không đọc được: {exc}")
        if not isinstance(data, dict) or "scenes" not in data:
            raise HTTPException(400, "File không phải storyboard (thiếu 'scenes').")
        pid, d = new_project_dir(str(data.get("title") or Path(file.filename or "phim").stem))
        # Images referenced by absolute path are copied in so the project is self-contained. Only image files
        # (a shared YAML must not pull e.g. ~/.ssh/id_rsa into the project); other paths are left as they are.
        def copy_in(holder: Any, attr: str, sub: str) -> None:
            src = holder.get(attr) if isinstance(holder, dict) else None
            if not (isinstance(src, str) and src and Path(src).is_absolute() and Path(src).is_file()
                    and Path(src).suffix.lower() in IMAGE_EXT):
                return
            folder = d / "assets" / sub if sub else d / "assets"
            folder.mkdir(parents=True, exist_ok=True)
            dest, n = folder / Path(src).name, 2
            # Two different pictures with the same file name must not overwrite each other.
            while dest.exists() and dest.read_bytes() != Path(src).read_bytes():
                dest, n = folder / f"{Path(src).stem}-{n}{Path(src).suffix}", n + 1
            if not dest.exists():
                shutil.copy2(src, dest)
            holder[attr] = dest.relative_to(d).as_posix()

        for s in data.get("scenes") or []:
            for attr in ("image", "end_image"):
                copy_in(s, attr, "")
        for c in data.get("characters") or []:
            copy_in(c, "image", "characters")
        for loc in data.get("locations") if isinstance(data.get("locations"), list) else []:
            copy_in(loc, "image", "locations")
        (d / "storyboard.yaml").write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return {"id": pid}

    def _lang_or_400(value: object, label: str, *, dialogue: bool) -> str:
        """A language sent by the "Phim mới" form: blank / too long / line break -> 400 (Vietnamese)."""
        try:
            v = (clean_dialogue_language if dialogue else clean_language)(value)
        except ValueError as exc:
            raise HTTPException(400, f"{label}: {exc}.")
        if v is None:
            raise HTTPException(400, f"{label}: hãy nhập tên ngôn ngữ.")
        return v

    def check_lang_fields(data: dict[str, Any], on_disk: dict[str, Any] | None = None) -> None:
        """Only the two language keys, when present (blank / null = not set). The rest of the storyboard keeps
        the "save a broken draft" behaviour, so the whole model is NOT validated here.
        With `on_disk`, a key left unchanged is not checked: a bad value hand-written in the YAML must not
        block every autosave of the other fields (it is still reported by the model errors)."""
        for key, label, clean in (("dialogue_language", "Ngôn ngữ thoại", clean_dialogue_language),
                                  ("subtitle_language", "Ngôn ngữ phụ đề", clean_language),
                                  ("ai_model", "Model AI", ai_mod.clean_ai_model)):
            if key in data and not (on_disk is not None and key in on_disk and on_disk[key] == data[key]):
                try:
                    clean(data[key])
                except ValueError as exc:
                    raise HTTPException(400, f"{label}: {exc}.")

    def check_format(body: PlanBody) -> bool:
        """400 for a bad format / sound / style / aspect; True when the basic flow is used."""
        if body.format is not None and body.format not in formats.FORMATS:
            raise HTTPException(400, f"Định dạng không hợp lệ: {body.format}.")
        if not formats.is_basic(body.format):
            return False
        if body.audio not in formats.AUDIO:
            raise HTTPException(400, f"Âm thanh / lời không hợp lệ: {body.audio}.")
        if body.visual_style not in formats.VISUALS:
            raise HTTPException(400, f"Phong cách hình ảnh không hợp lệ: {body.visual_style}.")
        if body.visual_style == "other" and not body.custom_style.strip():
            raise HTTPException(400, "Hãy mô tả phong cách hình ảnh.")
        if body.aspect not in ("16:9", "9:16"):
            raise HTTPException(400, "Flow chỉ tạo được video ngang 16:9 hoặc dọc 9:16.")
        return True

    def plan_basic_job(job: Job, body: PlanBody, scenes: int, backend: str, key: str | None, language: str,
                       *, ai_model: str = ai_mod.DEFAULT_AI_MODEL, extra_ai: dict[str, Any] | None = None) -> Any:
        from ..basic_planner import plan_basic

        via = _via_label(backend)
        f = formats.FORMATS[body.format]
        job.log(f"{ai_mod.ai_model_label(ai_model)} đang viết kịch bản {scenes} cảnh qua {via}…")
        job.log(f"Định dạng: {f['label']} · Âm thanh: {formats.AUDIO[body.audio]['label']} · "
                f"Hình ảnh: {formats.VISUALS[body.visual_style]['label']} · Khung: {body.aspect}")
        genres = formats.clean_genres(body.genres)
        if genres:
            job.log("Thể loại: " + ", ".join(formats.GENRES[g][0] for g in genres))
        job.log(f"Ý tưởng: {body.idea[:300]}")
        sb, _ = plan_basic(body.idea, fmt=body.format, audio=body.audio, visual=body.visual_style,
                           custom_style=body.custom_style, genres=genres, scenes=scenes, aspect=body.aspect,
                           language=language, backend=backend, api_key=key, log=job.log, **(extra_ai or {}))
        return sb

    @app.post("/api/projects/plan")
    def plan_project(body: PlanBody) -> dict[str, Any]:
        src_folder = script_folder(body)
        if not body.idea.strip():
            raise HTTPException(400, "Hãy nhập ý tưởng.")
        chosen_model = _ai_model_or_400(body.ai_model)
        basic = check_format(body)
        language = _lang_or_400(body.language, "Ngôn ngữ phụ đề", dialogue=False)
        dialogue = (_lang_or_400(body.dialogue_language, "Ngôn ngữ thoại", dialogue=True)
                    if body.dialogue_language is not None else None)
        backend = _ai_backend_or_400(chosen_model)
        s = load_settings()
        key = s.get("anthropic_api_key") or None
        extra_ai = _ai_extra_kw(chosen_model, s)

        def work(job: Job) -> dict[str, Any]:
            from ..planner import MAX_SCENES, plan_auto

            n = max(1, min(MAX_SCENES, body.scenes))
            if n != body.scenes:
                job.log(f"⚠ Số cảnh {body.scenes} ngoài giới hạn 1–{MAX_SCENES}; dùng {n} cảnh.")
            if basic:
                sb = plan_basic_job(job, body, n, backend, key, language, ai_model=chosen_model, extra_ai=extra_ai)
            else:
                via = _via_label(backend)
                job.log(f"⚠ {formats.DEPRECATED_NOTE}")
                job.log(f"{ai_mod.ai_model_label(chosen_model)} đang viết storyboard {n} cảnh qua {via}…")
                job.log(f"Ý tưởng: {body.idea[:300]}")
                dl_label = ("chưa đặt (Veo tự đoán)" if dialogue is None
                            else "không thoại" if dialogue == NO_DIALOGUE else dialogue)
                job.log(f"Ngôn ngữ — nhân vật nói: {dl_label}; phụ đề: "
                        f"{'không phụ đề' if language.casefold() == NO_SUBTITLES else language}")
                sb, _ = plan_auto(body.idea, backend=backend, api_key=key, scenes=n, log=job.log,
                                  aspect=body.aspect, language_hint=language, dialogue_language=dialogue, **extra_ai)
                if body.format:
                    sb.format = body.format
            apply_engine(sb, body.engine)
            pid, d = film_dir(sb.title, src_folder)
            save_storyboard(sb, d / "storyboard.yaml")
            remember_idea(d, body.idea)
            job.log(f"✔ Xong: “{sb.title}” — {len(sb.scenes)} cảnh, {len(sb.characters)} nhân vật.")
            return {"project": pid}

        return jobs.start("plan", "Viết storyboard bằng AI", None, work).public()

    @app.get("/api/projects/{pid}")
    def get_project(pid: str) -> dict[str, Any]:
        return detail(pid)

    @app.put("/api/projects/{pid}")
    def save_project(pid: str, body: SaveBody) -> dict[str, Any]:
        pdir(pid)
        try:
            on_disk = read_raw(pid)
        except (HTTPException, yaml.YAMLError, OSError):
            on_disk = None
        check_lang_fields(body.storyboard, on_disk)
        if "ai_model" in body.storyboard and ai_mod.clean_ai_model(body.storyboard.get("ai_model")) == ai_mod.DEFAULT_AI_MODEL:
            body.storyboard["ai_model"] = None
        write_raw(pid, body.storyboard)
        return detail(pid)

    @app.put("/api/projects/{pid}/yaml")
    def save_yaml(pid: str, body: YamlBody) -> dict[str, Any]:
        try:
            data = yaml.safe_load(body.text)
        except yaml.YAMLError as exc:
            raise HTTPException(400, f"YAML lỗi: {exc}")
        if not isinstance(data, dict):
            raise HTTPException(400, "YAML phải là một bảng (title, scenes, ...).")
        check_lang_fields(data)
        with sb_lock(pid):
            sb_path(pid).write_text(body.text, encoding="utf-8")
        return detail(pid)

    @app.post("/api/projects/{pid}/duplicate")
    def duplicate(pid: str) -> dict[str, Any]:
        src = pdir(pid)
        raw = read_raw(pid)
        title = f"{raw.get('title') or pid} (bản sao)"
        new_id, d = new_project_dir(title)
        shutil.copytree(src / "assets", d / "assets", dirs_exist_ok=True)
        raw["title"] = title
        raw.pop("project_id", None)
        (d / "storyboard.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
        src_prefs = ui_prefs.read(src)
        if "board" in src_prefs:
            src_board = src_prefs["board"]
            ui_prefs.update(d, lambda p: p.__setitem__("board", src_board))
        return {"id": new_id}

    @app.get("/api/projects/{pid}/board")
    def get_board(pid: str) -> dict[str, Any]:
        return ui_prefs.board_of(ui_prefs.read(pdir(pid)))

    @app.put("/api/projects/{pid}/board")
    async def put_board(pid: str, request: Request) -> dict[str, Any]:
        """Board layout (card positions, video links, view). Only ui.json: never the storyboard, never a job."""
        d = pdir(pid)
        too_big = HTTPException(413, f"Bố cục bảng quá lớn (tối đa {BOARD_MAX_BYTES // 1024} KB)")
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > BOARD_MAX_BYTES:
            raise too_big
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():  # stop early even without Content-Length (chunked)
            size += len(chunk)
            if size > BOARD_MAX_BYTES:
                raise too_big
            chunks.append(chunk)
        try:
            data = json.loads(b"".join(chunks))
        except ValueError:
            raise HTTPException(400, "Bố cục bảng không phải JSON hợp lệ")
        try:
            board = ui_prefs.validate_board(data)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        await run_in_threadpool(ui_prefs.update, d, lambda p: p.__setitem__("board", board))
        return board

    @app.delete("/api/projects/{pid}")
    def delete(pid: str) -> dict[str, Any]:
        d = pdir(pid)
        if jobs.current and jobs.current.status == "running" and jobs.current.project == pid:
            raise HTTPException(409, detail={"message": "Dự án đang chạy, hãy dừng trước.", "reason": "job_running"})
        jobs.cancel_project(pid)
        trash = workspace / ".trash"
        trash.mkdir(exist_ok=True)
        dest = trash / f"{pid}-{datetime.now():%Y%m%d-%H%M%S}"
        shutil.move(str(d), dest)  # recoverable: moved, not erased
        return {"ok": True, "trash": str(dest)}

    @app.post("/api/projects/{pid}/upload")
    async def upload(pid: str, file: UploadFile = File(...), kind: str = Form("image")) -> dict[str, Any]:
        sub = {"character": "characters", "location": "locations"}.get(kind, "")
        d = pdir(pid) / "assets" / sub
        d.mkdir(parents=True, exist_ok=True)
        name = Path(file.filename or "file").name
        ext = Path(name).suffix.lower()
        allowed = IMAGE_EXT if kind in ("image", "character", "location") else AUDIO_EXT
        if ext not in allowed:
            raise HTTPException(400, f"Chỉ nhận file {', '.join(sorted(allowed))}")
        stem = slugify(Path(name).stem)
        dest = d / f"{stem}{ext}"
        n = 2
        while dest.exists():
            dest, n = d / f"{stem}-{n}{ext}", n + 1
        with dest.open("wb") as fh:
            while chunk := await file.read(1 << 20):
                fh.write(chunk)
        return {"path": dest.relative_to(pdir(pid)).as_posix(), "url": file_url(pid, dest)}

    @app.get("/api/projects/{pid}/assets")
    def assets(pid: str) -> dict[str, Any]:
        base = pdir(pid)
        d = base / "assets"
        files = sorted(f for f in d.iterdir() if f.is_file()) if d.is_dir() else []
        chars = d / "characters"
        char_files = sorted(f for f in chars.iterdir() if f.is_file()) if chars.is_dir() else []
        locs = d / "locations"
        loc_files = sorted(f for f in locs.iterdir() if f.is_file()) if locs.is_dir() else []
        item = lambda f: {"path": f.relative_to(base).as_posix(), "url": file_url(pid, f)}
        return {
            "images": [item(f) for f in files + char_files + loc_files if f.suffix.lower() in IMAGE_EXT],
            "audio": [item(f) for f in files if f.suffix.lower() in AUDIO_EXT],
        }

    @app.get("/api/projects/{pid}/file/{rel:path}")
    def project_file(pid: str, rel: str):
        base = pdir(pid).resolve()
        p = (base / rel).resolve()
        if base not in p.parents or not p.is_file():
            raise HTTPException(404)
        return FileResponse(p)

    @app.post("/api/projects/{pid}/reveal")
    def reveal(pid: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        base = pdir(pid).resolve()
        target = base
        if body and body.get("path"):
            p = (base / body["path"]).resolve()
            if base in p.parents and p.exists():
                target = p
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target)] if target.is_file() else ["open", str(target)])
        elif os.name == "nt":
            subprocess.Popen(["explorer", "/select,", str(target)] if target.is_file() else ["explorer", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target if target.is_dir() else target.parent)])
        return {"ok": True}

    @app.post("/api/projects/{pid}/reset-i2v")
    def reset_i2v(pid: str) -> dict[str, Any]:
        state = State(out_dir(pid) / "state.json")
        state.data.pop("i2v_unsupported", None)
        state.data.pop("i2v_error", None)
        state.save()
        g = gflow(True)
        flow_caps.remember(g.binary, g.profile, i2v_unsupported=None, i2v_error=None)  # the next project tries too
        return detail(pid)

    @app.put("/api/projects/{pid}/final-settings")
    def final_settings(pid: str, body: FinalSettings) -> dict[str, Any]:
        def put(prefs: dict[str, Any]) -> dict[str, Any]:
            prefs["final"] = body.model_dump()
            return prefs["final"]

        return ui_prefs.update(pdir(pid), put)

    def saved_titles(pid: str) -> list[dict[str, str]]:
        from ..planner import _clean_titles

        return _clean_titles(ui_prefs.read(pdir(pid)).get("thumbnail_titles"), 20)  # old projects stored plain strings

    def suggest_titles_for(pid: str, sb: Storyboard, log: Callable[[str], None] = lambda *_: None) -> list[dict[str, str]]:
        from ..planner import suggest_titles

        model = sb.effective_ai_model
        s = load_settings()
        backend = _backend_for(model)
        if not backend:
            if model == ai_mod.GEMINI_PRO:
                raise RuntimeError(ai_mod.not_ready_message(ai_mod.GEMINI_PRO))
            raise RuntimeError("Chưa dùng được Claude: cài Claude Code và đăng nhập, hoặc thêm Anthropic API key trong Cài đặt.")
        label = ai_mod.ai_model_label(model)
        log(f"{label} đang nghĩ tiêu đề cho video…")
        titles = suggest_titles(sb, backend=backend, api_key=s.get("anthropic_api_key") or None,
                                **_ai_extra_kw(model, s))
        if not titles:
            raise RuntimeError(f"{label} không trả về tiêu đề nào.")
        ui_prefs.update(pdir(pid), lambda p: p.__setitem__("thumbnail_titles", titles))
        return titles

    @app.get("/api/prompt-rules")
    def prompt_rules_schema() -> dict[str, Any]:
        """The image and video rule sets of the "Quy tắc prompt" popup (rules.IMAGE_RULES / VIDEO_RULES)."""
        return rules_mod.rule_schema()

    @app.post("/api/projects/{pid}/prompt-rules/preview")
    def prompt_rules_preview(pid: str, body: RulesPreviewBody) -> dict[str, Any]:
        """The prompts one scene would send with these rules (nothing saved, nothing sent to Flow). Without a
        scene id: the first scene with dialogue, else the first scene."""
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        try:
            sb.prompt_rules = rules_mod.clean_prompt_rules(body.prompt_rules)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        scenes = {s.id: s for s in sb.scenes}
        if body.scene_id is not None and body.scene_id not in scenes:
            raise HTTPException(404, f"Không có cảnh {body.scene_id}")
        talking = [s for s in sb.scenes if s.spoken_lines() or (s.video_shot and s.video_shot.spoken())]
        s = scenes[body.scene_id] if body.scene_id else (talking or sb.scenes)[0]
        return {
            "scene": s.id,
            "image": sb.for_flow_keyframe(sb.image_prompt(s), s) if s.mode == "keyframe" else None,
            "video": sb.for_flow_video(sb.video_prompt(s), s),
        }

    @app.post("/api/projects/{pid}/thumbnail/titles")
    def thumbnail_titles(pid: str) -> dict[str, Any]:
        """Title ideas for the thumbnail (Claude). Not a job: it does not touch Flow."""
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        try:
            return {"titles": suggest_titles_for(pid, sb)}
        except RuntimeError as exc:
            raise HTTPException(400, str(exc))

    # ---- ask AI about the film ----

    def remember_idea(d: Path, idea: str) -> None:
        """Keep the idea the film was planned from (ui.json), so “Hỏi AI” knows it later."""
        idea = (idea or "").strip()[:8000]
        if idea:
            ui_prefs.update(d, lambda p: p.__setitem__("idea", idea))

    def ask_view(pid: str) -> dict[str, Any]:
        sections = film_chat.gather(pdir(pid), out_dir(pid))
        return {"messages": film_chat.load(out_dir(pid)),
                "context": [{"title": t, "chars": len(x)} for t, x in sections],
                "has_final": (out_dir(pid) / "final.mp4").is_file()}

    @app.get("/api/projects/{pid}/ask")
    def get_ask(pid: str) -> dict[str, Any]:
        return ask_view(pid)

    @app.post("/api/projects/{pid}/ask")
    def post_ask(pid: str, body: AskBody) -> dict[str, Any]:
        """A question about the film (AI, free on Flow). Not a job: it can run while Flow renders."""
        model = _project_ai_model(pid)
        backend = _ai_backend_or_400(model)
        s = load_settings()
        if film_chat.lock(out_dir(pid)).locked():
            raise HTTPException(409, detail={"message": "Đang trả lời câu hỏi trước, đợi một chút.", "reason": "ask_busy"})
        try:
            film_chat.ask(pdir(pid), out_dir(pid), body.question, with_pictures=body.pictures, backend=backend,
                          api_key=s.get("anthropic_api_key") or None, **_ai_extra_kw(model, s))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(502, str(exc))
        return ask_view(pid)

    @app.delete("/api/projects/{pid}/ask")
    def delete_ask(pid: str) -> dict[str, Any]:
        film_chat.clear(out_dir(pid))
        return ask_view(pid)

    # ---- posts for social networks ----

    @app.get("/api/projects/{pid}/social")
    def get_social(pid: str) -> dict[str, Any]:
        return {"result": social.load(out_dir(pid)), "platforms": social.PLATFORMS, "languages": social.LANGUAGES}

    @app.post("/api/projects/{pid}/social")
    def post_social(pid: str, body: SocialBody) -> dict[str, Any]:
        """Write Facebook / TikTok / Instagram posts in the chosen languages (AI, free on Flow)."""
        model = _project_ai_model(pid)
        backend = _ai_backend_or_400(model)
        s = load_settings()
        if film_chat.lock(out_dir(pid)).locked():
            raise HTTPException(409, detail={"message": "AI đang bận với phim này, đợi một chút.", "reason": "ask_busy"})
        try:
            social.generate(pdir(pid), out_dir(pid), body.platforms, body.languages, note=body.note,
                            with_pictures=body.pictures, backend=backend,
                            api_key=s.get("anthropic_api_key") or None, **_ai_extra_kw(model, s))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(502, str(exc))
        return get_social(pid)

    # ---- export & release packaging ----

    @app.post("/api/projects/{pid}/export")
    def post_export(pid: str, zip_archive: bool = False) -> dict[str, Any]:
        """Package the finished film and its publishing materials into a release folder or .zip."""
        from ..export import ExportError, export_package

        try:
            sb = load_storyboard(sb_path(pid))
        except Exception as exc:
            raise HTTPException(400, f"Storyboard lỗi: {exc}")
        try:
            res_path = export_package(sb, out_dir(pid), zip_archive=zip_archive)
        except ExportError as exc:
            raise HTTPException(400, str(exc))
        return {
            "path": str(res_path),
            "is_zip": zip_archive,
            "filename": res_path.name,
            "download_url": f"/api/projects/{pid}/export/download",
        }

    @app.get("/api/projects/{pid}/export/download")
    def download_export(pid: str):
        """Download the exported release zip archive."""
        from ..export import _safe_filename

        try:
            sb = load_storyboard(sb_path(pid))
        except Exception as exc:
            raise HTTPException(400, f"Storyboard lỗi: {exc}")
        slug = _safe_filename(sb.title or pid, default=pid)
        target_zip = out_dir(pid) / "exports" / f"{slug}_release.zip"
        if target_zip.is_file():
            return FileResponse(target_zip, filename=target_zip.name, media_type="application/zip")
        raise HTTPException(404, "Chưa có file nén phát hành (.zip). Hãy xuất gói kèm tùy chọn zip_archive.")

    # ---- auto-publish to Facebook Reels & YouTube ----

    @app.get("/api/projects/{pid}/publish")
    def get_publish(pid: str) -> dict[str, Any]:
        from .. import publisher

        s = load_settings()
        cfg = publisher.config_from_settings(s)
        sb = None
        try:
            sb = load_storyboard(sb_path(pid))
        except Exception:
            pass
        preview = {}
        if sb:
            for plat in publisher.PUBLISH_PLATFORMS:
                preview[plat] = publisher.build_metadata(sb, out_dir(pid), plat)
        return {
            "state": publisher.load_state(out_dir(pid)),
            "platforms": publisher.PUBLISH_PLATFORMS,
            "configured": {k: publisher.platform_configured(cfg, k) for k in publisher.PUBLISH_PLATFORMS},
            "yt_privacy": cfg.yt_privacy,
            "auto_publish": cfg.auto_publish,
            "auto_publish_platforms": cfg.auto_publish_platforms,
            "preview": preview,
        }

    @app.post("/api/projects/{pid}/publish")
    def post_publish(pid: str, body: PublishBody) -> dict[str, Any]:
        from .. import publisher

        pdir(pid)
        if not (out_dir(pid) / "final.mp4").is_file():
            raise HTTPException(400, "Chưa có phim hoàn chỉnh (final.mp4). Hãy ghép hoặc dựng phim trước khi đăng.")
        s = load_settings()
        cfg = publisher.config_from_settings(s)
        if body.privacy in ("public", "unlisted", "private"):
            cfg.yt_privacy = body.privacy  # type: ignore[assignment]
        picked = [p for p in publisher.PUBLISH_PLATFORMS if p in set(body.platforms)]
        if not picked:
            raise HTTPException(400, "Chọn ít nhất một nền tảng (Facebook Reels hoặc YouTube).")
        if not body.dry_run:
            unconfigured = [publisher.PUBLISH_PLATFORMS[p] for p in picked if not publisher.platform_configured(cfg, p)]
            if unconfigured:
                raise HTTPException(400, f"Chưa cấu hình tài khoản cho: {', '.join(unconfigured)}. Hãy mở Cài đặt để điền thông tin kết nối.")

        def work(job: Job) -> dict[str, Any]:
            model = _project_ai_model(pid)
            backend = _backend_for(model)
            res = publisher.publish_film(
                pdir(pid),
                out_dir(pid),
                picked,
                cfg,
                force=body.force,
                dry_run=body.dry_run,
                custom_title=body.title,
                custom_description=body.description,
                ai_backend=backend,
                api_key=s.get("anthropic_api_key") or None,
                log=job.log,
                **_ai_extra_kw(model, s),
            )
            out_res: dict[str, Any] = {"published": res["results"], "errors": res["errors"]}
            if res["errors"]:
                out_res["error"] = "; ".join(f"{k}: {v}" for k, v in res["errors"].items())
            return out_res

        label = ", ".join(publisher.PUBLISH_PLATFORMS[p] for p in picked)
        return jobs.start("publish", f"Đăng video ({label})", pid, work).public()

    @app.post("/api/projects/{pid}/characters/portraits")
    def portraits(pid: str, body: PortraitBody) -> dict[str, Any]:
        """Generate reference images for characters (free on Flow) and store them in the storyboard."""
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        wanted = set(body.names)
        unknown = wanted - {c.name for c in sb.characters}
        if unknown:
            raise HTTPException(400, f"Không có nhân vật: {', '.join(sorted(unknown))}")
        picked: list[tuple[int, Any, Path]] = []
        used: set[str] = set()
        for i, c in enumerate(sb.characters):
            if wanted and c.name not in wanted:
                continue
            if not wanted and c.image and Path(c.image).is_file() and not body.force:
                continue
            if not c.name.strip() or not c.description.strip():
                raise HTTPException(400, f"Nhân vật #{i + 1} cần có tên và mô tả trước khi tạo ảnh.")
            stem = slugify(c.name) if slugify(c.name) != "phim" else f"nhan-vat-{i + 1}"
            while stem in used:
                stem += f"-{i + 1}"
            used.add(stem)
            picked.append((i, c, pdir(pid) / "assets" / "characters" / f"{stem}.png"))
        if not picked:
            raise HTTPException(400, "Tất cả nhân vật đã có ảnh. Bấm “Tạo lại” ở từng nhân vật để làm lại.")
        settings = load_settings()

        def work(job: Job) -> dict[str, Any]:
            g = gflow(log=job.log)
            if not g.available():
                raise RuntimeError("không thấy lệnh gflow")
            pipe = Pipeline(sb, out_dir(pid), g, log=job.log, sleep=job.sleep, progress=job.set_progress)
            images: dict[str, str] = {}

            def save_one(idx: int, c: Any, dest: Path) -> None:
                """Store each image as soon as it is made, so the UI shows it before the job ends."""
                i = picked[idx][0]  # index in the storyboard (names may repeat)
                with sb_lock(pid):
                    raw = read_raw(pid)
                    chars = raw.get("characters") or []
                    if i < len(chars) and isinstance(chars[i], dict) and chars[i].get("name") == c.name:
                        rel = dest.relative_to(pdir(pid)).as_posix()
                        chars[i]["image"] = rel
                        images[c.name] = rel
                        write_raw(pid, raw)

            report = pipe.generate_portraits([(c, dest) for _, c, dest in picked], RunOptions(
                max_retries=int(settings.get("retries", 2)),
                pause=(float(settings.get("pause_min", 8)), float(settings.get("pause_max", 20))),
                should_stop=lambda: job.stop_requested), on_done=save_one)
            with sb_lock(pid):  # read-modify-write: a model change must not land in between
                raw = read_raw(pid)
                chars = raw.get("characters") or []
                for i, c, dest in picked:
                    if c.name in report.done and i < len(chars) and isinstance(chars[i], dict) and chars[i].get("name") == c.name:
                        rel = dest.relative_to(pdir(pid)).as_posix()
                        chars[i]["image"] = rel
                        images[c.name] = rel
                if images:
                    write_raw(pid, raw)
            job.log("")
            job.log(f"Xong: {len(report.done)} ảnh nhân vật | Lỗi: {len(report.failed)}")
            if report.aborted:
                job.log(f"⚠ {report.aborted}")
            res: dict[str, Any] = {"images": images, "failed": report.failed}
            if report.aborted or report.failed:
                res["error"] = report.aborted or f"{len(report.failed)} ảnh lỗi"
            return res

        title = "Tạo ảnh nhân vật" + (f" ({', '.join(c.name for _, c, _ in picked)})" if wanted else "")
        return jobs.start("portraits", title, pid, work).public()

    @app.post("/api/projects/{pid}/locations/images")
    def location_images(pid: str, body: LocationImagesBody) -> dict[str, Any]:
        """Generate reference images for locations (free on Flow) and store them in the storyboard."""
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        locs = sb.locations or []
        wanted = set(body.names)
        unknown = wanted - {loc.name for loc in locs}
        if unknown:
            raise HTTPException(400, f"Không có bối cảnh: {', '.join(sorted(unknown))}")
        picked: list[tuple[int, Any, Path]] = []
        used: set[str] = set()
        for i, loc in enumerate(locs):
            if wanted and loc.name not in wanted:
                continue
            if not wanted and sb.location_image(loc) and not body.force:
                continue
            if not loc.name.strip() or not (loc.description.strip() or (loc.image_prompt or "").strip()):
                raise HTTPException(400, f"Bối cảnh #{i + 1} cần có name và description (hoặc image_prompt).")
            stem = slugify(loc.name) if slugify(loc.name) != "phim" else f"boi-canh-{i + 1}"
            while stem in used:
                stem += f"-{i + 1}"
            used.add(stem)
            picked.append((i, loc, pdir(pid) / "assets" / "locations" / f"{stem}.png"))
        if not picked:
            raise HTTPException(400, "Tất cả bối cảnh đã có ảnh. Bấm “Tạo lại” ở từng bối cảnh để làm lại.")
        settings = load_settings()

        def store(raw: dict[str, Any], i: int, loc: Any, dest: Path, images: dict[str, str]) -> bool:
            raw_locs = raw.get("locations") if isinstance(raw.get("locations"), list) else []
            if i < len(raw_locs) and isinstance(raw_locs[i], dict) and raw_locs[i].get("name") == loc.name:
                rel = dest.relative_to(pdir(pid)).as_posix()
                raw_locs[i]["image"] = rel
                images[loc.name] = rel
                return True
            return False

        def work(job: Job) -> dict[str, Any]:
            g = gflow(log=job.log)
            if not g.available():
                raise RuntimeError("không thấy lệnh gflow")
            pipe = Pipeline(sb, out_dir(pid), g, log=job.log, sleep=job.sleep, progress=job.set_progress)
            chosen = {id(loc) for _, loc, _ in picked}
            hit = [s.id for s in sb.scenes if id(sb.scene_location(s)) in chosen and pipe.is_done(s)]
            if hit:
                job.log(f"⚠ Các cảnh đã có clip sẽ chuyển “Đã đổi” sau khi tạo ảnh bối cảnh: {', '.join(hit)} "
                        "(render lại video tốn credit; keyframe tạo lại miễn phí)")
            images: dict[str, str] = {}

            def save_one(idx: int, loc: Any, dest: Path) -> None:
                """Store each image as soon as it is made, so the UI shows it before the job ends."""
                with sb_lock(pid):
                    raw = read_raw(pid)
                    if store(raw, picked[idx][0], loc, dest, images):
                        write_raw(pid, raw)

            report = pipe.generate_location_images([(loc, dest) for _, loc, dest in picked], RunOptions(
                max_retries=int(settings.get("retries", 2)),
                pause=(float(settings.get("pause_min", 8)), float(settings.get("pause_max", 20))),
                should_stop=lambda: job.stop_requested), on_done=save_one)
            with sb_lock(pid):  # read-modify-write: a model change must not land in between
                raw = read_raw(pid)
                changed = False
                for i, loc, dest in picked:
                    if loc.name in report.done:
                        changed = store(raw, i, loc, dest, images) or changed
                if changed:
                    write_raw(pid, raw)
            job.log("")
            job.log(f"Xong: {len(report.done)} ảnh bối cảnh | Lỗi: {len(report.failed)}")
            if report.aborted:
                job.log(f"⚠ {report.aborted}")
            res: dict[str, Any] = {"images": images, "failed": report.failed}
            if report.aborted or report.failed:
                res["error"] = report.aborted or f"{len(report.failed)} ảnh lỗi"
            return res

        title = "Tạo ảnh bối cảnh" + (f" ({', '.join(loc.name for _, loc, _ in picked)})" if wanted else "")
        return jobs.start("locations", title, pid, work).public()

    # ---- model change ----

    def model_change_plan(pid: str, body: ModelChangeBody) -> model_change.ChangePlan:
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        try:
            return model_change.plan_change(Pipeline(sb, out_dir(pid), gflow(True)), model_meta.load(), body.target,
                                            scenes=body.scenes, include=body.include, rounding=body.rounding)
        except model_change.ChangeError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/api/projects/{pid}/model-change/preview")
    def model_change_preview(pid: str, body: ModelChangeBody) -> dict[str, Any]:
        pdir(pid)  # check pid before creating a lock for it
        with sb_lock(pid):  # hash and plan from the same file contents
            base = model_change.content_hash(sb_path(pid))
            plan = model_change_plan(pid, body)
        return plan.public(base)

    @app.post("/api/projects/{pid}/model-change")
    def model_change_apply(pid: str, body: ModelChangeBody) -> dict[str, Any]:
        """Only rewrites storyboard.yaml: no job, nothing sent to Flow (AC35)."""
        pdir(pid)  # check pid before creating a lock for it
        if jobs.current and jobs.current.status == "running" and jobs.current.project == pid:
            # a running video job keeps the storyboard it read at start: changing now could cost credits twice
            raise HTTPException(409, detail={"message": "Đang có job chạy, đợi xong rồi đổi model.",
                                             "reason": "job_running"})
        with sb_lock(pid):
            base = model_change.content_hash(sb_path(pid))  # before planning: the plan is made from these bytes
            plan = model_change_plan(pid, body)
            if not body.base:
                raise HTTPException(400, "Thiếu base (lấy từ bản xem trước).")
            if body.base != base:
                raise HTTPException(409, detail={"message": "Storyboard đã thay đổi từ lúc xem trước. Hãy xem trước lại.",
                                                 "reason": "stale_base"})
            if plan.bad_duration and not body.rounding:
                raise HTTPException(400, "Có cảnh có độ dài model mới không nhận: chọn làm tròn lên hoặc xuống.")
            changed = plan.has_changes()
            if changed:
                write_raw(pid, model_change.apply_to_raw(read_raw(pid), plan))
        if not changed:
            return {"changed": False, "message": "Không có gì thay đổi", "project": detail(pid)}
        return {"changed": True, "preview": plan.public(base), "project": detail(pid)}

    # ---- durations: round the scenes whose duration the model does not accept ----

    def durations_state(pid: str) -> tuple[Pipeline, model_meta.ModelMeta, str]:
        """(pipe, meta, base) from the file on disk. Call inside sb_lock(pid). 400 for a broken storyboard."""
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError, yaml.YAMLError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        pipe = Pipeline(sb, out_dir(pid), gflow(True), log=lambda *_: None)
        meta = model_meta.load()
        # the scene groups and allowed durations are in the base: a scene rendered or a models.yaml edit
        # between preview and round gives 409 stale_base
        base = dur.base_of(sb_path(pid).read_bytes(), dur.groups(pipe), dur.allowed_map(pipe, meta))
        return pipe, meta, base

    @app.post("/api/projects/{pid}/durations/preview")
    def durations_preview(pid: str) -> dict[str, Any]:
        """Only reads: the roundable scenes, the interrupted ones skipped, and the base for the round."""
        pdir(pid)  # check pid before creating a lock for it
        with sb_lock(pid):
            pipe, meta, base = durations_state(pid)
            scenes, skipped = dur.preview(pipe, meta)
        return {"scenes": scenes, "skipped": skipped, "base": base}

    @app.post("/api/projects/{pid}/durations/round")
    def durations_round(pid: str, body: RoundBody) -> dict[str, Any]:
        """Only rewrites `duration` in storyboard.yaml: no job, nothing sent to Flow. Done and interrupted
        scenes are never changed (recomputed here from the current state, even when the base matches)."""
        pdir(pid)  # check pid before creating a lock for it
        if body.direction not in dur.DIRECTIONS:
            raise HTTPException(400, "direction phải là up hoặc down.")
        if not body.base:
            raise HTTPException(400, "Thiếu base (lấy từ bản xem trước).")
        with jobs.lock:  # no job may start for this project while the storyboard is written
            if jobs.current and jobs.current.status == "running" and jobs.current.project == pid:
                raise HTTPException(409, detail={"message": "Đang có job chạy, đợi xong rồi làm tròn độ dài.",
                                                 "reason": "job_running"})
            with sb_lock(pid):
                pipe, meta, base = durations_state(pid)
                if body.base != base:
                    raise HTTPException(409, detail={
                        "message": "Storyboard vừa thay đổi từ lúc xem trước. Hãy xem lại bảng rồi áp dụng.",
                        "reason": "stale_base"})
                scenes, skipped = dur.preview(pipe, meta)
                edits = dur.edits_for(scenes, body.direction)
                if edits:
                    write_raw(pid, dur.apply_to_raw(read_raw(pid), edits), clean=False)
        changed = [{"id": r["id"], "from": r["duration"], "to": edits[r["id"]]} for r in scenes]
        return {"changed": bool(changed), "scenes": changed, "skipped": skipped, "project": detail(pid)}

    # ---- run / estimate ----

    def check_ids(sb: Storyboard, body: RunBody) -> None:
        """400 for scene ids in only/force/confirm_resend that are not in the storyboard."""
        unknown = (set(body.only) | set(body.force) | set(body.confirm_resend)) - {s.id for s in sb.scenes}
        if unknown:
            raise HTTPException(400, f"Không có cảnh: {', '.join(sorted(unknown))}")

    @dataclass
    class WebPlan:
        send: list[Scene]
        blocked: list[Scene]
        adopt: list[Scene]
        needs_confirm: list[str]  # forced interrupted scenes not ticked in confirm_resend (storyboard order)
        retired: list[dict[str, Any]]  # sent or forced scenes whose model is retired (storyboard order)
        unverified_clip: list[str]  # blocked legacy interrupted scenes with a readable clip
        bad_duration: list[dict[str, Any]]  # sent scenes with a duration their model does not accept
        blocked_bad_duration: list[dict[str, Any]]  # blocked (interrupted) scenes with a bad duration

    def web_video_plan(pipe: Pipeline, body: RunBody) -> WebPlan:
        """What a web video run does with each scene: the one rule for /estimate and /run. On the web an
        interrupted scene is only resent when its id is in `confirm_resend` (`retry_unknown` is ignored)."""
        force = set(body.force)
        plan = pipe.video_plan(set(body.only), force, False, confirm=set(body.confirm_resend))  # empty only = all
        blocked = [s for s, kind in plan if kind == "blocked"]
        needs = [s.id for s in blocked if s.id in force]
        send = [s for s, kind in plan if kind == "send"]
        meta = model_meta.load()
        rows = {r["id"]: r for r in dur.scan(pipe, meta)}  # adopted scenes are not checked (AC5)
        return WebPlan(
            send=send,
            blocked=blocked,
            adopt=[s for s, kind in plan if kind == "adopt"],
            needs_confirm=needs,
            retired=retirement.retired_of(pipe, meta, [s for s, kind in plan if kind == "send" or s.id in needs]),
            unverified_clip=[s.id for s in blocked if pipe.manual_clip_state(s) == "unverified"],
            bad_duration=[rows[s.id] for s in send if s.id in rows],
            blocked_bad_duration=[rows[s.id] for s in blocked if s.id in rows],
        )

    @app.post("/api/projects/{pid}/estimate")
    def estimate(pid: str, body: RunBody) -> dict[str, Any]:
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        check_ids(sb, body)
        pipe = Pipeline(sb, out_dir(pid), gflow(True))
        wp = web_video_plan(pipe, body)
        todo = wp.send
        kf_new = [s.id for s in todo if s.mode == "keyframe" and (not pipe.has_keyframe(s) or s.id in body.force_keyframes)]
        return {
            "renders": [{"id": s.id, "mode": s.mode, "model": s.model or sb.model or "mặc định",
                         "duration": s.duration, "prompt": s.prompt[:120]} for s in todo],
            "blocked": [s.id for s in wp.blocked],
            "adopt": [s.id for s in wp.adopt],
            "adopt_lines": [manual_clip.adopt_line(s.id, pipe.clip_path(s)) for s in wp.adopt],
            "unverified_clip": wp.unverified_clip,
            "new_keyframes": kf_new,
            "done": [s.id for s in sb.scenes if pipe.is_done(s)],
            "retired": wp.retired,
            "bad_duration": wp.bad_duration,
            "blocked_bad_duration": wp.blocked_bad_duration,
        }

    @app.post("/api/projects/{pid}/scenes/{sid}/adopt-clip")
    def adopt_clip(pid: str, sid: str) -> dict[str, Any]:
        """“Dùng clip này”: take clips/<sid>.mp4 for a scene interrupted by an older version. No job, nothing
        sent to Flow (dry gflow); the state is written all the same (`adopt_legacy_clip`)."""
        pdir(pid)
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        s = next((x for x in sb.scenes if x.id == sid), None)
        if s is None:
            raise HTTPException(404, f"Không có cảnh: {sid}")
        # Probe once outside jobs.lock (cached per path/size/mtime): ffprobe may take up to PROBE_TIMEOUT,
        # and jobs.lock blocks every job start. Inside, adopt_legacy_clip checks again (a cache hit if unchanged).
        manual_clip.check_file(Pipeline(sb, out_dir(pid), gflow(True), log=lambda *_: None).clip_path(s))
        with jobs.lock:  # no job may start for this project while the state is written
            if jobs.current and jobs.current.status == "running" and jobs.current.project == pid:
                raise HTTPException(409, detail={"message": "Dự án đang chạy, đợi xong rồi dùng clip.",
                                                 "reason": "job_running"})
            reason, msg = Pipeline(sb, out_dir(pid), gflow(True), log=lambda *_: None).adopt_legacy_clip(s)
        if reason:
            raise HTTPException(409, detail={"message": f"[{sid}] {msg}", "reason": reason})
        return detail(pid)  # outside jobs.lock: ffprobe/retirement for the whole project need no lock

    def _when(stamp: Any) -> float:
        try:
            return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0

    def _scene_snapshot(scene: dict) -> dict[str, Any]:
        return {k: scene.get(k) for k in ("prompt", "image_prompt", "dialogue", "camera", "video_shot")}

    @app.post("/api/projects/{pid}/scenes/{sid}/rewrite-prompt")
    def rewrite_prompt(pid: str, sid: str, body: RewriteBody | None = None) -> dict[str, Any]:
        """“Viết lại prompt”: Flow refused the scene (prominent people, harmful content, audio failed, clip
        deleted…). Claude rewrites the scene from the error so the same beat gets through. Not a job: nothing
        is sent to Flow; the user renders again when ready.

        Every rewrite is kept in ui.json (`rewrites`). Those Flow refused afterwards are sent back to Claude, who
        then re-stages the shot (new framing, no chaining from the previous keyframe) instead of rewording it:
        rewording alone does not get past a refusal Flow makes on the picture or the moment as a whole."""
        from .. import reviewer

        restage = bool(body and body.restage)
        pdir(pid)
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        if not any(x.id == sid for x in sb.scenes):
            raise HTTPException(404, f"Không có cảnh: {sid}")
        model = sb.effective_ai_model
        backend = _ai_backend_or_400(model)
        s = load_settings()
        st = State(out_dir(pid) / "state.json").scene(sid)
        error = str(st.get("error") or "").strip()
        if not error:
            raise HTTPException(400, f"[{sid}] Cảnh này không có lỗi từ Flow để viết lại.")
        raw = read_raw(pid)
        scene = next((x for x in raw.get("scenes") or [] if isinstance(x, dict) and x.get("id") == sid), None)
        if scene is None:
            raise HTTPException(404, f"Không có cảnh: {sid}")
        hist = [e for e in (ui_prefs.read(pdir(pid)).get("rewrites") or {}).get(sid) or [] if isinstance(e, dict)]
        sent = _when(st.get("submitted_at") or st.get("updated_at"))
        earlier = [e for e in hist if _when(e.get("at")) < sent]  # rewrites that were rendered and refused
        if restage and not earlier:
            earlier = [_scene_snapshot(scene)]  # the version that just failed
        try:
            fix = reviewer.soften_scene(sb, sid, error, earlier=earlier or None, backend=backend,
                                        api_key=s.get("anthropic_api_key") or None, **_ai_extra_kw(model, s))
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(502, f"{ai_mod.ai_model_label(model)} không viết lại được: {exc}")
        fix.id = sid
        changed = reviewer.apply_scene_fixes(raw, [fix])
        restaged = bool(changed and earlier)
        if restaged and scene.get("continue_previous") is not False:
            scene["continue_previous"] = False  # a new framing: do not start from the previous scene's picture
        if restaged and fix.camera is None and isinstance(scene.get("camera"), dict):
            # the old shot size / lens / composition describe the refused framing: keep only the move and speed
            kept = {k: v for k, v in scene["camera"].items() if k in ("movement", "speed")}
            if kept:
                scene["camera"] = kept
            else:
                scene.pop("camera", None)
        if changed:
            write_raw(pid, raw)
            entry = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), **_scene_snapshot(scene)}
            ui_prefs.update(pdir(pid), lambda p: p.setdefault("rewrites", {}).__setitem__(
                sid, ((p.get("rewrites") or {}).get(sid) or [])[-9:] + [entry]))
        out = detail(pid)
        out["rewrite"] = {"scene": sid, "changed": bool(changed), "restaged": restaged, "attempt": len(hist) + 1,
                          "issues": fix.issues, "prompt": fix.prompt, "image_prompt": fix.image_prompt,
                          "dialogue": [d.model_dump(exclude_none=True) for d in fix.dialogue] if fix.dialogue is not None else None}
        return out

    @app.post("/api/projects/{pid}/scenes/{sid}/select-keyframe")
    def select_keyframe(pid: str, sid: str, body: SelectKeyframeBody) -> dict[str, Any]:
        """Promote one of the ViMax parallel keyframe candidates (`1..k`) as the active keyframe for `sid`."""
        pdir(pid)
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        scene = next((x for x in sb.scenes if x.id == sid), None)
        if scene is None:
            raise HTTPException(404, f"Không có cảnh: {sid}")
        if scene.mode != "keyframe":
            raise HTTPException(400, f"Cảnh {sid} không dùng chế độ keyframe.")
        pipe = Pipeline(sb, out_dir(pid), gflow(True))
        try:
            pipe.select_keyframe_candidate(scene, body.index)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc))
        return detail(pid)

    # ---- editor agent: edit plan (edit.json) ----

    def edit_view(pid: str) -> dict[str, Any]:
        from ..capcut import FROM_FFMPEG, catalog
        from ..capcut import transition_catalog as capcut_catalog
        from ..editor import ClipInfo, load_plan, timeline, transition_catalog

        od = out_dir(pid)
        infos: dict[str, ClipInfo] = {}
        try:
            cache = json.loads((od / "edit_analysis.json").read_text(encoding="utf-8"))
            infos = {k: ClipInfo.model_validate(v["info"]) for k, v in cache.items()}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        plan = load_plan(od)
        total = None
        if plan and all(c.id in infos for c in plan.clips) and plan.clips:
            total = round(timeline(plan, infos)[1], 2)
        return {"plan": plan.model_dump() if plan else None, "transitions": transition_catalog(),
                "capcut_transitions": capcut_catalog(), "capcut_default": FROM_FFMPEG,
                "capcut_filters": list(catalog()["filters"]), "capcut_effects": list(catalog()["effects"]),
                "credits": _credits(od),
                "clips": {k: {"duration": v.duration, "has_audio": v.has_audio} for k, v in infos.items()},
                "total": total}

    @app.get("/api/projects/{pid}/edit-plan")
    def get_edit_plan(pid: str) -> dict[str, Any]:
        pdir(pid)
        return edit_view(pid)

    @app.put("/api/projects/{pid}/edit-plan")
    def put_edit_plan(pid: str, body: dict[str, Any]) -> dict[str, Any]:
        """Save a hand-tuned edit plan; the next “AI dựng phim” renders it as is (free)."""
        from ..editor import ClipInfo, EditPlan, sanitize, save_plan, screen_times

        try:
            plan = EditPlan.model_validate({**body, "source": "manual"})
        except ValidationError as exc:
            raise HTTPException(400, "Kế hoạch dựng không hợp lệ: " + "; ".join(_validation_errors(exc)))
        od = out_dir(pid)
        try:
            cache = json.loads((od / "edit_analysis.json").read_text(encoding="utf-8"))
            infos = {k: ClipInfo.model_validate(v["info"]) for k, v in cache.items()}
        except (OSError, ValueError, KeyError, TypeError):
            infos = {}
        order = [c.id for c in plan.clips]
        if order and all(i in infos for i in order):
            try:
                targets = screen_times(load_storyboard(pdir(pid) / "storyboard.yaml"))
            except Exception:  # noqa: BLE001 - a broken storyboard must not block saving the plan
                targets = {}
            plan = sanitize(plan, infos, order, targets)
        save_plan(plan, od)
        return edit_view(pid)

    @app.delete("/api/projects/{pid}/edit-plan")
    def delete_edit_plan(pid: str) -> dict[str, Any]:
        from ..editor import plan_path

        plan_path(out_dir(pid)).unlink(missing_ok=True)
        return edit_view(pid)

    @app.post("/api/projects/{pid}/run")
    def run(pid: str, body: RunBody) -> dict[str, Any]:
        path = sb_path(pid)
        try:
            sb = load_storyboard(path)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        check_ids(sb, body)
        if body.action not in {"dry", "keyframes", "video", "stitch", "edit", "capcut", "make", "thumbnail"}:
            raise HTTPException(400, "action không hợp lệ")
        if body.engine not in {"auto", "ai", "rules"}:
            raise HTTPException(400, "action không hợp lệ")
        if body.action in ("video", "make"):
            wp = web_video_plan(Pipeline(sb, out_dir(pid), gflow(True)), body)
            retired = wp.retired
            if retired:  # before jobs.start: no job, no backup, nothing sent to Flow
                raise HTTPException(409, detail={"message": f"Không thể render: {len(retired)} cảnh dùng model đã ngừng",
                                                 "reason": "model_retired", "retired": retired})
            if wp.bad_duration:  # same: refused before anything is sent (AC8)
                ids = ", ".join(r["id"] for r in wp.bad_duration)
                raise HTTPException(409, detail={
                    "message": f"Không thể render: {len(wp.bad_duration)} cảnh có độ dài model không nhận ({ids})",
                    "reason": "bad_duration", "bad_duration": wp.bad_duration})
            if wp.needs_confirm:  # a forced interrupted scene the user did not tick: may cost credits twice
                ids = ", ".join(wp.needs_confirm)
                raise HTTPException(428, detail={
                    "message": f"Cảnh {ids} bị ngắt khi render lần trước, có thể đã trừ credit. Kiểm tra trên Flow "
                               "rồi tick ô xác nhận trong hộp Render để gửi lại.",
                    "reason": "needs_confirm", "scenes": wp.needs_confirm})
        settings = load_settings()
        music = None
        if body.music:
            music = (pdir(pid) / body.music).resolve()
            if pdir(pid).resolve() not in music.parents or not music.is_file():
                raise HTTPException(400, "Không thấy file nhạc.")
        titles = {"dry": "Xem trước (không tốn credit)", "keyframes": "Tạo ảnh keyframe",
                  "video": "Render video", "stitch": "Ghép phim", "edit": "AI dựng phim", "capcut": "AI dựng phim bằng CapCut",
                  "make": "Render + ghép phim",
                  "thumbnail": "Tạo thumbnail"}
        scope = f" ({', '.join(body.only)})" if body.only else ""

        def do_run(job: Job, *, dry: bool, keyframes_only: bool) -> dict[str, Any]:
            nonlocal sb
            g = gflow(dry_run=dry, log=job.log)
            if not dry and not g.available():
                raise RuntimeError("không thấy lệnh gflow")
            if dry:
                job.log("== XEM TRƯỚC: không gửi gì lên Flow ==")
            elif not keyframes_only:
                # a scene Flow refused last time is changed first, as "Tạo tự động" does, not sent again as it was
                sb = rewrite_refused_scenes(job, pid, set(body.only) or None) or sb
            pipe = Pipeline(sb, out_dir(pid), g, log=job.log, sleep=job.sleep, progress=None if dry else job.set_progress)
            meta = model_meta.load()

            def after_clip(p: Pipeline, sid: str) -> None:
                if ab:
                    ab.trigger()
                st = p.state.scene(sid)
                if st.get("rendered_as") != "manual":  # a clip downloaded by hand cost nothing now
                    scene = next((x for x in sb.scenes if x.id == sid), None)
                    record_spend(meta.credits(scene.model or sb.model) if scene else None)

            retired = retirement.refuse_retired(sb) if not dry else (lambda _s: None)
            bad = dur.refuse_bad_duration(sb) if not dry else (lambda _s: None)
            eff_cand = 1
            eff_pre_qc = False
            ai_kw: dict[str, Any] = {}
            if not dry:
                model = sb.effective_ai_model
                backend = _backend_for(model)
                if body.pre_qc is False:
                    eff_cand = max(1, min(4, int(body.keyframe_candidates or 1)))
                    eff_pre_qc = False
                else:
                    raw_cand = (
                        body.keyframe_candidates
                        or sb.keyframe_candidates
                        or (int(settings.get("keyframe_candidates", 2)) if (backend and settings.get("pre_qc", True)) else 1)
                    )
                    eff_cand = max(1, min(4, int(raw_cand)))
                    eff_pre_qc = bool(body.pre_qc) if body.pre_qc is not None else bool(eff_cand > 1 or sb.qc_gate)
                if eff_cand > 1 or eff_pre_qc:
                    ai_kw = {
                        "backend": backend or "auto",
                        "api_key": settings.get("anthropic_api_key") or None,
                        **_ai_extra_kw(model, settings),
                    }
            report = pipe.run(RunOptions(
                only=set(body.only) or None, force=set(body.force), retry_unknown=False,
                confirm=set(body.confirm_resend),  # web: an interrupted scene is only resent when ticked
                max_retries=int(settings.get("retries", 2)),
                pause=(float(settings.get("pause_min", 8)), float(settings.get("pause_max", 20))),
                fail_fast=body.fail_fast, keyframes_only=keyframes_only,
                force_keyframes=set(body.force_keyframes),
                keyframe_candidates=eff_cand,
                pre_qc_gate=eff_pre_qc,
                strict_pre_qc=bool(sb.qc_gate),
                ai_kw=ai_kw,
                should_stop=lambda: job.stop_requested,
                after_scene=lambda sid: after_clip(pipe, sid),
                refuse=lambda s: retired(s) or bad(s),  # retired model first, then the duration
            ))
            job.log("")
            if dry:
                job.log(f"XEM TRƯỚC: {len(report.done)} cảnh sẽ được tạo, {len(report.skipped)} cảnh đã có.")
            else:
                job.log(f"Xong: {len(report.done)} | Bỏ qua: {len(report.skipped)} | Lỗi: {len(report.failed)}")
            for sid, err in report.failed.items():
                job.log(f"  ✘ {sid}: {err}")
            if report.aborted:
                job.log(f"⚠ {report.aborted}")
            res: dict[str, Any] = {"done": report.done, "skipped": report.skipped, "failed": report.failed}
            if report.aborted or report.failed:
                res["error"] = report.aborted or f"{len(report.failed)} cảnh lỗi"
            return res

        def ready_clips(job: Job) -> list[tuple[str, Path]]:
            state = State(out_dir(pid) / "state.json")
            pipe = Pipeline(sb, out_dir(pid), gflow(True))
            clips, missing = [], []
            for s in sb.scenes:
                v = Path(state.scene(s.id).get("video", ""))
                if pipe.is_done(s) or (body.allow_missing and state.scene(s.id).get("status") == DONE and v.is_file()):
                    clips.append((s.id, v))
                else:
                    missing.append(s.id)
            if missing and not body.allow_missing:
                raise RuntimeError(f"còn thiếu cảnh: {', '.join(missing)} (bật “Ghép cả khi thiếu cảnh” để ghép phần đã có)")
            if missing:
                job.log(f"Bỏ qua cảnh chưa có: {', '.join(missing)}")
            eff_skip = (body.skip_qc_failed if body.skip_qc_failed is not None
                        else bool(sb.qc_gate if sb.qc_gate is not None else settings.get("qc_gate_assembly", True)))
            kept, _dropped = qc.filter_clips_for_assembly(
                sb, out_dir(pid), clips, exclude_failed=eff_skip,
                run_local_qc=bool(settings.get("auto_qc", True)), log=job.log,
            )
            return kept

        def fill_subtitles(job: Job) -> None:
            """Translate missing vi / th / en subtitle lines (best effort) and save them to storyboard.yaml."""
            from ..planner import translate_subtitles

            if not sb.missing_subtitles():
                return
            model = sb.effective_ai_model
            backend = _backend_for(model)
            if backend is None:
                job.log(f"⚠ Chưa có {ai_mod.ai_model_label(model)} để dịch phụ đề; track còn thiếu bản dịch dùng tạm lời dẫn gốc.")
                return
            job.log("Dịch phụ đề sang Tiếng Việt / Thái / Anh…")
            try:
                added = translate_subtitles(sb, backend=backend, api_key=settings.get("anthropic_api_key") or None,
                                            **_ai_extra_kw(model, settings))
            except Exception as exc:  # the film still gets three tracks (untranslated lines fall back)
                job.log(f"⚠ Không dịch được phụ đề ({exc}); track còn thiếu dùng tạm lời dẫn gốc.")
                return
            if added:
                with sb_lock(pid):
                    raw = read_raw(pid)
                    if merge_subtitles_raw(raw, added):
                        write_raw(pid, raw)
                job.log(f"✔ Đã dịch phụ đề cho {len(added)} cảnh.")

        def do_edit(job: Job) -> dict[str, Any]:
            from ..editor import edit_film

            clips = ready_clips(job)
            fill_subtitles(job)
            model = sb.effective_ai_model
            backend = _backend_for(model)
            output, plan = edit_film(
                sb, clips, out_dir(pid), music=music, music_volume=body.volume, burn_subtitles=body.burn_subtitles,
                burn_language=body.burn_language,
                engine=body.engine, replan=body.replan, backend=backend or "auto", ai_available=backend is not None,
                api_key=settings.get("anthropic_api_key") or None, log=job.log, **_ai_extra_kw(model, settings))
            job.log(f"🎬 Phim đã dựng: {output}")
            return {"final": str(output), "edit_source": plan.source}

        def do_capcut(job: Job) -> dict[str, Any]:
            from .. import capcut as cc

            clips = ready_clips(job)
            if body.burn_subtitles:
                fill_subtitles(job)
            model = sb.effective_ai_model
            backend = _backend_for(model)
            folder, plan = cc.export_film(
                sb, clips, out_dir(pid), music=music, music_volume=body.volume, subtitles=body.burn_subtitles,
                subtitle_language=body.burn_language, root=settings.get("capcut_drafts_dir") or None,
                engine=body.engine, replan=body.replan, backend=backend or "auto", ai_available=backend is not None,
                api_key=settings.get("anthropic_api_key") or None, log=job.log, **_ai_extra_kw(model, settings))
            opened = body.open_capcut and cc.open_capcut()
            job.log(f"🎬 Dự án CapCut “{folder.name}” đã sẵn sàng. {'Đã mở CapCut: c' if opened else 'Mở CapCut và c'}họn "
                    "dự án ở màn hình chính (chưa thấy thì đóng rồi mở lại CapCut), chỉnh thêm rồi bấm Export.")
            return {"capcut_project": folder.name, "capcut_dir": str(folder), "edit_source": plan.source}

        def do_stitch(job: Job) -> dict[str, Any]:
            clips = ready_clips(job)
            fill_subtitles(job)
            output = out_dir(pid) / "final.mp4"
            assemble(sb, clips, output, music=music, music_volume=body.volume,
                     burn_subtitles=body.burn_subtitles, burn_language=body.burn_language, log=job.log)
            job.log(f"🎬 Phim hoàn chỉnh: {output}")
            return {"final": str(output)}

        def do_thumbnail(job: Job, remake: bool) -> dict[str, Any]:
            res: dict[str, Any] = {}
            if not (sb.thumbnail.text or "").strip():  # no title yet: let AI write one (editable later)
                try:
                    titles = saved_titles(pid) or suggest_titles_for(pid, sb, job.log)
                    title = titles[0]["text"]
                    sb.thumbnail.text = title
                    with sb_lock(pid):  # read-modify-write: a model change must not land in between
                        raw = read_raw(pid)
                        if not ((raw.get("thumbnail") or {}).get("text") or "").strip():
                            raw.setdefault("thumbnail", {})
                            if not isinstance(raw["thumbnail"], dict):
                                raw["thumbnail"] = {}
                            raw["thumbnail"]["text"] = title
                            write_raw(pid, raw)
                    vi = f" ({titles[0]['vi']})" if titles[0]["vi"] else ""
                    job.log(f"Tiêu đề ({ai_mod.ai_model_label(sb.ai_model)} gợi ý, sửa được): {title}{vi}")
                    res["title"] = title
                except Exception as exc:  # no Claude: fall back to the film title
                    job.log(f"  (không gợi ý được tiêu đề: {exc}; dùng tên phim)")
            g = gflow(log=job.log)
            pipe = Pipeline(sb, out_dir(pid), g, log=job.log, sleep=job.sleep)
            if (remake or not pipe.has_thumbnail_image()) and not g.available():
                raise RuntimeError("không thấy lệnh gflow")
            path = pipe.make_thumbnail(RunOptions(max_retries=int(settings.get("retries", 2))), remake=remake)
            res["thumbnail"] = str(path)
            return res

        ab: AutoBackup | None = None

        def work(job: Job) -> dict[str, Any]:
            nonlocal ab
            if body.action != "dry":
                ab = auto_backup(pid, job)
            try:
                return steps(job)
            finally:
                if ab:
                    ab.finish()  # whatever was made (clips, final.mp4, cover) goes to Drive

        def steps(job: Job) -> dict[str, Any]:
            if body.action == "thumbnail":
                return do_thumbnail(job, body.remake_thumbnail)
            if body.action == "dry":
                return do_run(job, dry=True, keyframes_only=False)
            if body.action == "keyframes":
                return do_run(job, dry=False, keyframes_only=True)
            if body.action == "stitch":
                return do_stitch(job)
            if body.action == "edit":
                return do_edit(job)
            if body.action == "capcut":
                return do_capcut(job)
            res = do_run(job, dry=False, keyframes_only=False)
            if res.get("done") and not job.stop_requested and settings.get("auto_qc", True):
                try:
                    run_qc(job, pid, set(res["done"]), force=False)
                except Exception as exc:  # noqa: BLE001 - the clips are rendered; QC is a bonus
                    job.log(f"⚠ AI QC không chạy được: {exc}")
            if body.action == "make" and not job.stop_requested:
                if res.get("error") and not body.allow_missing:
                    job.log("Có cảnh lỗi nên chưa ghép phim.")
                    return res
                res.update(do_edit(job) if body.smart_edit else do_stitch(job))
                if not (out_dir(pid) / "thumbnail.jpg").is_file():
                    try:
                        res.update(do_thumbnail(job, False))
                    except Exception as exc:  # the film is done; a missing cover is not a failure
                        job.log(f"⚠ Chưa làm được thumbnail: {exc}")
                maybe_auto_publish_job(job, pid, res)
            return res

        return jobs.start(body.action, titles[body.action] + scope, pid, work).public()

    # ---- AI & OpenMontage / ViMax QC ----

    def run_qc(job: Job, pid: str, only: set[str] | None, force: bool, *,
               local_only: bool = False, keyframes: bool = False) -> dict[str, Any]:
        sb = load_storyboard(sb_path(pid))
        model = sb.effective_ai_model
        s = load_settings()
        backend = None if local_only else _backend_for(model)
        pipe = Pipeline(sb, out_dir(pid), gflow(True))
        ai_extra = _ai_extra_kw(model, s)

        if keyframes:
            job.log("")
            job.log("=== ViMax Pre-QC: chấm chọn keyframe đầu vào trước khi render video ===")
            checked_kf: dict[str, str] = {}
            for sc in sb.scenes:
                if job.stop_requested:
                    break
                if sc.mode != "keyframe" or (only and sc.id not in only):
                    continue
                kf_p = pipe.keyframe_path(sc)
                if not kf_p.is_file():
                    continue
                if not force and qc.current_keyframe_qc(out_dir(pid), sc.id, kf_p) is not None:
                    continue
                cdir = out_dir(pid) / "keyframes" / "candidates"
                existing = sorted(cdir.glob(f"{sc.id}_c*.png")) if cdir.is_dir() else []
                cands = existing if existing else [kf_p]
                kf_ai_kw = {"backend": backend, "api_key": s.get("anthropic_api_key") or None, **ai_extra} if backend else {}
                sel = qc.select_best_keyframe(sb, sc, cands, allow_vlm=bool(backend), **kf_ai_kw)
                chosen = cands[max(0, min(len(cands) - 1, sel["best_index"] - 1))]
                if chosen.resolve() != kf_p.resolve():
                    shutil.copy2(chosen, kf_p)
                sel["sig"] = qc.clip_sig(kf_p)
                qc.save_keyframe_qc(out_dir(pid), sc.id, sel)
                checked_kf[sc.id] = sel["verdict"]
                tag = {"PASS": "✔", "MINOR": "△", "FAIL": "✘"}.get(sel["verdict"], "?")
                job.log(f"  {tag} [{sc.id}] {sel['verdict']} ({sel['score']}/10) — ứng viên #{sel['best_index']}/{len(cands)}")
            failed_kf = sorted(k for k, v in checked_kf.items() if v == "FAIL")
            return {"keyframe_qc": checked_kf, "qc_failed": failed_kf}

        job.log("")
        if backend:
            job.log("=== Hậu kiểm tự động (OpenMontage + AI QC): ffprobe, 4 frame, âm thanh & lời thoại ===")
            done = qc.run(pipe, only=only, force=force, log=job.log, stop=lambda: job.stop_requested,
                          backend=backend, api_key=s.get("anthropic_api_key") or None, **ai_extra)
            unchecked = {
                sc.id for sc in sb.scenes
                if not job.stop_requested
                and (not only or sc.id in only)
                and pipe.state.scene(sc.id).get("status") == DONE
                and qc.clip_of(pipe, sc).is_file()
                and sc.id not in done
                and qc.current(out_dir(pid), sc.id, qc.clip_of(pipe, sc)) is None
            }
            if unchecked:
                done.update(qc.run_openmontage(pipe, only=unchecked, force=force,
                                               log=job.log, stop=lambda: job.stop_requested))
        else:
            if not local_only:
                job.log("ℹ Chưa cấu hình VLM (Claude/Gemini) — chạy hậu kiểm kỹ thuật OpenMontage (ffprobe + 4 frame + âm thanh).")
            else:
                job.log("=== Hậu kiểm OpenMontage: ffprobe, trích xuất 4 frame (đen/lỗi chữ) & đo mức âm thanh ===")
            done = qc.run_openmontage(pipe, only=only, force=force, log=job.log, stop=lambda: job.stop_requested)
        failed = sorted(k for k, v in done.items() if v["verdict"] == "FAIL")
        if failed:
            label = "AI QC" if backend else "OpenMontage QC"
            job.log(f"⚠ {label} đánh FAIL: {', '.join(failed)} — xem lý do ở từng cảnh; “Render lại” nếu muốn (tốn credit).")
        return {"qc": {k: v["verdict"] for k, v in done.items()}, "qc_failed": failed}

    @app.post("/api/projects/{pid}/qc")
    def qc_project(pid: str, body: QCBody) -> dict[str, Any]:
        """Automated QC of rendered clips or keyframes (OpenMontage + VLM, or local-only OpenMontage). Free on Flow."""
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        scope = f" ({', '.join(body.only)})" if body.only else ""
        title = ("ViMax Pre-QC keyframe" if body.keyframes else ("OpenMontage QC" if body.local_only else "AI QC clip")) + scope
        return jobs.start("qc", title, pid,
                          lambda job: run_qc(job, pid, set(body.only) or None, body.force,
                                             local_only=body.local_only, keyframes=body.keyframes)).public()

    @app.post("/api/qc/model")
    def qc_model() -> dict[str, Any]:
        """Download the speech-to-text model QC uses to check dialogue (once, about 550 MB)."""
        if not qc.whisper_binary():
            raise HTTPException(400, "Chưa có whisper-cli: chạy `brew install whisper-cpp` trong Terminal.")

        def work(job: Job) -> dict[str, Any]:
            path = qc.download_model(log=job.log)
            job.log(f"✔ Đã có model: {path}")
            return {"model": str(path)}

        return jobs.start("qc_model", "Tải model nhận dạng giọng nói", None, work).public()

    def maybe_auto_publish_job(job: Job, pid: str, res: dict[str, Any], explicit_platforms: list[str] | None = None) -> None:
        from .. import publisher

        s = load_settings()
        pub_cfg = publisher.config_from_settings(s)
        plats = explicit_platforms if explicit_platforms is not None else (pub_cfg.auto_publish_platforms if pub_cfg.auto_publish else [])
        plats = [p for p in plats if p in publisher.PUBLISH_PLATFORMS]
        if not plats or not (out_dir(pid) / "final.mp4").is_file():
            return
        job.log("")
        job.log("=== Tự động đăng video lên mạng xã hội ===")
        model = _project_ai_model(pid)
        try:
            pub_res = publisher.publish_film(
                pdir(pid), out_dir(pid), plats, pub_cfg,
                ai_backend=_backend_for(model), api_key=s.get("anthropic_api_key") or None, log=job.log,
                **_ai_extra_kw(model, s),
            )
            res["published"] = pub_res["results"]
            if pub_res["errors"]:
                res["publish_errors"] = pub_res["errors"]
        except Exception as exc:
            job.log(f"⚠ Không tự động đăng được video: {exc}")

    # ---- autopilot: one button from the idea to the finished film ----

    def rewrite_refused_scenes(job: Job, pid: str, only: set[str] | None) -> Storyboard | None:
        """Before "Render video": scenes whose last answer was a content / sound refusal get the sound fix or an
        AI rewrite (`Autopilot.rewrite_refused`). The new storyboard when something changed, else None."""
        from ..autopilot import Autopilot, AutoSettings

        settings = load_settings()
        is_gemini = _project_ai_model(pid) == ai_mod.GEMINI_PRO

        def edit_raw(fn: Callable[[dict], bool]) -> bool:
            with sb_lock(pid):
                raw = read_raw(pid)
                if not fn(raw):
                    return False
                write_raw(pid, raw)
                return True

        pilot = Autopilot(sb_path(pid), out_dir(pid), gflow(log=job.log), settings=AutoSettings(
            ai_backend=(settings.get("gemini_backend") or "auto") if is_gemini else (settings.get("planner") or "auto"),
            api_key=settings.get("anthropic_api_key") or None,
            ai_model=ai_mod.GEMINI_PRO if is_gemini else None,
            gemini_api_key=(settings.get("gemini_api_key") or None) if is_gemini else None),
            log=job.log, sleep=job.sleep, should_stop=lambda: job.stop_requested, edit_raw=edit_raw)
        try:
            changed = pilot.rewrite_refused(only)
        except Exception as exc:  # noqa: BLE001 - the render itself still runs
            job.log(f"⚠ Không đổi được prompt của cảnh bị từ chối: {exc}")
            return None
        return load_storyboard(sb_path(pid)) if changed else None

    def auto_work(job: Job, pid: str, body: AutoBody) -> dict[str, Any]:
        from .. import publisher
        from ..autopilot import AutoError, Autopilot, AutoSettings

        settings = load_settings()
        pub_cfg = publisher.config_from_settings(settings)
        pub_plats = body.publish_platforms if body.publish_platforms else (pub_cfg.auto_publish_platforms if pub_cfg.auto_publish else [])
        g = gflow(log=job.log)
        if not g.available():
            raise RuntimeError("không thấy lệnh gflow")
        music = None
        if body.music:
            music = (pdir(pid) / body.music).resolve()
            if pdir(pid).resolve() not in music.parents or not music.is_file():
                music = None

        def edit_raw(fn: Callable[[dict], bool]) -> bool:
            with sb_lock(pid):
                raw = read_raw(pid)
                if not fn(raw):
                    return False
                write_raw(pid, raw)
                return True

        def on_stage(info: dict) -> None:
            job.stage = {**job.stage, **info}

        # "In phụ đề" chosen here also holds for later exports from the film's "Ghép phim" tab
        ui_prefs.update(pdir(pid), lambda p: p.setdefault("final", FinalSettings().model_dump())
                        .update(burn_subtitles=body.burn_subtitles))
        proj_model = _project_ai_model(pid)
        is_gemini = proj_model == ai_mod.GEMINI_PRO
        eff_auto_cand: int | None = body.keyframe_candidates
        if eff_auto_cand is None and not settings.get("pre_qc", True):
            eff_auto_cand = 1
        elif eff_auto_cand is None and _backend_for(proj_model) is not None:
            eff_auto_cand = int(settings.get("keyframe_candidates", 2))
        eff_skip_qc = (body.skip_qc_failed if body.skip_qc_failed is not None
                       else bool(settings.get("qc_gate_assembly", True)))
        pilot = Autopilot(sb_path(pid), out_dir(pid), g, settings=AutoSettings(
            review=body.review, burn_subtitles=body.burn_subtitles,
            rerender_budget=max(0, min(20, body.rerender_budget)),
            auto_rerender_qc=body.auto_rerender_qc,
            keyframe_candidates=eff_auto_cand,
            exclude_qc_failed=eff_skip_qc,
            music=music,
            ai_backend=(settings.get("gemini_backend") or "auto") if is_gemini else (settings.get("planner") or "auto"),
            api_key=settings.get("anthropic_api_key") or None,
            ai_model=ai_mod.GEMINI_PRO if is_gemini else None,
            gemini_api_key=(settings.get("gemini_api_key") or None) if is_gemini else None,
            max_retries=int(settings.get("retries", 2)),
            pause=(float(settings.get("pause_min", 8)), float(settings.get("pause_max", 20))),
            publish_platforms=pub_plats, publish_config=pub_cfg),
            log=job.log, sleep=job.sleep, progress=job.set_progress, should_stop=lambda: job.stop_requested,
            edit_raw=edit_raw, on_stage=on_stage)
        ab = auto_backup(pid, job)
        try:
            res = pilot.run()
        except AutoError as exc:
            job.log(f"✘ {exc}")
            return {"error": str(exc), "project": pid}
        finally:
            if ab:
                ab.finish()
        return {**res, "project": pid}

    # ---- Muse sign-in (F18) ----

    def muse_status() -> dict[str, Any]:
        from .. import muse_ui

        if os.environ.get("MUSE_UI_CMD"):  # a stand-in driver (tests): no profile to look at
            return {"signed_in": True}
        return muse_ui.session_status(os.environ.get("FILMMAKER_MUSE_PROFILE") or muse_ui.DEFAULT_PROFILE)

    def need_muse(uses_muse: bool) -> None:
        """Before a Muse film starts: refuse at once (with a sign-in button in the app) when Muse is surely signed
        out, instead of writing the storyboard and stopping at the first picture."""
        if not uses_muse:
            return
        st = muse_status()
        if st.get("signed_in") is False:
            raise HTTPException(409, detail={"message": f"Chưa đăng nhập Muse ({st.get('reason')}). Bấm “Đăng nhập Muse” rồi tạo lại.",
                                             "reason": "muse_login"})

    @app.get("/api/muse/status")
    def muse_status_api() -> dict[str, Any]:
        return muse_status()

    @app.post("/api/muse/login")
    def muse_login_api() -> dict[str, Any]:
        """Open the muse.ai window to sign in (the tool's own Muse profile), as a job: nothing to type in Terminal."""
        cmd = gflow().muse_command()
        if not cmd:
            raise HTTPException(400, "Không tìm thấy Python có Playwright (của gflow-cli). Cài gflow-cli trước.")

        def work(job: Job) -> dict[str, Any]:
            job.log("Cửa sổ muse.ai sẽ mở: đăng nhập (nhập mã 6 số nếu được hỏi), chờ tới trang chat. ĐỪNG đóng cửa sổ: "
                    "đăng nhập xong app tự lưu và đóng.")
            proc = subprocess.Popen([*cmd, "login"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            threading.Thread(target=lambda: [job.log(l.rstrip()) for l in proc.stderr], daemon=True).start()
            out = proc.communicate()[0]
            payload = gflow_mod._extract_json(out or "") or {}
            if proc.returncode != 0 or payload.get("status") != "ok":
                raise RuntimeError(((payload.get("error") or {}).get("detail")) or "đăng nhập Muse chưa xong")
            job.log("✔ Đã đăng nhập Muse.")
            return {"signed_in": True}

        return jobs.start("muse_login", "Đăng nhập Muse", None, work).public()

    @app.post("/api/projects/autopilot")
    def autopilot_new(body: AutoPlanBody) -> dict[str, Any]:
        """“Tạo tự động toàn bộ” in the new-film popup: plan the storyboard, then run every step."""
        src_folder = script_folder(body)
        if not body.idea.strip():
            raise HTTPException(400, "Hãy nhập ý tưởng.")
        need_muse(body.engine == "muse")
        chosen_model = _ai_model_or_400(body.ai_model)
        basic = check_format(body)
        language = _lang_or_400(body.language, "Ngôn ngữ phụ đề", dialogue=False)
        dialogue = (_lang_or_400(body.dialogue_language, "Ngôn ngữ thoại", dialogue=True)
                    if body.dialogue_language is not None else None)
        backend = _ai_backend_or_400(chosen_model)
        s = load_settings()
        key = s.get("anthropic_api_key") or None
        extra_ai = _ai_extra_kw(chosen_model, s)

        def work(job: Job) -> dict[str, Any]:
            from ..planner import plan_auto

            job.stage = {"key": "storyboard", "label": "Viết storyboard", "status": "running", "index": 1, "total": 10}
            job.log(f"=== Bước 1/10: Viết storyboard ({body.scenes} cảnh) ===")
            job.log(f"Ý tưởng: {body.idea[:300]}")
            from ..planner import MAX_SCENES

            n = max(1, min(MAX_SCENES, body.scenes))
            if n != body.scenes:
                job.log(f"⚠ Số cảnh {body.scenes} ngoài giới hạn 1–{MAX_SCENES}; dùng {n} cảnh.")
            if basic:
                sb = plan_basic_job(job, body, n, backend, key, language, ai_model=chosen_model, extra_ai=extra_ai)
            else:
                sb, _ = plan_auto(body.idea, backend=backend, api_key=key, scenes=n, log=job.log,
                                  aspect=body.aspect, language_hint=language, dialogue_language=dialogue, **extra_ai)
                if body.format:
                    sb.format = body.format
            apply_engine(sb, body.engine)
            pid, d = film_dir(sb.title, src_folder)
            save_storyboard(sb, d / "storyboard.yaml")
            remember_idea(d, body.idea)
            job.project = pid  # the UI opens the project while the rest runs
            # after a restart, go on with this project instead of writing a second film
            jobs.remember(job, {"method": "POST", "path": f"/api/projects/{pid}/autopilot",
                                "body": body.model_dump(include=set(AutoBody.model_fields))})
            job.title = f"Tạo tự động: {sb.title}"
            job.log(f"✔ “{sb.title}” — {len(sb.scenes)} cảnh, {len(sb.characters)} nhân vật.")
            return auto_work(job, pid, body)

        entry = script_library.entry(src_folder) if src_folder else None
        title = f"Tạo tự động: {entry['title']}" if entry else "Tạo tự động toàn bộ"
        return jobs.start("auto", title, None, work, queue=True).public()

    @app.post("/api/projects/{pid}/autopilot")
    def autopilot_resume(pid: str, body: AutoBody) -> dict[str, Any]:
        """“Tạo tự động” on an existing project: every step still missing, reviews included."""
        try:
            sb = load_storyboard(sb_path(pid))
        except (ValidationError, ValueError) as exc:
            raise HTTPException(400, "Storyboard còn lỗi: " + "; ".join(
                _validation_errors(exc) if isinstance(exc, ValidationError) else [str(exc)]))
        need_muse(any(gflow_mod.is_muse(m) for m in [sb.model, sb.image_model, *(sc.model for sc in sb.scenes)]))
        wp = web_video_plan(Pipeline(sb, out_dir(pid), gflow(True)), RunBody(action="video"))
        if wp.retired:
            raise HTTPException(409, detail={"message": f"Không thể render: {len(wp.retired)} cảnh dùng model đã ngừng",
                                             "reason": "model_retired", "retired": wp.retired})
        return jobs.start("auto", f"Tạo tự động: {sb.title}", pid, lambda job: auto_work(job, pid, body),
                          queue=True).public()

    # ---- backup (Google Drive via rclone) ----

    def rclone(log: Callable[[str], None] = lambda *_: None) -> Rclone:
        return Rclone(load_settings().get("backup_remote") or DEFAULT_BACKUP_REMOTE, log=log)

    def auto_backup(pid: str, job: Job) -> AutoBackup | None:
        if not load_settings().get("auto_backup"):
            return None
        r = rclone(job.log)
        if not r.available():
            job.log("⚠ Tự backup đang bật nhưng chưa cài rclone (brew install rclone) — bỏ qua backup.")
            return None
        return AutoBackup(lambda: r.backup(sb_path(pid), out_dir(pid)), log=job.log)

    @app.get("/api/backup")
    def backup_status() -> dict[str, Any]:
        r = rclone()
        out: dict[str, Any] = {"remote": r.remote, "auto": bool(load_settings().get("auto_backup")),
                               "available": r.available(), "version": None, "remotes": [], "configured": False}
        if out["available"]:
            out["version"] = r.version()
            try:
                out["remotes"] = r.remotes()
            except BackupError as exc:
                out["error"] = str(exc)
            name = r.remote.split(":", 1)[0] + ":" if ":" in r.remote else None
            out["configured"] = name is None or name in out["remotes"]  # a plain local folder needs no remote
        return out

    @app.get("/api/backups")
    def backups() -> dict[str, Any]:
        r = rclone()
        try:
            names = r.list_backups()
        except BackupError as exc:
            raise HTTPException(400, str(exc))
        local = {d.name for d in workspace.iterdir() if d.is_dir()} if workspace.is_dir() else set()
        return {"remote": r.remote, "items": [{"name": n, "local": n in local} for n in names]}

    @app.post("/api/projects/{pid}/backup")
    def backup_project(pid: str) -> dict[str, Any]:
        sb_path(pid)  # 404 for unknown projects

        def work(job: Job) -> dict[str, Any]:
            return {"backup": rclone(job.log).backup(sb_path(pid), out_dir(pid))}

        return jobs.start("backup", "Backup lên Drive", pid, work).public()

    @app.post("/api/backups/restore")
    def restore_backup(body: RestoreBody) -> dict[str, Any]:
        try:
            name = check_name(body.name)
        except BackupError as exc:
            raise HTTPException(400, str(exc))
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            raise HTTPException(400, "Bản backup này không phải dự án của giao diện; khôi phục bằng lệnh "
                                     f"`filmmaker restore {name}`.")
        if (workspace / name).exists():
            raise HTTPException(409, detail={
                "message": f"Đã có dự án “{name}” trên máy. Xoá hoặc đổi tên dự án đó trước khi khôi phục.",
                "reason": "project_exists"})

        def work(job: Job) -> dict[str, Any]:
            r = rclone(job.log)
            m = r.manifest(name)
            if m.get("storyboard") != "storyboard.yaml":
                raise BackupError(f"bản backup {name} được tạo từ CLI; khôi phục bằng lệnh `filmmaker restore {name}`")
            target = workspace / name
            try:
                r.restore(name, target)
            except BaseException:
                if target.exists() and not (target / "storyboard.yaml").is_file():
                    shutil.rmtree(target, ignore_errors=True)  # do not leave half a project behind
                raise
            return {"id": name}

        return jobs.start("restore", f"Khôi phục {name} từ Drive", name, work).public()

    # ---- video analysis (Phân tích video) ----

    analyses_root = workspace / ".analyses"

    def adir(aid: str) -> Path:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", aid) or not (analyses_root / aid / "analysis.json").is_file():
            raise HTTPException(404, "không có bản phân tích này")
        return analyses_root / aid

    def analysis_url(aid: str, rel: str | None) -> str | None:
        return f"/api/analyses/{aid}/file/{rel}" if rel else None

    @app.get("/api/analyses")
    def analyses() -> list[dict[str, Any]]:
        out = va.list_analyses(analyses_root)
        for a in out:
            a["thumb"] = analysis_url(a["id"], a.get("thumb"))
        return out

    @app.post("/api/analyses")
    def start_analysis(body: AnalyzeBody) -> dict[str, Any]:
        url = body.url.strip()
        if not va.is_url(url):
            raise HTTPException(400, "Hãy dán một link http(s) tới video.")
        chosen_model = _ai_model_or_400(body.ai_model)
        backend = _ai_backend_or_400(chosen_model)
        s = load_settings()
        key = s.get("anthropic_api_key") or None
        extra_ai = _ai_extra_kw(chosen_model, s)
        aid = va.new_id(re.sub(r"^https?://(www\.)?", "", url).split("/")[0])
        folder = analyses_root / aid

        def work(job: Job) -> dict[str, Any]:
            job.log(f"Phân tích video: {url}")
            try:
                data = va.analyze(url, folder, use_rea=body.use_rea, backend=backend, api_key=key,
                                  allow_local=False, log=job.log, should_stop=lambda: job.stop_requested,
                                  **extra_ai)
            except va.AnalysisStopped:
                shutil.rmtree(folder, ignore_errors=True)
                raise Stopped() from None
            except va.AnalysisError as exc:
                shutil.rmtree(folder, ignore_errors=True)
                raise RuntimeError(str(exc)) from None
            except Exception:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            return {"analysis": aid, "title": data["ai"].get("title_vi", "")}

        return jobs.start("analyze", "Phân tích video", None, work).public()

    @app.get("/api/analyses/{aid}")
    def get_analysis(aid: str) -> dict[str, Any]:
        d = adir(aid)
        data = va.load(d)
        src = data.get("source") or {}
        data["video_url"] = analysis_url(aid, src.get("file")) if (d / str(src.get("file") or "-")).is_file() else None
        for s in data.get("sheets") or []:
            s["url"] = analysis_url(aid, s["file"])
        data["suggested_scenes"] = va.suggested_scenes(data)
        data["recipe_timing_vi"] = va.recipe_timing_vi(data)
        data["folder"] = str(d)
        rea_report = d / "rea" / "report.html"
        data["rea_report"] = analysis_url(aid, "rea/report.html") if rea_report.is_file() else None
        return data

    @app.get("/api/analyses/{aid}/budget")
    def analysis_budget(aid: str, n: int | None = None) -> dict[str, Any]:
        """How the reference's length splits into n scenes (n omitted: the suggested count)."""
        data = va.load(adir(aid))
        n = max(1, min(va.MAX_SCENES, n)) if n else None
        b = va.scene_budget(data.get("measured") or {}, n)
        return {"scenes": len(b), "lengths": [x["length"] for x in b], "text": va.recipe_timing_vi(data, n)}

    @app.get("/api/analyses/{aid}/file/{rel:path}")
    def analysis_file(aid: str, rel: str):
        base = adir(aid).resolve()
        p = (base / rel).resolve()
        if base not in p.parents or not p.is_file():
            raise HTTPException(404)
        return FileResponse(p)

    @app.delete("/api/analyses/{aid}")
    def delete_analysis(aid: str) -> dict[str, Any]:
        d = adir(aid)
        if jobs.current and jobs.current.status == "running" and jobs.current.kind in ("analyze", "crawl_analyze"):
            raise HTTPException(409, detail={"message": "Đang có phân tích chạy; chờ xong rồi xoá.",
                                             "reason": "job_running"})
        shutil.rmtree(d)
        return {"ok": True}

    @app.post("/api/analyses/{aid}/film")
    def film_from_analysis(aid: str, body: StyleFilmBody) -> dict[str, Any]:
        d = adir(aid)
        chosen_model = _ai_model_or_400(body.ai_model)
        language = _lang_or_400(body.language, "Ngôn ngữ phụ đề", dialogue=False)
        dialogue = (_lang_or_400(body.dialogue_language, "Ngôn ngữ thoại", dialogue=True)
                    if body.dialogue_language is not None else None)
        backend = _ai_backend_or_400(chosen_model)
        s = load_settings()
        key = s.get("anthropic_api_key") or None
        extra_ai = _ai_extra_kw(chosen_model, s)
        data = va.load(d)

        def work(job: Job) -> dict[str, Any]:
            n = body.scenes or va.suggested_scenes(data)
            title = data['ai'].get('title_vi', aid)
            label = ai_mod.ai_model_label(chosen_model)
            if body.mode == "same":
                job.log(f"{label} đang viết storyboard {n} cảnh làm lại giống “{title}”, chỉ đổi nhân vật…")
            else:
                job.log(f"{label} đang viết storyboard {n} cảnh theo phong cách “{title}”…")
            if body.idea.strip():
                job.log(("Ghi chú: " if body.mode == "same" else "Ý tưởng: ") + body.idea.strip()[:300])
            elif body.mode == "style":
                job.log(f"Chưa có ý tưởng: {label} tự nghĩ một câu chuyện mới cùng thể loại.")
            job.log(va.recipe_timing_vi(data, n))
            sb, _ = va.plan_from_analysis(data, body.idea, scenes=n, language_hint=language,
                                          dialogue_language=dialogue, backend=backend, api_key=key, mode=body.mode,
                                          **extra_ai)
            pid, pd = new_project_dir(sb.title)
            save_storyboard(sb, pd / "storyboard.yaml")
            va.copy_reference(d, pd)
            job.log(f"✔ Xong: “{sb.title}” — {len(sb.scenes)} cảnh, khung {sb.aspect}. "
                    "Hướng dẫn dựng theo video mẫu đã lưu trong storyboard (edit_style) cho agent dựng phim.")
            return {"project": pid}

        return jobs.start("plan", "Viết phim theo video mẫu", None, work).public()

    # ---- video crawler (Crawl video) ----

    crawls_root = workspace / ".crawls"

    def cdir(cid: str) -> Path:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", cid) or not (crawls_root / cid / cr.CRAWL_FILE).is_file():
            raise HTTPException(404, "không có đợt crawl này")
        return crawls_root / cid

    def crawl_file_url(cid: str, rel: str | None) -> str | None:
        return f"/api/crawls/{cid}/file/{rel}" if rel else None

    @app.get("/api/crawls")
    def crawls() -> list[dict[str, Any]]:
        return cr.list_crawls(crawls_root, analyses_root)

    @app.post("/api/crawls")
    def start_crawl(body: CrawlBody) -> dict[str, Any]:
        try:
            urls = cr.parse_sources(body.urls)
            browser = cr.validate_browser(body.cookies_from_browser)
        except cr.CrawlError as exc:
            raise HTTPException(400, str(exc)) from None
        if not (1 <= body.top_n <= cr.MAX_TOP):
            raise HTTPException(400, f"top_n phải từ 1 đến {cr.MAX_TOP}.")
        if not (5 <= body.scan_limit <= cr.MAX_SCAN_LIMIT):
            raise HTTPException(400, f"scan_limit phải từ 5 đến {cr.MAX_SCAN_LIMIT}.")
        if body.min_duration is not None and body.min_duration < 0:
            raise HTTPException(400, "Độ dài tối thiểu không hợp lệ.")
        if body.max_duration is not None and body.max_duration <= 0:
            raise HTTPException(400, "Độ dài tối đa không hợp lệ.")
        if (body.min_duration is not None and body.max_duration is not None
                and body.min_duration > body.max_duration):
            raise HTTPException(400, "Độ dài tối thiểu không được lớn hơn độ dài tối đa.")
        if not va.ytdlp_command():
            raise HTTPException(400, "Cần cài yt-dlp (brew install yt-dlp) để crawl video từ YouTube / TikTok / Facebook.")

        first_host = re.sub(r"^https?://(www\.)?", "", urls[0]).split("/")[0]
        base_cid = va.new_id(f"crawl-{first_host}")
        cid, k = base_cid, 2
        while (crawls_root / cid).exists():
            cid, k = f"{base_cid}-{k}", k + 1
        folder = crawls_root / cid

        def work(job: Job) -> dict[str, Any]:
            try:
                data = cr.crawl(
                    urls,
                    folder,
                    top_n=body.top_n,
                    per_source=body.per_source,
                    scan_limit=body.scan_limit,
                    shorts_only=body.shorts_only,
                    min_duration=body.min_duration,
                    max_duration=body.max_duration,
                    cookies_from_browser=browser,
                    log=job.log,
                    should_stop=lambda: job.stop_requested,
                )
                if body.download:
                    data = cr.download_top_videos(
                        data, folder, log=job.log, should_stop=lambda: job.stop_requested,
                    )
            except cr.CrawlStopped:
                shutil.rmtree(folder, ignore_errors=True)
                raise Stopped() from None
            except cr.CrawlError as exc:
                shutil.rmtree(folder, ignore_errors=True)
                raise RuntimeError(str(exc)) from None
            except Exception:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            return {"crawl": cid, "title": data.get("title", ""), "count": len(data.get("videos") or [])}

        return jobs.start("crawl", f"Crawl {len(urls)} kênh/trang", None, work).public()

    @app.get("/api/crawls/{cid}")
    def get_crawl(cid: str) -> dict[str, Any]:
        d = cdir(cid).resolve()
        data = cr.link_analyses(cr.load(d), analyses_root)
        for v in data.get("videos") or []:
            rel = str(v.get("downloaded_file") or "").strip()
            local_ok = False
            if rel:
                cand = (d / rel).resolve()
                local_ok = d in cand.parents and cand.is_file()
            v["local_video_url"] = crawl_file_url(cid, rel) if local_ok else None
        data["folder"] = str(d)
        data["report_url"] = crawl_file_url(cid, "report.md") if (d / "report.md").is_file() else None
        data["urls_file_url"] = crawl_file_url(cid, "urls.txt") if (d / "urls.txt").is_file() else None
        return data

    @app.get("/api/crawls/{cid}/file/{rel:path}")
    def crawl_file(cid: str, rel: str):
        base = cdir(cid).resolve()
        p = (base / rel).resolve()
        if base not in p.parents or not p.is_file():
            raise HTTPException(404)
        return FileResponse(p)

    @app.delete("/api/crawls/{cid}")
    def delete_crawl(cid: str) -> dict[str, Any]:
        d = cdir(cid)
        if jobs.current and jobs.current.status == "running" and jobs.current.kind in ("crawl", "crawl_analyze"):
            raise HTTPException(409, detail={"message": "Đang có tác vụ crawl/phân tích chạy; chờ xong rồi xoá.",
                                             "reason": "job_running"})
        shutil.rmtree(d)
        return {"ok": True}

    @app.post("/api/crawls/{cid}/analyze")
    def analyze_from_crawl(cid: str, body: CrawlAnalyzeBody) -> dict[str, Any]:
        d = cdir(cid)
        if not body.urls:
            raise HTTPException(400, "Hãy chọn ít nhất một video để phân tích.")
        chosen_model = _ai_model_or_400(body.ai_model)
        backend = _ai_backend_or_400(chosen_model)
        s = load_settings()
        key = s.get("anthropic_api_key") or None
        extra_ai = _ai_extra_kw(chosen_model, s)
        saved = cr.load(d)
        by_key = {cr.canonical_video_key(v.get("url") or ""): v for v in saved.get("videos") or []}

        targets: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for raw_u in body.urls[:cr.MAX_TOP]:
            u = cr.safe_http_url(raw_u)
            if not u:
                raise HTTPException(400, f"Link video không hợp lệ: {str(raw_u)[:100]}")
            ck = cr.canonical_video_key(u)
            if ck in seen_keys:
                continue
            seen_keys.add(ck)
            targets.append(dict(by_key[ck]) if ck in by_key else {"url": u})

        def work(job: Job) -> dict[str, Any]:
            try:
                res = cr.analyze_crawled(
                    targets,
                    analyses_root,
                    crawl_dir=d,
                    use_rea=body.use_rea,
                    force=body.force,
                    backend=backend,
                    api_key=key,
                    log=job.log,
                    should_stop=lambda: job.stop_requested,
                    **extra_ai,
                )
            except cr.CrawlStopped:
                raise Stopped() from None
            except cr.CrawlError as exc:
                raise RuntimeError(str(exc)) from None
            return {
                "crawl": cid,
                **res,
                "open_single": bool(body.open_single and len(targets) == 1),
            }

        label = "Phân tích video từ crawl" if len(targets) == 1 else f"Phân tích {len(targets)} video từ crawl"
        return jobs.start("crawl_analyze", label, None, work).public()

    # ---- clone video (Clone video: same clip, new cast) ----

    clones_root = workspace / ".clones"
    CLONE_MODELS = {"regen": ("veo-lite", "omni-1.2-flash", cl.MUSE_MODEL), "edit": ("omni-flash",)}
    CAST_KEYS = ("name", "role_vi", "replaces", "new_look")
    PLAN_KEYS = ("setting", "camera", "first_frame", "sounds")
    STILL_KEYS = ("setting", "camera", "first_frame")  # what the start frame is drawn from

    def kdir(kid: str) -> Path:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", kid) or not (clones_root / kid / cl.STATE).is_file():
            raise HTTPException(404, "không có bản clone này")
        return clones_root / kid

    def clone_url(kid: str, folder: Path, rel: str | None) -> str | None:
        if not rel:
            return None
        f = folder / rel
        return f"/api/clones/{kid}/file/{rel}?v={int(f.stat().st_mtime)}" if f.is_file() else None

    def clone_busy(kid: str) -> bool:
        j = jobs.current
        return bool(j and j.status == "running" and j.kind.startswith("clone") and j.project == "clone:" + kid)

    def clone_summary(kid: str, folder: Path, data: dict[str, Any]) -> dict[str, Any]:
        segs = data.get("segments") or []
        thumb = next((r for r in ("keyframes/seg01.png", "segments/seg01.jpg") if (folder / r).is_file()), None)
        return {"id": kid, "title": data.get("title") or kid, "mode": data.get("mode") or "edit",
                "model": data.get("model"), "duration": data.get("duration"), "aspect": data.get("aspect"),
                "segments": len(segs), "done": sum(1 for x in segs if x.get("status") == "done"),
                "has_final": (folder / "final.mp4").is_file(), "thumb": clone_url(kid, folder, thumb),
                "created": (folder / cl.STATE).stat().st_ctime}

    @app.get("/api/clones")
    def clones() -> list[dict[str, Any]]:
        out = []
        if clones_root.is_dir():
            for d in clones_root.iterdir():
                try:
                    out.append(clone_summary(d.name, d, cl.load(d)))
                except Exception:
                    continue
        return sorted(out, key=lambda x: -x["created"])

    def clone_model(mode: str, model: str | None) -> str:
        if mode not in CLONE_MODELS:
            raise HTTPException(400, f"Không có chế độ {mode}.")
        model = model or CLONE_MODELS[mode][0]
        if model not in CLONE_MODELS[mode]:
            raise HTTPException(400, f"Model {model} không dùng được cho chế độ này.")
        return model

    def start_clone_job(source: str, folder: Path, kid: str, mode: str, model: str, *, title: str = "",
                        upload: Path | None = None) -> dict[str, Any]:
        backend = _ai_backend_or_400(ai_mod.DEFAULT_AI_MODEL)

        def work(job: Job) -> dict[str, Any]:
            job.log(f"Clone video: {title or source}")
            try:
                cl.init(source, folder, durations=cl.MODEL_DURATIONS[model], model=model, mode=mode,
                        backend=backend, log=job.log)
                if title:  # an uploaded file: keep its own name, not the temporary one
                    data = cl.load(folder)
                    data["title"], data["source"] = title, ""
                    cl.save(folder, data)
            except Exception:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            finally:
                if upload:
                    upload.unlink(missing_ok=True)
            job.log("✔ Xong. Kiểm tra nhân vật mới: tải ảnh nhân vật lên, hoặc bấm “Tạo nhân vật” từ mô tả (miễn phí).")
            return {"clone": kid}

        return jobs.start("clone_init", "Clone video: tải & chia đoạn", None, work).public()

    @app.post("/api/clones")
    def start_clone(body: CloneStartBody) -> dict[str, Any]:
        url = body.url.strip()
        if not va.is_url(url):
            raise HTTPException(400, "Hãy dán một link http(s) tới video.")
        model = clone_model(body.mode, body.model)
        kid = va.new_id(re.sub(r"^https?://(www\.)?", "", url).split("/")[0])
        return start_clone_job(url, clones_root / kid, kid, body.mode, model)

    @app.post("/api/clones/upload")
    async def start_clone_upload(file: UploadFile = File(...), mode: str = Form("regen"),
                                 model: str = Form("")) -> dict[str, Any]:
        """Clone a video file from this computer (instead of a link)."""
        name = Path(file.filename or "video.mp4").name
        ext = Path(name).suffix.lower()
        if ext not in va.VIDEO_EXTS:
            raise HTTPException(400, f"Chỉ nhận file video {', '.join(va.VIDEO_EXTS)}")
        model = clone_model(mode, model or None)
        _ai_backend_or_400(ai_mod.DEFAULT_AI_MODEL)  # fail before the upload is written
        kid = va.new_id(slugify(Path(name).stem)[:24] or "video")
        folder = clones_root / kid
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f"upload{ext}"
        try:
            with tmp.open("wb") as fh:
                while chunk := await file.read(1 << 20):
                    fh.write(chunk)
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        if not tmp.stat().st_size:
            shutil.rmtree(folder, ignore_errors=True)
            raise HTTPException(400, "File video rỗng.")
        return start_clone_job(str(tmp), folder, kid, mode, model, title=Path(name).stem, upload=tmp)

    @app.post("/api/clones/{kid}/cast/picture")
    async def clone_cast_picture(kid: str, name: str = Form(...), file: UploadFile = File(...)) -> dict[str, Any]:
        """Your own picture for one cast member: it becomes that person's reference (no Flow character needed)."""
        folder = kdir(kid)
        if clone_busy(kid):
            raise HTTPException(409, detail={"message": "Bản clone này đang chạy; chờ xong rồi sửa.", "reason": "job_running"})
        ext = Path(file.filename or "").suffix.lower()
        if ext not in IMAGE_EXT:
            raise HTTPException(400, f"Chỉ nhận ảnh {', '.join(sorted(IMAGE_EXT))}")
        data = cl.load(folder)
        c = next((x for x in data.get("cast") or [] if x.get("name") == name), None)
        if c is None:
            raise HTTPException(404, f"Không có nhân vật {name} (bấm Lưu trước nếu vừa thêm/đổi tên).")
        d = folder / "cast"
        d.mkdir(parents=True, exist_ok=True)
        dest = d / f"{slugify(name) or 'nhan-vat'}-upload{ext}"
        for old in d.glob(f"{dest.stem}.*"):
            old.unlink()
        with dest.open("wb") as fh:
            while chunk := await file.read(1 << 20):
                fh.write(chunk)
        rel = dest.relative_to(folder).as_posix()
        c.update(ref=rel, picture=rel, uploaded=True)
        cl.save(folder, data)
        return get_clone(kid)

    @app.delete("/api/clones/{kid}/cast/picture")
    def clone_cast_picture_delete(kid: str, name: str) -> dict[str, Any]:
        folder = kdir(kid)
        if clone_busy(kid):
            raise HTTPException(409, detail={"message": "Bản clone này đang chạy; chờ xong rồi sửa.", "reason": "job_running"})
        data = cl.load(folder)
        c = next((x for x in data.get("cast") or [] if x.get("name") == name), None)
        if c is None:
            raise HTTPException(404, f"Không có nhân vật {name}.")
        c["ref"] = ""
        c.pop("picture", None)
        c.pop("uploaded", None)
        cl.save(folder, data)
        return get_clone(kid)

    @app.get("/api/clones/{kid}")
    def get_clone(kid: str) -> dict[str, Any]:
        folder = kdir(kid)
        data = cl.load(folder)
        data["id"] = kid
        data["folder"] = str(folder)
        data["video_url"] = clone_url(kid, folder, data.get("file"))
        data["final_url"] = clone_url(kid, folder, "final.mp4")
        data["compare_url"] = clone_url(kid, folder, "compare.mp4")
        data["models"] = list(CLONE_MODELS.get(data.get("mode") or "edit", ()))
        for c in data.get("cast") or []:
            c["picture_url"] = clone_url(kid, folder, c.get("picture"))
        for x in data.get("segments") or []:
            x["thumb_url"] = clone_url(kid, folder, f"segments/{x['id']}.jpg")
            x["piece_url"] = clone_url(kid, folder, f"segments/{x['id']}.mp4")
            x["keyframe_url"] = clone_url(kid, folder, f"keyframes/{x['id']}.png")
            x["render_url"] = clone_url(kid, folder, x.get("render"))
            x["chained"] = data.get("mode") == "regen" and cl._previous(data, x) is not None
        return data

    @app.put("/api/clones/{kid}")
    def save_clone(kid: str, body: CloneSaveBody) -> dict[str, Any]:
        folder = kdir(kid)
        if clone_busy(kid):
            raise HTTPException(409, detail={"message": "Bản clone này đang chạy; chờ xong rồi sửa.", "reason": "job_running"})
        data = cl.load(folder)
        if body.cast is not None:
            old = {c.get("name"): c for c in data.get("cast") or []}
            cast = []
            for c in body.cast:
                name = str(c.get("name") or "").strip()
                if not name:
                    raise HTTPException(400, "Mỗi nhân vật cần một tên.")
                if any(x["name"] == name for x in cast):
                    raise HTTPException(400, f"Trùng tên nhân vật: {name}")
                prev = old.get(c.get("old_name") or name) or {}
                item = {**prev, **{k: str(c.get(k) or "").strip() for k in CAST_KEYS}}
                if prev and not prev.get("uploaded") and (item["new_look"] != prev.get("new_look")
                                                          or item["name"] != prev.get("name")):
                    item["ref"] = ""  # a new look needs a new Flow character
                    item.pop("picture", None)
                item.setdefault("ref", "")
                cast.append(item)
            data["cast"] = cast
        if body.extra is not None:
            data["extra"] = body.extra.strip()
        if body.segments is not None:
            by_id = {x["id"]: x for x in data.get("segments") or []}
            for upd in body.segments:
                seg = by_id.get(str(upd.get("id")))
                if not seg or not isinstance(upd.get("plan"), dict):
                    continue
                plan = dict(seg.get("plan") or {})
                new = upd["plan"]
                changed_still = any(str(new.get(k, plan.get(k)) or "") != str(plan.get(k) or "") for k in STILL_KEYS)
                for k in PLAN_KEYS:
                    if k in new:
                        plan[k] = str(new[k] or "").strip()
                if isinstance(new.get("beats"), list):
                    beats = []
                    for b in new["beats"]:
                        try:
                            beats.append({"start": float(b["start"]), "end": float(b["end"]),
                                          "action": str(b.get("action") or "").strip()})
                        except (KeyError, TypeError, ValueError):
                            raise HTTPException(400, f"{seg['id']}: nhịp hành động sai định dạng") from None
                    plan["beats"] = [b for b in beats if b["action"]]
                seg["plan"] = plan
                kf = folder / "keyframes" / f"{seg['id']}.png"
                if changed_still and seg.get("status") != "done" and not cl._previous(data, seg):
                    cl._archive(kf)  # the start frame no longer matches the description
        cl.save(folder, data)
        return get_clone(kid)

    def clone_job(kid: str, kind: str, title: str, fn: Callable[[Job, Path], dict[str, Any] | None]) -> dict[str, Any]:
        folder = kdir(kid)

        def work(job: Job) -> dict[str, Any]:
            try:
                res = fn(job, folder) or {}
            except cl.CloneError as exc:
                raise RuntimeError(str(exc)) from None
            return {"clone": kid, **res}

        return jobs.start(kind, title, "clone:" + kid, work).public()

    @app.post("/api/clones/{kid}/describe")
    def clone_describe(kid: str) -> dict[str, Any]:
        backend = _ai_backend_or_400(ai_mod.DEFAULT_AI_MODEL)

        def fn(job: Job, folder: Path) -> None:
            data = cl.load(folder)
            if data.get("mode") != "regen":
                raise cl.CloneError("chỉ chế độ “Tạo lại bằng AI” mới cần mô tả hành động")
            for seg in data["segments"]:
                if seg.get("plan"):
                    continue
                if job.stop_requested:
                    raise Stopped()
                job.log(f"{seg['id']} ({seg['start']:.1f}-{seg['end']:.1f}s): AI đang xem từng nửa giây…")
                seg["plan"] = cl.describe_segment(folder, data, seg, backend=backend)
                cl.save(folder, data)
            job.log("✔ Đã mô tả xong. Đọc lại, sửa chỗ cần đổi rồi bấm Render.")

        return clone_job(kid, "clone_describe", "Clone: mô tả hành động", fn)

    @app.post("/api/clones/{kid}/cast")
    def clone_cast(kid: str) -> dict[str, Any]:
        return clone_job(kid, "clone_cast", "Clone: tạo nhân vật Flow",
                         lambda job, folder: (cl.make_cast(folder, gflow(log=job.log), log=job.log), None)[1])

    @app.post("/api/clones/{kid}/run")
    def clone_run(kid: str, body: CloneRunBody) -> dict[str, Any]:
        data = cl.load(kdir(kid))
        if data.get("mode") != "regen" and not body.agree_rights:
            raise HTTPException(400, "Chế độ sửa video gốc cần xác nhận bạn có quyền dùng video này.")
        ids = [x["id"] for x in data["segments"]]
        only = [i for i in (body.only or ids) if i in ids]

        def fn(job: Job, folder: Path) -> dict[str, Any]:
            g = gflow(log=job.log)
            for sid in only:
                if job.stop_requested:
                    raise Stopped()
                d = cl.render(folder, g, only={sid}, agree_rights=body.agree_rights, log=job.log)
                seg = next(x for x in d["segments"] if x["id"] == sid)
                if seg.get("status") == "failed":
                    job.log(f"✘ {sid}: {(seg.get('note') or '')[:300]}")
            d = cl.load(folder)
            bad = [x["id"] for x in d["segments"] if x["id"] in only and x.get("status") != "done"]
            if bad:
                return {"error": "chưa xong: " + ", ".join(bad)}
            job.log("✔ Các đoạn đã render xong. Bấm “Ghép” để lồng âm thanh gốc.")
            return {}

        return clone_job(kid, "clone_run", "Clone: render", fn)

    @app.post("/api/clones/{kid}/redo")
    def clone_redo(kid: str, body: CloneRedoBody) -> dict[str, Any]:
        folder = kdir(kid)
        if clone_busy(kid):
            raise HTTPException(409, detail={"message": "Bản clone này đang chạy; chờ xong rồi làm lại.", "reason": "job_running"})
        try:
            cl.redo(folder, body.segment, keyframe=body.keyframe)
        except cl.CloneError as exc:
            raise HTTPException(400, str(exc)) from None
        return get_clone(kid)

    @app.post("/api/clones/{kid}/stitch")
    def clone_stitch(kid: str, body: CloneStitchBody) -> dict[str, Any]:
        def fn(job: Job, folder: Path) -> None:
            out = cl.stitch(folder, allow_missing=body.allow_missing, log=job.log)
            job.log("Đang làm bản so sánh gốc | clone…")
            cl.compare(folder, out)
            job.log("✔ Xong final.mp4 và compare.mp4.")

        return clone_job(kid, "clone_stitch", "Clone: ghép với âm thanh gốc", fn)

    @app.get("/api/clones/{kid}/file/{rel:path}")
    def clone_file(kid: str, rel: str):
        base = kdir(kid).resolve()
        p = (base / rel).resolve()
        if base not in p.parents or not p.is_file():
            raise HTTPException(404)
        return FileResponse(p)

    @app.delete("/api/clones/{kid}")
    def delete_clone(kid: str) -> dict[str, Any]:
        folder = kdir(kid)
        if clone_busy(kid):
            raise HTTPException(409, detail={"message": "Bản clone này đang chạy; chờ xong rồi xoá.", "reason": "job_running"})
        shutil.rmtree(folder)
        return {"ok": True}

    # ---- jobs ----

    @app.get("/api/jobs/current")
    def current_job() -> dict[str, Any] | None:
        return {**jobs.current.public(), "queue": jobs.queued()} if jobs.current else None

    @app.get("/api/jobs/{jid}")
    def job(jid: str, since: int = 0) -> dict[str, Any]:
        j = jobs.jobs.get(jid)
        if not j:
            raise HTTPException(404)
        return {**j.public(since), "queue": jobs.queued()}

    @app.post("/api/jobs/{jid}/stop")
    def stop(jid: str) -> dict[str, Any]:
        j = jobs.jobs.get(jid)
        if not j:
            raise HTTPException(404)
        if j.status == "queued" and jobs.cancel(jid):
            return j.public(len(j.lines))
        if j.status == "running":
            j.stop_requested = True
            j.log("⏸ Đã yêu cầu dừng. Nếu đang render một cảnh, sẽ dừng ngay sau khi cảnh đó xong (để không mất credit).")
            jobs.remember(j, None)  # stopped on purpose: not started again after a restart
        return j.public(len(j.lines))

    # Work out the project list once in the background while the window opens, so the first page is quick (F33).
    threading.Thread(target=lambda: _quietly(list_projects), daemon=True).start()
    saved = jobs.saved()
    if saved:
        threading.Thread(target=_restore_jobs, args=(app, saved), daemon=True).start()
    return app


def _quietly(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except Exception:  # noqa: BLE001 - only a warm-up
        pass


def _restore_jobs(app: FastAPI, saved: list[dict[str, Any]]) -> None:
    """Start again the jobs that were running or queued when the app was last quit, in the same order: the first
    runs, the others queue. Each step skips what is already made, so nothing finished is done twice."""
    from starlette.testclient import TestClient

    jobs: Jobs = app.state.jobs
    jobs.restoring = True
    started: list[Job] = []
    try:
        client = TestClient(app, base_url="http://127.0.0.1")
        for item in saved:
            try:
                r = client.post(item["path"], json=item.get("body"), headers={"x-token": app.state.token})
                if r.status_code < 300 and isinstance(r.json(), dict) and r.json().get("id") in jobs.jobs:
                    job = jobs.jobs[r.json()["id"]]
                    job.log("↻ Khôi phục sau khi app được mở lại: làm tiếp từ chỗ dở.")
                    started.append(job)
                else:
                    print(f"[hàng đợi] không khôi phục được “{item.get('title')}”: {r.status_code} {r.text[:200]}", flush=True)
            except Exception as exc:  # noqa: BLE001 - one bad item must not stop the others
                print(f"[hàng đợi] không khôi phục được “{item.get('title')}”: {exc}", flush=True)
    finally:
        with jobs.lock:
            jobs.restoring = False
            jobs._save()
    if started:
        print(f"[hàng đợi] đã khôi phục {len(started)} việc", flush=True)


def serve(workspace: Path, *, port: int = 8765, open_browser: bool = True) -> None:
    import uvicorn

    app = create_app(workspace, port=port)
    app.state.remote.activate()
    url = f"http://127.0.0.1:{port}/"
    print(f"Film Maker đang chạy: {url}\nThư mục dự án: {workspace.expanduser()}\nNhấn Ctrl+C để tắt.")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
