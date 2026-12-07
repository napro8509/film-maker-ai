"""Run a storyboard through gflow: project -> keyframes -> clips, resumable.

State lives in <out_dir>/state.json. A scene is marked "submitting" *before*
the paid video call starts, so if the run crashes we know a render may already
have been billed and we do not blindly resubmit it.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Any, Callable, Collection, Literal

from . import durations as dur
from . import flow_caps, manual_clip, model_meta, ref_caps
from . import progress as prog
from .gflow import EXIT_NOT_PORTED, Gflow, GflowError, is_muse, other_image_model
from .flow_ui import character_ref
from .storyboard import MAX_REFS, Character, Location, RefItem, Scene, Storyboard, file_sha  # noqa: F401
from .thumbnail import render_cover

DONE = "done"
SUBMITTING = "submitting"
FAILED = "failed"
MANUAL_CLIP_MIN_BYTES = manual_clip.MIN_BYTES  # a hand-downloaded clips/<id>.mp4 smaller than this is not adopted
# State of clips/<id>.mp4 for a scene left in "submitting" (see Pipeline.manual_clip_state).
ManualClip = Literal["ok", "unverified", "stale", "invalid", "unchecked"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


#: Keyframes edited one from the other at most this many times in a row: each edit adds noise (s02..s08 of a
#: Thai film went from 383 KB to 861 KB and looked painted) and keeps the first frame size for every scene.
MAX_KEYFRAME_CHAIN = 2

_UNSET: Any = object()


#: A first keyframe candidate with at least this Pre-QC score (and PASS) is taken without making the others (F8).
EARLY_PASS_SCORE = 8

#: The Flow chat page makes this many pictures per request: a keyframe made there is always scored out of them.
FLOW_CHAT_OUTPUTS = 4

#: Muse (free) would not make the video: its own "Failed to create" row, or a written refusal.
MUSE_REFUSED = re.compile(r"Muse \(giao diện chat\): Muse (báo không tạo được|không tạo) video")

#: A story may change someone's clothes (day one a street vendor, the next morning the chairman): the portrait
#: shows only one outfit, so the shot's own description must be able to override it (27/11/2026).
OUTFIT_CHANGE = " (if the description of this shot dresses {name} differently, use the clothes of the description)"

#: Flow's chat agent declining because the pictures sent with a video are over the model's limit.
REF_LIMIT = re.compile(r"maximum of \d+ (total )?(image )?references?|reference (count|images?)[^.]{0,40}(above|exceed)", re.I)
REF_UNSUPPORTED = re.compile(r"does(n't| not) support (character( entity)?|image|multiple) references?"
                             r"|does(n't| not) support multiple character( entit(y|ies))?"
                             r"|require audio references to be paired", re.I)


class State:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.data: dict[str, Any] = {"project_id": None, "scenes": {}}
        if path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))
            self.data.setdefault("scenes", {})

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)

    def scene(self, sid: str) -> dict[str, Any]:
        with self._lock:
            return self.data["scenes"].setdefault(sid, {})

    def update(self, sid: str, **fields: Any) -> None:
        with self._lock:
            self.scene(sid).update(fields, updated_at=_now())
            self.save()


@dataclass
class RunOptions:
    only: set[str] | None = None  # run only these scene ids
    force: set[str] = field(default_factory=set)  # regenerate even if done
    retry_unknown: bool = False  # resubmit scenes left in "submitting" by a crash
    max_retries: int = 2
    pause: tuple[float, float] = (8.0, 20.0)  # random pause between paid submissions
    # between free image generations (portraits, keyframes); None = a quarter of `pause`
    image_pause: tuple[float, float] | None = None
    fail_fast: bool = False
    keyframes_only: bool = False  # only make the (free) keyframe stills, no paid video
    force_keyframes: set[str] = field(default_factory=set)  # remake these keyframes even if they exist
    # ViMax pre-render QC gate: parallel keyframe candidates (1..4) + VLM scoring before paid video API
    keyframe_candidates: int = 1
    pre_qc_gate: bool = False
    strict_pre_qc: bool = False
    ai_kw: dict[str, Any] = field(default_factory=dict)
    should_stop: Callable[[], bool] = lambda: False  # checked between scenes (UI "stop" button)
    after_scene: Callable[[str], None] = lambda _sid: None  # a clip was rendered and saved (e.g. back it up)
    # checked right before each paid video submission; a returned reason means "do not send this scene"
    # (e.g. its model was retired, even if the run started before midnight of the retirement day)
    refuse: Callable[[Scene], str | None] = lambda _s: None
    # web: only resend "submitting" scenes whose id is here; None = CLI rules (force/retry_unknown)
    confirm: set[str] | None = None
    # a scene failed (its state is already saved): e.g. start rewriting a refused prompt in the background
    on_failed: Callable[[Scene, GflowError], None] = lambda _s, _e: None
    # scenes to send (again) in this same run, e.g. once their rewritten prompt is ready. Polled between scenes
    # with wait=False; with wait=True (nothing else left to send) it may block until one is ready, and [] means
    # there is nothing more to wait for.
    requeue: Callable[[bool], list[Scene]] = lambda _wait: []


@dataclass
class RunReport:
    done: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    aborted: str | None = None
    stopped: bool = False

    @property
    def ok(self) -> bool:
        return not self.failed and not self.aborted


class Pipeline:
    def __init__(self, sb: Storyboard, out_dir: Path, gflow: Gflow, log: Callable[[str], None] = print,
                 sleep: Callable[[float], None] = time.sleep, progress: prog.Emit | None = None):
        self.sb = sb
        # Absolute: state.json stores clip/keyframe paths under it, and a relative --out would make them relative
        # to wherever the CLI ran (the app, running elsewhere, then sees the clips as missing: "changed").
        self.out = Path(out_dir).resolve()
        self.g = gflow
        self.log = log
        self.sleep = sleep
        if sleep is not time.sleep:  # a test's / caller's clock also spaces Muse requests (Gflow.muse_video)
            self.g.sleep = sleep
        # Per-item progress for the web UI (keys char:<name>, kf:<sid>, vid:<sid>); a no-op without `progress`.
        self.rep = prog.Reporter(progress)
        if progress is not None:
            self.g.on_event = self.rep.gflow_event
        self.state = State(out_dir / "state.json")
        if not gflow.dry_run:
            # What this account cannot do through gflow was found out in an earlier project: skip the failing try.
            for k, v in flow_caps.load(gflow.binary, gflow.profile).items():
                self.state.data.setdefault(k, v)
        self._flow_media: dict[str, dict[str, str]] = {}  # project -> {sha256 of file: media id}
        self._no_media_refs: set[str] = set()  # projects where Flow refused media-id references (send files)
        self._dry_kf: set[str] = set()  # dry-run: keyframes this run "made" already (so the next scene can chain)
        self._no_flow_chars = False  # the Flow Characters page failed this run: portraits go back to plain t2i
        self._ui_browser_lock = getattr(gflow, "ui_lock", None) or threading.RLock()  # serializes persistent browser profile calls (flow_ui / muse_ui)

    def _sha(self, path: Path) -> str | None:
        try:
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            return None

    def flow_refs(self, refs: list[tuple[str, Path]], project: str) -> list[Path | str]:
        """Reference images for i2i: the media id when the same picture is already in the Flow project
        (e.g. a character portrait made there), so Flow reuses it instead of getting a duplicate upload."""
        if project not in self._flow_media:
            known: dict[str, str] = {}
            # Prefer the image Flow generated (has a prompt) over a later re-upload of the same file.
            rows = sorted(self.g.catalog_images(project), key=lambda r: not r.get("prompt"))
            for row in rows:
                sha = self._sha(Path(row["local_path"]))
                if sha:
                    known.setdefault(sha, row["media_id"])
            self._flow_media[project] = known
        known = self._flow_media[project]
        out: list[Path | str] = []
        for name, p in refs:
            mid = known.get(self._sha(p) or "")
            if mid:
                self.log(f"  {name}: dùng lại ảnh đã có trên Flow ({mid[:8]}…), không tải lên lại")
            out.append(mid or p)
        return out

    def _has_flow_char_ref(self, refs: list[tuple[str, Path]], project: str) -> bool:
        """True when any of these references is a character made on Flow's Characters page (attached by name
        on the chat composer, not uploaded as a file)."""
        return any(self.flow_character(name, project, p) for name, p in refs)

    def _prefer_ui(self, refs: list[tuple[str, Path]], project: str, cap: int) -> bool:
        """Drive the Flow chat page instead of the gflow CLI for these references: when a character is a Flow
        character (attached by name), or there are more references than the CLI model accepts (it rejects the
        extra ones with exit 2). Only matters when the chat driver is available."""
        return bool(self.g.ui_available() and (len(refs) > cap or self._has_flow_char_ref(refs, project)))

    def _cap_cli_refs(self, items: list, refs: list[tuple[str, Path]], cap: int, what: str) -> list:
        """Trim `items` (parallel to `refs`) to the model's `--ref` cap so the gflow CLI does not crash with
        exit 2, logging which characters were dropped. Reached only when the chat page is unavailable (there,
        references are attached by name with no cap)."""
        if cap is None or len(items) <= cap:
            return items
        dropped = ", ".join(n for n, _ in refs[cap:])
        self.log(f"  ⚠ {what}: gflow chỉ nhận {cap} ảnh tham chiếu nên chỉ gửi {cap}/{len(refs)} ảnh "
                 f"(bỏ: {dropped}). Bật giao diện chat của Flow để gắn mọi nhân vật không giới hạn.")
        return items[:cap]

    def _image_with_refs(self, what: str, prompt: str, refs: list[tuple[str, Path]], project: str,
                         kw: dict, opts: RunOptions, *, log_line: str | None = None,
                         kinds: list[str] | None = None) -> Path | None:
        """i2i with the characters' pictures; None when Flow can't do it here (the caller makes a text-only image).

        When a scene's characters are Flow characters, or there are more references than the image model's
        `--ref` cap, and the Flow chat driver is available, the keyframe is made on the Flow chat composer
        (flow_ui i2i): the Flow characters are attached by name and there is no 3-image cap.

        Otherwise the migrated Flow frontend (flow.google.com) is used: it refuses some media ids as references
        (exit 36, gflow #639) but takes local files, so on that error the request is sent again with the files.
        On the agent-only composer gflow refuses i2i altogether (#799): then the Flow chat page is driven
        (flow_ui i2i), and the project remembers it so the next images go there straight away.

        `log_line` None logs the usual "ảnh tham chiếu nhân vật" line; "" logs nothing (the caller already did)."""
        if log_line is None:
            self.log(f"  ảnh tham chiếu nhân vật: {', '.join(n for n, _ in refs)}")
        elif log_line:
            self.log(log_line)
        kinds = kinds or ["character"] * len(refs)
        if self.sb.rule("image", "setting_last") and any(k != "character" for k in kinds):
            # Gemini image models take the aspect ratio of the LAST input image: the setting (location picture or
            # previous keyframe, made in the film's aspect) goes last, after the character portraits.
            pairs = [x for x in zip(refs, kinds) if x[1] == "character"] + [x for x in zip(refs, kinds)
                                                                            if x[1] != "character"]
            refs, kinds = [r for r, _ in pairs], [k for _, k in pairs]
        files = [p for _, p in refs]
        # Say what each picture is (Nano Banana follows labelled references better); not part of any fingerprint.
        # A character keeps its face; a location/previous-keyframe reference is the setting to match, not a face.
        order = ["first", "second", "third", "fourth"]
        numbered = self.sb.rule("image", "numbered_refs")

        def _slot(i: int, name: str) -> str:
            if numbered:  # Google's Nano Banana guide: number the images and lock identity to the number
                n = i + 1
                if i < len(kinds) and kinds[i] == "location":
                    return f"Image {n} is the scene's location ({name}): place the scene there, keeping its layout and lighting"
                if i < len(kinds) and kinds[i] == "keyframe":
                    return (f"Image {n} is the previous shot ({name}): continue from it, keeping the same setting, "
                            "lighting and the characters' look")
                return (f"Image {n} is {name}: keep {name}'s facial features, hairstyle and outfit exactly the same "
                        f"as Image {n}{OUTFIT_CHANGE.format(name=name)}")
            pos = order[i] if i < len(order) else f"{i + 1}th"
            if i < len(kinds) and kinds[i] == "location":
                return f"the {pos} is {name}, the scene's location/background (keep this setting)"
            if i < len(kinds) and kinds[i] == "keyframe":
                return (f"the {pos} is {name}, the previous shot (continue from it, keeping the same setting, "
                        "lighting and the characters' look)")
            return f"the {pos} is {name} (keep {name}'s face, hair and clothes exactly{OUTFIT_CHANGE.format(name=name)})"

        ui_prompt = "Reference images: " + "; ".join(_slot(i, n) for i, (n, _) in enumerate(refs)) + ". " + prompt
        if is_muse(kw.get("model")):  # Muse takes the local pictures as they are, with the labelled prompt
            def _muse_call() -> Path:
                with self._ui_browser_lock:
                    return self.g.muse_image(self.sb.for_flow(ui_prompt), files, out=kw["out"], aspect=kw["aspect"])

            return self._with_retries(what, _muse_call, opts.max_retries)
        # gflow's own i2i keeps the plain prompt (golden argv); the Flow chat page gets the labels
        cap = ref_caps.image_cap(kw.get("model"))
        if (self.state.data.get("i2i_ui") or self._prefer_ui(refs, project, cap)) and self.g.ui_available():
            return self._image_via_ui(what, ui_prompt, self.ui_refs(refs, project), kw)
        cli_kw = {k: v for k, v in kw.items() if k != "also"}  # gflow's own i2i: one picture per request
        ref_args = files if project in self._no_media_refs else self.flow_refs(refs, project)
        ref_args = self._cap_cli_refs(ref_args, refs, cap, "ảnh")
        files = files[:cap] if cap is not None else files
        while True:
            try:
                return self._with_retries(what, lambda: self.g.image_to_image(self.sb.for_flow(prompt), ref_args, **cli_kw),
                                          opts.max_retries)
            except GflowError as exc:
                if exc.fatal and exc.exit_code != EXIT_NOT_PORTED:
                    raise
                if exc.exit_code == EXIT_NOT_PORTED and ref_args != files:
                    self.log("  Flow chưa nhận ảnh tham chiếu theo mã ảnh trên Flow; gửi lại bằng file ảnh nhân vật")
                    self._no_media_refs.add(project)
                    ref_args = files
                    continue
                if exc.exit_code == EXIT_NOT_PORTED and self.g.ui_available():
                    self.log("  gflow chưa tạo được ảnh theo ảnh nhân vật trên giao diện Flow mới; "
                             "chuyển sang tạo qua giao diện chat của Flow (miễn phí).")
                    self.state.data["i2i_ui"] = True
                    self.state.save()
                    self._remember(i2i_ui=True)
                    return self._image_via_ui(what, ui_prompt, self.ui_refs(refs, project), kw)
                self.log(f"  ! Không tạo được ảnh theo ảnh nhân vật ({exc}). Tạo ảnh chỉ từ mô tả chữ.")
                return None

    def flow_character(self, name: str, project: str, image: Path | None = None) -> dict[str, Any] | None:
        """The Flow character made for `name` in `project` (state.json "flow_characters"), or None. With `image`,
        only while that file is still the picture the character was made with (a replaced picture means the
        storyboard no longer matches the Flow character)."""
        fc = (self.state.data.get("flow_characters") or {}).get(name.strip())
        if not fc or fc.get("project") != project or not fc.get("flow_name"):
            return None
        if image is not None and (not fc.get("sha") or fc["sha"] != self._sha(image)):
            return None
        return fc

    def ui_refs(self, refs: list[tuple[str, Path]], project: str) -> list[Path | str]:
        """References for the Flow chat page: a character made on Flow's Characters page is attached by its
        name (Flow keeps its face itself); anything else goes as a picture file (the page picks it from the project's
        uploads by name, and uploads it only the first time)."""
        out: list[Path | str] = []
        if is_muse(self.sb.model):  # the video goes to Muse, which takes local pictures only (no Flow names)
            return [p for _, p in refs]
        for name, p in refs:
            fc = self.flow_character(name, project, p)
            if fc:
                self.log(f"  {name}: dùng nhân vật Flow “{fc['flow_name']}” (không tải ảnh lên lại)")
                out.append(character_ref(fc["flow_name"]))
            else:
                out.append(p)
        return out

    def _chat_batch(self, refs: list[tuple[str, Path]], project: str, model: str) -> bool:
        """True when a keyframe with these references is made on the Flow chat page, where one request returns
        FLOW_CHAT_OUTPUTS pictures (gflow's own commands and Muse make one picture per request)."""
        if is_muse(model) or self.g.dry_run or not self.g.ui_available():
            return False
        if not refs:
            return bool(getattr(self.g, "t2i_via_chat", False))
        return bool(self.state.data.get("i2i_ui") or self._prefer_ui(refs, project, ref_caps.image_cap(model)))

    def _image_via_ui(self, what: str, prompt: str, files: list[Path | str], kw: dict) -> Path | None:
        self.log(f"  → {what} qua giao diện chat của Flow")
        try:
            with self._ui_browser_lock:
                return self.g.ui_image_to_image(self.sb.for_flow(prompt), files, **kw)
        except GflowError as exc:
            self.log(f"  ! Không tạo được ảnh theo ảnh nhân vật qua giao diện chat ({exc}). Tạo ảnh chỉ từ mô tả chữ.")
            return None

    def _remember(self, **flags: Any) -> None:
        if not self.g.dry_run:
            flow_caps.remember(self.g.binary, self.g.profile, **flags)

    def _image_pause(self, opts: RunOptions) -> float:
        lo, hi = opts.image_pause or (opts.pause[0] / 4, opts.pause[1] / 4)
        return random.uniform(lo, hi)

    # --- helpers -----------------------------------------------------------

    def clip_path(self, s: Scene) -> Path:
        return self.out / "clips" / f"{s.id}.mp4"

    def keyframe_path(self, s: Scene) -> Path:
        return self.out / "keyframes" / f"{s.id}.png"

    def is_done(self, s: Scene) -> bool:
        st = self.state.scene(s.id)
        return (
            st.get("status") == DONE
            and st.get("fingerprint") == self.sb.scene_fingerprint(s)
            and Path(st.get("video", "")).is_file()
        )

    @property
    def i2v_unsupported(self) -> bool:
        return bool(self.state.data.get("i2v_unsupported"))

    def has_keyframe(self, s: Scene) -> bool:
        st = self.state.scene(s.id)
        return (
            st.get("keyframe_prompt") == self.sb.stored_image_prompt(s)
            and (st.get("keyframe_refs") or []) == self.sb.refs_signature(s)
            and self.keyframe_path(s).is_file()
        )

    # --- continuity (start a keyframe from the previous scene's keyframe) -------------------------------

    def continuity_check(self, s: Scene, planned: Collection[str] = ()) -> tuple[Scene | None, str]:
        """(previous scene whose keyframe the keyframe of `s` starts from, or None; why not, in Vietnamese).
        The reason is "" when `s` is not a keyframe scene with a location. `planned` = scenes whose keyframe this
        (dry) run makes before `s`. The previous scene is the one right before `s` in the storyboard (not --only)."""
        loc = self.sb.scene_location(s)
        if s.mode != "keyframe" or loc is None:
            return None, ""
        if self.sb.continuity is False:
            return None, "phim tắt nối"
        if s.continue_previous is False:
            return None, "cảnh này tắt nối"
        idx = next((i for i, x in enumerate(self.sb.scenes) if x.id == s.id), 0)
        if idx == 0:
            return None, "cảnh đầu"
        prev = self.sb.scenes[idx - 1]
        if prev.mode != "keyframe":
            return None, "cảnh trước không phải keyframe"
        if self.sb.scene_location(prev) is not loc:
            return None, "cảnh trước khác bối cảnh"
        if not (prev.id in planned or self.has_keyframe(prev)):
            return None, f"chưa có keyframe {prev.id} mới nhất"
        if self.chain_depth(prev, planned) >= MAX_KEYFRAME_CHAIN:
            return None, (f"đã nối {MAX_KEYFRAME_CHAIN} cảnh liền (sửa nối tiếp mãi làm ảnh nhiễu dần và khóa cỡ "
                          "khung); tạo lại từ ảnh nhân vật + bối cảnh")
        return prev, ""

    def chain_depth(self, s: Scene, planned: Collection[str] = ()) -> int:
        """How many keyframes in a row the keyframe of `s` was edited from (0 = made from the reference pictures)."""
        depth, cur = 0, s
        while depth <= len(self.sb.scenes):
            src, _ = self.continuity_check(cur, planned)
            if src is None:
                return depth
            depth, cur = depth + 1, src
        return depth

    def continuity_source(self, s: Scene) -> Scene | None:
        return self.continuity_check(s)[0]

    def keyframe_ref_items(self, s: Scene, planned: Collection[str] = ()) -> tuple[list[RefItem], Scene | None, str]:
        """(reference images of the keyframe of `s` in sending order, chained previous scene or None, reason)."""
        src, why = self.continuity_check(s, planned)
        prev = (src.id, self.keyframe_path(src)) if src is not None else None
        return self.sb.scene_ref_items(s, prev=prev), src, why

    def continuity_outdated(self, s: Scene, src: Scene | None = _UNSET) -> bool:
        """The keyframe of `s` could start from a newer keyframe of the previous scene than the one it used
        (or used none). `src` = `continuity_source(s)` when already known. A soft hint: never changes the status."""
        if not self.has_keyframe(s):
            return False
        if src is _UNSET:
            src = self.continuity_source(s)
        if src is None:
            return False
        st = self.state.scene(s.id)
        return st.get("keyframe_from") != src.id or st.get("keyframe_from_sha") != file_sha(self.keyframe_path(src))

    def _log_refs(self, s: Scene, items: list[RefItem]) -> None:
        """The reference images of a scene with a location (scenes without one keep the old log line)."""
        if self.sb.scene_location(s) is None:
            return
        if items:
            self.log(f"  ảnh tham chiếu: {', '.join(it.label for it in items)}")

    def scene_status(self, s: Scene) -> str:
        """done | changed | interrupted | failed | todo"""
        st = self.state.scene(s.id)
        if self.is_done(s):
            return "done"
        if st.get("status") == DONE:
            return "changed"
        return {SUBMITTING: "interrupted", FAILED: "failed"}.get(st.get("status"), "todo")

    def is_legacy_interrupted(self, s: Scene) -> bool:
        """Left in "submitting" by an older version (no usable `submitted_at`): the app cannot tell whether
        clips/<id>.mp4 is the new clip or an old one. The only definition of this case."""
        st = self.state.scene(s.id)
        return st.get("status") == SUBMITTING and manual_clip.parse_stamp(st.get("submitted_at")) is None

    def manual_clip_state(self, s: Scene) -> ManualClip | None:
        """None (not "submitting", or no clips/<id>.mp4) | unchecked (no ffprobe) | invalid (cannot be read
        in full) | unverified (legacy interrupted scene) | stale (older than the submission) | ok (will be
        adopted). In this order of priority. No state is written."""
        if self.state.scene(s.id).get("status") != SUBMITTING:
            return None
        clip = self.clip_path(s)
        verdict = manual_clip.check_file(clip)
        if verdict == "missing":
            return None
        if verdict in ("unchecked", "invalid"):
            return verdict
        if self.is_legacy_interrupted(s):
            return "unverified"
        sent = manual_clip.parse_stamp(self.state.scene(s.id).get("submitted_at"))
        try:
            mtime = clip.stat().st_mtime
        except OSError:
            return None
        return "stale" if mtime < sent else "ok"

    def has_manual_clip(self, s: Scene) -> bool:
        """The scene is "submitting" and clips/<id>.mp4 is a complete clip saved after the submission,
        i.e. it will be adopted (no state is written)."""
        return self.manual_clip_state(s) == "ok"

    def scene_group(self, s: Scene) -> Literal["done", "interrupted", "todo"]:
        """done (has a valid clip) | interrupted (left in "submitting") | todo (todo/failed/changed)"""
        if self.is_done(s):
            return "done"
        if self.state.scene(s.id).get("status") == SUBMITTING:
            return "interrupted"
        return "todo"

    def _plan_kind(self, s: Scene, force: Collection[str], retry_unknown: bool, confirm: Collection[str] | None,
                   *, allow_adopt: bool = True) -> str:
        """done | adopt | blocked | send for one scene (the rule of `video_plan`). No side effects."""
        if self.state.scene(s.id).get("status") != SUBMITTING:
            return "done" if (s.id not in force and self.is_done(s)) else "send"
        mc = self.manual_clip_state(s)
        if allow_adopt and mc == "ok":
            return "adopt"  # even when forced: it is almost surely the clip already paid for
        if confirm is not None:  # web: only what the user ticked, whatever force/retry_unknown say
            return "send" if s.id in confirm else "blocked"
        if s.id in force:
            return "send"
        # --retry-unknown never resends a legacy interrupted scene that has a clip (use --adopt/--force).
        # Without ffprobe that clip is "unchecked", not "unverified", so it IS resent (as with no clip, AC8).
        if retry_unknown and mc != "unverified":
            return "send"
        return "blocked"

    def video_plan(self, only: Collection[str] | None, force: Collection[str],
                   retry_unknown: bool, confirm: Collection[str] | None = None) -> list[tuple[Scene, str]]:
        """What a video run would do with each scene: done | adopt | blocked | send. No side effects.

        `only` None or empty means every scene. `confirm` not None (web) means a "submitting" scene is sent
        only when its id is in it. Same rules, in the same order, as `run`."""
        plan: list[tuple[Scene, str]] = []
        for s in self.sb.scenes:
            if only and s.id not in only:
                continue
            plan.append((s, self._plan_kind(s, force, retry_unknown, confirm)))
        return plan

    def _muse_only(self, scenes: list[Scene]) -> bool:
        """Every scene renders on Muse from a picture on disk or from text alone: Flow is not used at all."""
        if scenes and self.flow_free():
            return True
        return bool(scenes) and all(
            is_muse(s.model or self.sb.model) and s.mode in ("i2v", "t2v") and not self.sb.scene_refs(s)
            for s in scenes)

    def flow_free(self) -> bool:
        """Pictures and every scene's video are made on Muse: nothing of this film goes to Flow."""
        return is_muse(self.sb.image_model) and all(is_muse(s.model or self.sb.model) for s in self.sb.scenes)

    def ensure_project(self, *, for_flow: bool = False) -> str:
        """The film's Flow project. `for_flow`: one is needed even in a film made on Muse only (a picture Muse
        could not make goes to Flow)."""
        pid = self.sb.project_id or self.state.data.get("project_id")
        if pid:
            return pid
        if self.flow_free() and not for_flow:
            return ""  # no Flow project is ever needed
        self.log(f"Tạo project Flow mới: {self.sb.title}")
        pid = self.g.create_project(self.sb.title)
        if not self.g.dry_run:
            self.state.data["project_id"] = pid
            self.state.save()
        return pid

    def _with_retries(self, what: str, fn: Callable[[], Any], max_retries: int) -> Any:
        attempt = 0
        while True:
            try:
                return fn()
            except GflowError as exc:
                if exc.fatal or not exc.retryable or attempt >= max_retries:
                    raise
                attempt += 1
                wait = 30 * attempt + random.uniform(0, 15)
                self.log(f"  ! {what} lỗi tạm thời (exit {exc.exit_code}); thử lại lần {attempt}/{max_retries} sau {wait:.0f}s")
                self.rep.retry_wait(attempt + 1)  # the active item waits again (no-op for e.g. the cover image)
                self.sleep(wait)

    # --- main --------------------------------------------------------------

    def run(self, opts: RunOptions) -> RunReport:
        report = RunReport()
        (self.out / "clips").mkdir(parents=True, exist_ok=True)
        (self.out / "keyframes").mkdir(parents=True, exist_ok=True)

        scenes = [s for s in self.sb.scenes if not opts.only or s.id in opts.only]
        # Once per run (dry-run too), only when there is a hand-downloaded clip that cannot be checked.
        if not manual_clip.ffprobe_available() and any(
                self.state.scene(s.id).get("status") == SUBMITTING and self.clip_path(s).is_file() for s in scenes):
            self.log("⚠ không có ffprobe nên không kiểm được clip tải tay; cài ffmpeg (brew install ffmpeg) "
                     "để app tự nhận clip")
        if opts.keyframes_only:
            return self._run_keyframes(scenes, opts, report)
        todo = []
        resend: set[str] = set()  # "submitting" scenes that will be sent again (may be billed twice)
        for s, kind in self.video_plan(opts.only, opts.force, opts.retry_unknown, opts.confirm):
            if kind == "done":
                report.skipped.append(s.id)
                continue
            if kind == "adopt":
                if self._adopt_manual_clip(s):
                    report.skipped.append(s.id)
                    continue
                # the file vanished or broke between the two checks: decide as if there were no clip
                # (web: only a confirmed scene is sent)
                kind = self._plan_kind(s, opts.force, opts.retry_unknown, opts.confirm, allow_adopt=False)
            if kind == "blocked":
                msg = self._blocked_message(s, opts)
                self.log(f"[{s.id}] BỎ QUA: {msg}")
                report.failed[s.id] = msg
                continue
            if self.state.scene(s.id).get("status") == SUBMITTING:
                resend.add(s.id)
            todo.append(s)

        if report.skipped:
            self.log(f"Đã xong từ trước (bỏ qua): {', '.join(report.skipped)}")
        if not todo:
            todo = self._take_requeued(opts, wait=True)  # e.g. only scenes whose prompt is being rewritten
        if not todo:
            self.log("Không còn cảnh nào cần tạo.")
            return report

        for s in todo:
            self.rep.queued(f"vid:{s.id}")
        if self._muse_only(todo):
            # Nothing goes to Flow (no keyframe, no character to attach there): no Flow project needed.
            project = self.sb.project_id or self.state.data.get("project_id") or ""
            self.log("Tất cả cảnh dùng Muse (muse.ai): không cần project Flow.")
            try:
                return self._send_scenes(todo, resend, project, opts, report)
            finally:
                self.rep.settle()
        try:
            project = self.ensure_project()
        except GflowError as exc:
            self.rep.drop_queued()
            report.aborted = str(exc)
            return report
        self.log(f"Project: {project}")
        try:
            return self._send_scenes(todo, resend, project, opts, report)
        finally:
            self.rep.settle()

    def _send_scenes(self, todo: list[Scene], resend: set[str], project: str, opts: RunOptions,
                     report: RunReport) -> RunReport:
        sent = False  # pause only between real submissions, not after a scene `refuse` skipped
        queue = deque(todo)
        while True:
            # a scene whose new prompt is ready goes first: back to it right away, the rest follow
            ready = self._take_requeued(opts, wait=not queue and not opts.should_stop())
            queue.extendleft(reversed(ready))
            if not queue:
                break
            s = queue.popleft()
            if not project and not self._muse_only([s]):
                try:
                    project = self.ensure_project()
                except GflowError as exc:
                    self.rep.drop_queued()
                    report.aborted = str(exc)
                    break
            if opts.should_stop():
                self.rep.drop_queued()
                report.stopped = True
                self.log("Đã dừng theo yêu cầu (các cảnh đã xong vẫn được giữ).")
                break
            # Muse spaces its own video requests (Gflow.muse_video: from the previous send, with a backoff after a
            # failure), so this scene's keyframe is made meanwhile instead of after a fixed ~55 s nap.
            if sent and not self.g.dry_run and not is_muse(s.model or self.sb.model):
                pause = random.uniform(*opts.pause)
                self.log(f"  (nghỉ {pause:.0f}s giữa các lần gửi)")
                self.sleep(pause)
            # Checked after the pause, which may cross midnight. Not re-checked inside _render_scene
            # (keyframe, retries, i2v->t2v fallback): a long scene can still cross it; the next run is blocked.
            reason = opts.refuse(s)
            if reason:
                self.rep.drop(f"vid:{s.id}")
                report.failed[s.id] = reason
                self.log(f"[{s.id}] KHÔNG GỬI: {reason}")
                continue
            sent = True
            if s.id in resend and not self.g.dry_run:
                self.log(f"[{s.id}] có thể đã bị trừ credit ở lần trước, đang gửi lại")
            self.log(f"[{s.id}] {s.mode}: {s.prompt[:80]}")
            started = manual_clip.stamp_now()
            self.rep.submitting(f"vid:{s.id}")
            try:
                with self.rep.active(f"vid:{s.id}"):
                    video = self._render_scene(s, project, opts)
            except GflowError as exc:
                self.rep.failed(f"vid:{s.id}")
                if not self.g.dry_run:
                    # A request Flow may have billed stays "submitting" so it is not resent blindly.
                    if exc.spent:
                        fields: dict[str, Any] = dict(status=SUBMITTING, error=str(exc), exit_code=exc.exit_code)
                        # Billed before the video call (e.g. keyframe): `submitted_at` must still belong to
                        # this attempt, never to an older one, so an old clips/<id>.mp4 is not adopted later.
                        prev = manual_clip.parse_stamp(self.state.scene(s.id).get("submitted_at"))
                        if prev is None or prev < manual_clip.parse_stamp(started):
                            fields["submitted_at"] = started
                        self.state.update(s.id, **fields)
                    else:
                        self.state.update(s.id, status=FAILED, error=str(exc), exit_code=exc.exit_code,
                                          submitted_at=None)
                report.failed[s.id] = str(exc)
                self.log(f"[{s.id}] LỖI: {exc}")
                if not exc.fatal and not opts.fail_fast:
                    opts.on_failed(s, exc)
                if exc.fatal:
                    self.rep.drop_queued()
                    report.aborted = f"dừng toàn bộ vì lỗi nghiêm trọng ở {s.id} (exit {exc.exit_code})"
                    break
                if opts.fail_fast:
                    self.rep.drop_queued()
                    report.aborted = f"--fail-fast: dừng ở {s.id}"
                    break
                continue
            report.failed.pop(s.id, None)  # sent again in this run (new prompt) and made it
            report.done.append(s.id)
            self.log(f"[{s.id}] {'(dry-run) sẽ lưu' if self.g.dry_run else 'OK'} -> {video}")
            self.rep.done(f"vid:{s.id}")  # before after_scene: a slow backup must not keep the overlay
            if not self.g.dry_run:
                opts.after_scene(s.id)
        return report

    def _take_requeued(self, opts: RunOptions, *, wait: bool) -> list[Scene]:
        """Scenes `opts.requeue` hands back (their storyboard entry changed, e.g. a softened prompt): they replace
        the old version in `self.sb`, so the stale keyframe is remade and the new prompt is sent."""
        out: list[Scene] = []
        for s in opts.requeue(wait) or []:
            idx = next((i for i, x in enumerate(self.sb.scenes) if x.id == s.id), None)
            if idx is None:
                continue
            self.sb.scenes[idx] = s
            self.rep.queued(f"vid:{s.id}")
            self.log(f"[{s.id}] quay lại tạo video cảnh này")
            out.append(s)
        return out

    def _keyframe(self, s: Scene, project: str, opts: RunOptions, *, remake: bool) -> Path:
        kf = self.keyframe_path(s)
        if self.has_keyframe(s) and not remake:
            self.log(f"  dùng lại keyframe {kf}")
            return kf
        key = f"kf:{s.id}"
        self.rep.submitting(key)
        try:
            with self.rep.active(key):
                kf = self._make_keyframe(s, project, opts)
        except GflowError:
            self.rep.failed(key)
            raise
        self.rep.done(key)
        return kf

    def _effective_candidates(self, opts: RunOptions) -> int:
        n = opts.keyframe_candidates if opts.keyframe_candidates > 1 else (self.sb.keyframe_candidates or 1)
        return 1 if self.g.dry_run else max(1, min(4, int(n)))

    def candidate_dir(self) -> Path:
        return self.out / "keyframes" / "candidates"

    def select_keyframe_candidate(self, s: Scene, index: int) -> Path:
        """Promote candidate `index` (1-based, from `qc_keyframes.json`) to `<out>/keyframes/<sid>.png`."""
        from . import qc

        if index < 1:
            raise ValueError("chỉ số ứng viên keyframe phải >= 1")
        kf = self.keyframe_path(s)
        rec = qc.load_keyframe_qc(self.out).get(s.id) or {}
        cands = rec.get("candidates") or []
        chosen_row = next((c for c in cands if int(c.get("index") or 0) == index), None)
        cand_file = (self.candidate_dir() / str(chosen_row["file"])) if chosen_row and chosen_row.get("file") else (
            self.candidate_dir() / f"{s.id}_c{index}.png")
        if not cand_file.is_file():
            raise FileNotFoundError(f"không tìm thấy ảnh ứng viên #{index} ({cand_file.name})")
        kf.parent.mkdir(parents=True, exist_ok=True)
        kf.write_bytes(cand_file.read_bytes())
        if rec:
            rec = dict(rec, best_index=index, best_path=str(cand_file))
            if chosen_row:
                rec["verdict"] = chosen_row.get("verdict", rec.get("verdict"))
                rec["score"] = chosen_row.get("score", rec.get("score"))
                rec["issues"] = chosen_row.get("issues", rec.get("issues") or [])
            rec["sig"] = qc.clip_sig(kf)
            qc.save_keyframe_qc(self.out, s.id, rec)
        self.state.update(s.id, keyframe=str(kf), keyframe_prompt=self.sb.stored_image_prompt(s),
                          keyframe_refs=self.sb.refs_signature(s))
        return kf

    def _generate_one_keyframe(self, sent: str, dest: Path, refs: list[tuple[str, Path]], kinds: list[str],
                               project: str, opts: RunOptions, *, src: Scene | None, loc: Location | None,
                               quiet_refs: bool = False, model: str | None = None,
                               also: list[Path] | None = None) -> tuple[Path, bool]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        kw = dict(out=dest, aspect=self.sb.aspect, model=model or self.sb.image_model, project=project)
        if also:  # more pictures from the same request (Flow chat page only, see `_chat_batch`)
            kw["also"] = also
        img = None
        if refs:
            log_line = "" if (quiet_refs or loc is not None) else None
            img = self._image_with_refs("tạo keyframe theo ảnh nhân vật", sent, refs, project, kw, opts,
                                        log_line=log_line, kinds=kinds)
        chained = src is not None and img is not None
        if img is None:
            def _t2i_call() -> Path:
                if is_muse(kw.get("model")):
                    with self._ui_browser_lock:
                        return self.g.text_to_image(sent, **kw)
                return self.g.text_to_image(sent, **kw)

            img = self._with_retries("tạo keyframe", _t2i_call, opts.max_retries)
        p = Path(img)
        if not self.g.dry_run and p != dest and p.is_file():
            dest.write_bytes(p.read_bytes())
            p = dest
        return p, chained

    def _generate_candidates_parallel(self, sent: str, paths: list[Path], refs: list[tuple[str, Path]],
                                      kinds: list[str], project: str, opts: RunOptions, *, src: Scene | None,
                                      loc: Location | None, model: str | None = None) -> tuple[list[Path], bool]:
        """Generate `len(paths)` candidate keyframes: in one request on the Flow chat page, else in parallel
        (ViMax style). Pre-warms `flow_refs` once."""
        if len(paths) > 1 and self._chat_batch(refs, project, model or self.sb.image_model):
            first, chained = self._generate_one_keyframe(sent, paths[0], refs, kinds, project, opts, src=src,
                                                         loc=loc, model=model, also=paths[1:])
            return [p for p in (first, *paths[1:]) if p.is_file()] or [first], chained
        if refs and not is_muse(model or self.sb.image_model) and project and project not in self._no_media_refs:
            try:
                self.flow_refs(refs, project)
            except Exception:
                pass
        results: list[tuple[int, Path, bool]] = []
        errors: list[GflowError] = []

        def worker(idx: int, dest: Path) -> tuple[int, Path, bool]:
            p, ch = self._generate_one_keyframe(sent, dest, refs, kinds, project, opts,
                                                src=src, loc=loc, quiet_refs=(idx > 0), model=model)
            return idx, p, ch

        with ThreadPoolExecutor(max_workers=len(paths)) as pool:
            futs = [pool.submit(worker, i, p) for i, p in enumerate(paths)]
            for fut in futs:
                try:
                    results.append(fut.result())
                except GflowError as exc:
                    if exc.fatal:
                        raise
                    errors.append(exc)
        if not results:
            raise errors[0]
        results.sort(key=lambda r: r[0])
        made = [p for _, p, _ in results if p.is_file()]
        if not made:
            if errors:
                raise errors[0]
            made = [results[0][1]]
        any_chained = any(ch for _, _, ch in results)
        return made, any_chained

    def _images_one_at_a_time(self) -> bool:
        """Keyframes come out of one signed-in browser (Muse, or the Flow chat page), so "parallel" candidates are
        made one after the other."""
        return is_muse(self.sb.image_model) or bool(getattr(self.g, "t2i_via_chat", False)) or (
            bool(self.state.data.get("i2i_ui")) or bool(self.sb.use_character_refs and self.g.ui_available()))

    @staticmethod
    def _image_ai(model: str | None) -> str:
        return "Muse" if is_muse(model) else "Flow"

    def _project_for(self, model: str, project: str) -> str:
        """The project a picture made with `model` needs: a Flow picture in a Muse-only film still needs one."""
        if is_muse(model) or project:
            return project
        return self.ensure_project(for_flow=True)

    def _on_other_ai(self, first: GflowError, alt: str, fn: Callable[[], Any]) -> Any:
        """Run the other-AI attempt; when it fails too, the first AI's error is the one reported."""
        try:
            return fn()
        except GflowError as exc:
            if exc.fatal:
                raise
            self.log(f"  ⚠ {self._image_ai(alt)} cũng không tạo được ({exc}).")
            raise first from exc

    def _keyframe_other_ai(self, s: Scene, s_retry: Scene, sel: dict[str, Any], chained: bool,
                           refs: list[tuple[str, Path]], kinds: list[str], project: str, opts: RunOptions, *,
                           n_cand: int, src: Scene | None, loc: Location | None) -> tuple[dict[str, Any], bool]:
        """Two rounds on the film's picture AI and every keyframe still fails Pre-QC: this one picture is made on
        the other AI (Muse <-> Flow). Every other picture and the video keep the AI chosen for the film."""
        from . import qc

        alt = other_image_model(self.sb.image_model)
        self.log(f"  ⇄ [ViMax Pre-QC] {self._image_ai(self.sb.image_model)} 2 lần vẫn chưa đạt — tạo riêng keyframe "
                 f"{s.id} bằng {self._image_ai(alt)}…")
        cdir = self.candidate_dir()
        if self._chat_batch(refs, project, alt):
            n_cand = FLOW_CHAT_OUTPUTS
        alt_paths = [cdir / f"{s.id}_a{i}.png" for i in range(1, n_cand + 1)]
        sent_alt = self.sb.for_flow_keyframe(self.sb.image_prompt(s_retry), s_retry)
        try:
            made_alt, ch_alt = self._generate_candidates_parallel(sent_alt, alt_paths, refs, kinds,
                                                                  self._project_for(alt, project), opts,
                                                                  src=src, loc=loc, model=alt)
        except GflowError as exc:
            if exc.fatal:
                raise
            self.log(f"  ⚠ [ViMax Pre-QC] {self._image_ai(alt)} cũng không tạo được ({exc}); giữ ứng viên tốt nhất.")
            return sel, chained
        sel_alt = qc.select_best_keyframe(self.sb, s_retry, made_alt, **opts.ai_kw)
        rank = {"PASS": 2, "MINOR": 1, "FAIL": 0}
        tag = {"PASS": "✔", "MINOR": "~", "FAIL": "✘"}[sel_alt["verdict"]]
        self.log(f"  {tag} [ViMax Pre-QC · {self._image_ai(alt)}] Chọn ứng viên #{sel_alt['best_index']}/"
                 f"{len(made_alt)} ({sel_alt['verdict']} {sel_alt['score']}/10)")
        if (rank[sel_alt["verdict"]], sel_alt["score"]) < (rank[sel["verdict"]], sel["score"]):
            for p in alt_paths:
                p.unlink(missing_ok=True)
            return sel, chained
        sel_alt["image_model"] = alt
        return sel_alt, chained or ch_alt

    def _make_keyframe(self, s: Scene, project: str, opts: RunOptions) -> Path:
        kf = self.keyframe_path(s)
        prompt = self.sb.stored_image_prompt(s)  # kept in the state: default prompt rules (see Storyboard.rule)
        loc = self.sb.scene_location(s)
        items, src, why = self.keyframe_ref_items(s, self._dry_kf if self.g.dry_run else ())
        if loc is not None:
            if src is not None and self.g.dry_run and not self.has_keyframe(src):
                self.log(f"  sẽ nối keyframe {src.id} (nếu tạo xong)")
            elif src is not None:
                self.log(f"  nối keyframe {src.id} (giữ ánh sáng, vị trí người)")
            elif why:
                fallback = "dùng ảnh bối cảnh" if self.sb.location_image(loc) else "bối cảnh chưa có ảnh"
                self.log(f"  không nối keyframe cảnh trước: {why}; {fallback}")
            self._log_refs(s, items)
        # The sha of the keyframe chained from, read before the call (`keyframe_from_sha`).
        src_sha = file_sha(self.keyframe_path(src)) if src is not None else None
        refs = [(it.label, it.path) for it in items]
        kinds = [it.kind for it in items]
        n_chars, face_cap = kinds.count("character"), ref_caps.face_cap(self.sb.image_model)
        if n_chars > face_cap:
            self.log(f"  ⚠ {n_chars} nhân vật trong ảnh: model ảnh {self.sb.image_model} giữ giống khuôn mặt tốt nhất "
                     f"với tối đa {face_cap} người (Gemini API); nên bớt người trong cảnh hoặc tách cảnh.")
        # + the film's image rules and dialogue staging; the state keeps `prompt` (default rules, fingerprint)
        sent = self.sb.for_flow_keyframe(self.sb.image_prompt(s), s)
        n_cand = self._effective_candidates(opts)
        batch = self._chat_batch(refs, project, self.sb.image_model)
        if batch:  # always 4 at once there, scored and the best one kept, whatever the candidates setting says
            n_cand = FLOW_CHAT_OUTPUTS
        use_vimax = not self.g.dry_run and (n_cand > 1 or opts.pre_qc_gate or bool(self.sb.qc_gate))
        if not self.g.dry_run:
            cdir0 = self.candidate_dir()
            if cdir0.is_dir():
                for old_p in (*cdir0.glob(f"{s.id}_c*.png"), *cdir0.glob(f"{s.id}_r*.png"), *cdir0.glob(f"{s.id}_a*.png")):
                    old_p.unlink(missing_ok=True)

        if not use_vimax:
            try:
                _, chained = self._generate_one_keyframe(sent, kf, refs, kinds, project, opts, src=src, loc=loc)
            except GflowError as exc:
                if exc.fatal or self.g.dry_run:
                    raise
                alt = other_image_model(self.sb.image_model)
                self.log(f"  ⇄ [{s.id}] {self._image_ai(self.sb.image_model)} không tạo được keyframe ({exc}); "
                         f"tạo riêng ảnh này bằng {self._image_ai(alt)}…")
                _, chained = self._on_other_ai(exc, alt, lambda: self._generate_one_keyframe(
                    sent, kf, refs, kinds, self._project_for(alt, project), opts, src=src, loc=loc, model=alt))
            if not self.g.dry_run:
                extra: dict[str, Any] = {}
                # Old storyboards (no location) never get the new keys in state.json.
                if loc is not None or "keyframe_from" in self.state.scene(s.id):
                    extra = dict(keyframe_from=src.id if chained else None,
                                 keyframe_from_sha=src_sha if chained else None)
                self.state.update(s.id, keyframe=str(kf), keyframe_prompt=prompt,
                                  keyframe_refs=self.sb.refs_signature(s), **extra)
            else:
                self._dry_kf.add(s.id)
            return kf

        from . import qc

        cdir = self.candidate_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        cand_paths = [cdir / f"{s.id}_c{i}.png" for i in range(1, n_cand + 1)]
        def gen(paths: list[Path]) -> tuple[list[Path], bool]:
            try:
                return self._generate_candidates_parallel(sent, paths, refs, kinds, project, opts, src=src, loc=loc)
            except GflowError as exc:
                if exc.fatal:
                    raise
                alt = other_image_model(self.sb.image_model)
                self.log(f"  ⇄ [{s.id}] {self._image_ai(self.sb.image_model)} không tạo được keyframe ({exc}); "
                         f"tạo riêng ảnh này bằng {self._image_ai(alt)}…")
                return self._on_other_ai(exc, alt, lambda: self._generate_candidates_parallel(
                    sent, paths, refs, kinds, self._project_for(alt, project), opts, src=src, loc=loc, model=alt))

        serial = not batch and n_cand > 1 and self._images_one_at_a_time()
        if n_cand > 1:
            how = (" trong một lần gửi (x4)…" if batch else
                   " (lần lượt trên một trình duyệt; ứng viên đầu đạt thì dừng)…" if serial else " song song…")
            self.log(f"  [ViMax Pre-QC] Sinh {n_cand} keyframe ứng viên cho {s.id}{how}")
        if serial:
            # F8: one browser makes the pictures one after the other (~2 min each on the Flow chat page): a first
            # candidate that clearly passes is taken, instead of always waiting for the others.
            made, chained = gen(cand_paths[:1])
            sel = qc.select_best_keyframe(self.sb, s, made, **opts.ai_kw)
            if sel["verdict"] == "PASS" and sel["score"] >= EARLY_PASS_SCORE:
                self.log(f"  ⏩ [ViMax Pre-QC] Ứng viên #1 đạt {sel['score']}/10: bỏ qua {n_cand - 1} ứng viên còn lại.")
            else:
                more, ch_more = gen(cand_paths[1:])
                made, chained = made + more, chained or ch_more
                sel = qc.select_best_keyframe(self.sb, s, made, **opts.ai_kw)
        else:
            made, chained = gen(cand_paths)
            sel = qc.select_best_keyframe(self.sb, s, made, **opts.ai_kw)
        tag = {"PASS": "✔", "MINOR": "~", "FAIL": "✘"}[sel["verdict"]]
        self.log(
            f"  {tag} [ViMax Pre-QC] Chọn ứng viên #{sel['best_index']}/{len(made)} "
            f"({sel['verdict']} {sel['score']}/10)"
            + (f" — {sel['reason']}" if sel.get("reason") else "")
        )

        # Free pre-render remediation round if every candidate failed QC before spending paid video credits.
        if sel["verdict"] == "FAIL":
            s_retry = s.model_copy(update={"image_prompt": sel["image_prompt"]}) if sel.get("image_prompt") else s
            sent_retry = self.sb.for_flow_keyframe(self.sb.image_prompt(s_retry), s_retry)
            self.log(f"  ↻ [ViMax Pre-QC] Cả {len(made)} ứng viên đều lỗi ({'; '.join(sel['issues']) or 'FAIL'}) "
                     f"— tạo lại {n_cand} ứng viên mới (miễn phí) trước khi tạo video…")
            retry_paths = [cdir / f"{s.id}_r{i}.png" for i in range(1, n_cand + 1)]
            try:
                made_retry, ch_retry = self._generate_candidates_parallel(
                    sent_retry, retry_paths, refs, kinds, project, opts, src=src, loc=loc
                )
                chained = chained or ch_retry
                sel_retry = qc.select_best_keyframe(self.sb, s_retry, made_retry, **opts.ai_kw)
                verdict_rank = {"PASS": 2, "MINOR": 1, "FAIL": 0}
                if (verdict_rank[sel_retry["verdict"]], sel_retry["score"]) >= (verdict_rank[sel["verdict"]], sel["score"]):
                    promoted: list[Path] = []
                    for i, rp in enumerate(made_retry, 1):
                        cp = cdir / f"{s.id}_c{i}.png"
                        cp.write_bytes(rp.read_bytes())
                        rp.unlink(missing_ok=True)
                        promoted.append(cp)
                    for c_row, cp in zip(sel_retry["candidates"], promoted):
                        c_row["file"] = cp.name
                    sel_retry["best_path"] = str(promoted[sel_retry["best_index"] - 1])
                    sel = sel_retry
                    rtag = {"PASS": "✔", "MINOR": "~", "FAIL": "✘"}[sel["verdict"]]
                    self.log(f"  {rtag} [ViMax Pre-QC vòng 2] Chọn ứng viên #{sel['best_index']}/{len(promoted)} "
                             f"({sel['verdict']} {sel['score']}/10)")
                else:
                    for rp in retry_paths:
                        rp.unlink(missing_ok=True)
            except GflowError as exc:
                if exc.fatal:
                    raise
                self.log(f"  ⚠ [ViMax Pre-QC] Không tạo lại được ứng viên vòng 2 ({exc}); giữ ứng viên tốt nhất vòng 1.")
            if sel["verdict"] == "FAIL":
                sel, chained = self._keyframe_other_ai(s, s_retry, sel, chained, refs, kinds, project, opts,
                                                       n_cand=n_cand, src=src, loc=loc)

        best_file = Path(sel["best_path"])
        if best_file != kf and best_file.is_file():
            kf.parent.mkdir(parents=True, exist_ok=True)
            kf.write_bytes(best_file.read_bytes())
        sel["sig"] = qc.clip_sig(kf)
        qc.save_keyframe_qc(self.out, s.id, sel)
        extra_st: dict[str, Any] = {}
        if loc is not None or "keyframe_from" in self.state.scene(s.id):
            extra_st = dict(keyframe_from=src.id if chained else None,
                            keyframe_from_sha=src_sha if chained else None)
        self.state.update(s.id, keyframe=str(kf), keyframe_prompt=prompt,
                          keyframe_refs=self.sb.refs_signature(s), **extra_st)
        return kf

    def generate_portraits(self, chars: list[tuple[Character, Path]], opts: RunOptions,
                           on_done: Callable[[int, Character, Path], None] | None = None) -> RunReport:
        """Make reference images for characters (free on Flow). `chars` pairs each character with its output file.

        `on_done(idx, character, dest)` runs right after each image is saved; `idx` is the index in `chars`."""
        return self._free_images(chars, opts, on_done, key_prefix="char", label="ảnh nhân vật",
                                 none_msg="Không có nhân vật nào cần tạo ảnh.", prompt_of=self.sb.portrait_prompt)

    def generate_location_images(self, locs: list[tuple[Location, Path]], opts: RunOptions,
                                 on_done: Callable[[int, Location, Path], None] | None = None) -> RunReport:
        """Make reference images for locations (free on Flow), like `generate_portraits` (progress keys loc:<name>)."""
        return self._free_images(locs, opts, on_done, key_prefix="loc", label="ảnh bối cảnh",
                                 none_msg="Không có bối cảnh nào cần tạo ảnh.", prompt_of=self.sb.location_prompt)

    def _free_images(self, items: list[tuple[Any, Path]], opts: RunOptions,
                     on_done: Callable[[int, Any, Path], None] | None, *, key_prefix: str, label: str,
                     none_msg: str, prompt_of: Callable[[Any], str]) -> RunReport:
        report = RunReport()
        if not items:
            self.log(none_msg)
            return report
        for c, _ in items:
            self.rep.queued(f"{key_prefix}:{c.name.strip()}")
        try:
            project = self.ensure_project()
        except GflowError as exc:
            self.rep.drop_queued()
            report.aborted = str(exc)
            return report
        try:
            return self._free_images_loop(items, project, opts, on_done, report, key_prefix=key_prefix,
                                          label=label, prompt_of=prompt_of)
        finally:
            self.rep.settle()

    def _free_images_loop(self, items: list[tuple[Any, Path]], project: str, opts: RunOptions,
                          on_done: Callable[[int, Any, Path], None] | None, report: RunReport, *, key_prefix: str,
                          label: str, prompt_of: Callable[[Any], str]) -> RunReport:
        for idx, (c, dest) in enumerate(items):
            key = f"{key_prefix}:{c.name.strip()}"
            if opts.should_stop():
                self.rep.drop_queued()
                report.stopped = True
                self.log("Đã dừng theo yêu cầu.")
                break
            if idx > 0 and not self.g.dry_run:
                self.sleep(self._image_pause(opts))
            prompt = prompt_of(c)
            self.log(f"[{c.name}] {label}: {prompt[:100]}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            self.rep.submitting(key)
            try:
                with self.rep.active(key):
                    img = None
                    if key_prefix == "char" and self.use_flow_characters():
                        img = self._flow_character_image(c, prompt, dest, project)
                    if img is None:
                        def _t2i(model: str, proj: str) -> Path:
                            return self._with_retries(
                                f"tạo {label}",
                                lambda: self.g.text_to_image(self.sb.for_flow(prompt), out=dest,
                                                             aspect=self.sb.aspect, model=model, project=proj),
                                opts.max_retries)
                        try:
                            img = _t2i(self.sb.image_model, project)
                        except GflowError as exc:
                            if exc.fatal or self.g.dry_run:
                                raise
                            alt = other_image_model(self.sb.image_model)
                            self.log(f"  ⇄ [{c.name}] {self._image_ai(self.sb.image_model)} không tạo được {label} "
                                     f"({exc}); tạo riêng ảnh này bằng {self._image_ai(alt)}…")
                            img = self._on_other_ai(exc, alt, lambda: _t2i(alt, self._project_for(alt, project)))
            except GflowError as exc:
                self.rep.failed(key)
                report.failed[c.name] = str(exc)
                self.log(f"[{c.name}] LỖI: {exc}")
                if exc.fatal:
                    self.rep.drop_queued()
                    report.aborted = f"dừng vì lỗi nghiêm trọng (exit {exc.exit_code})"
                    break
                continue
            if not self.g.dry_run and Path(img) != dest and Path(img).is_file():
                dest.write_bytes(Path(img).read_bytes())
            if on_done is not None and not self.g.dry_run:
                try:
                    on_done(idx, c, dest)
                except Exception as exc:  # saving early is a bonus: the job still writes everything at the end
                    self.log(f"[{c.name}] ⚠ chưa lưu ảnh vào storyboard ngay được: {exc}")
            report.done.append(c.name)
            self.log(f"[{c.name}] OK -> {dest}")
            self.rep.done(key)
        return report

    def use_flow_characters(self) -> bool:
        """Character pictures are made on Flow's Characters page (a reusable Flow character) rather than as a
        plain text-to-image picture: needs the Flow page driver (gflow's own `character create` uses a labs route
        that accounts moved to flow.google.com no longer have)."""
        if is_muse(self.sb.image_model):  # pictures come from Muse: a Flow character would never be used
            return False
        return bool(self.g.flow_characters and not self._no_flow_chars and self.g.ui_available())

    def _flow_character_image(self, c: Character, prompt: str, dest: Path, project: str) -> Path | None:
        """Make `c` as a Flow character and save its picture to `dest`; None when that did not work (the caller
        then makes a plain picture from the prompt, as before)."""
        name = c.name.strip()
        old = self.flow_character(name, project)
        retire = None
        if old and old.get("entity_id"):
            retire = (old["entity_id"], f"{name} (cũ {datetime.now().strftime('%d-%m %H%M')})")
        self.log(f"[{c.name}] tạo nhân vật trên Flow (Characters → New character)")
        try:
            res = self.g.ui_create_character(name, self.sb.for_flow(prompt), out=dest, project=project, retire=retire)
        except GflowError as exc:
            if exc.exit_code in (23, 2):  # page changed / no driver: stop trying for the rest of this run
                self._no_flow_chars = True
            self.log(f"[{c.name}] ! Không tạo được nhân vật trên Flow ({exc}); tạo ảnh bằng prompt như cũ.")
            return None
        img = Path(res.get("local_path") or dest)
        if self.g.dry_run:
            return img
        if img != dest and img.is_file():
            dest.write_bytes(img.read_bytes())
        chars = self.state.data.setdefault("flow_characters", {})
        chars[name] = {"project": project, "entity_id": res.get("entity_id"), "flow_name": res.get("name") or name,
                       "media_id": res.get("media_id"), "sha": self._sha(dest), "made_at": _now()}
        self.state.save()
        return dest

    def _run_keyframes(self, scenes: list[Scene], opts: RunOptions, report: RunReport) -> RunReport:
        """Make only the keyframe stills (free on Flow) so they can be reviewed before paying for video."""
        todo = []
        for s in scenes:
            if s.mode != "keyframe" or (self.has_keyframe(s) and s.id not in opts.force_keyframes):
                report.skipped.append(s.id)
            else:
                todo.append(s)
        if not todo:
            self.log("Không có keyframe nào cần tạo.")
            return report
        for s in todo:
            self.rep.queued(f"kf:{s.id}")
        try:
            project = self.ensure_project()
        except GflowError as exc:
            self.rep.drop_queued()
            report.aborted = str(exc)
            return report
        try:
            return self._keyframes_loop(todo, project, opts, report)
        finally:
            self.rep.settle()

    def _keyframes_loop(self, todo: list[Scene], project: str, opts: RunOptions, report: RunReport) -> RunReport:
        for idx, s in enumerate(todo):
            if opts.should_stop():
                self.rep.drop_queued()
                report.stopped = True
                self.log("Đã dừng theo yêu cầu.")
                break
            if idx > 0 and not self.g.dry_run:
                self.sleep(self._image_pause(opts))
            self.log(f"[{s.id}] keyframe: {(s.image_prompt or s.prompt)[:80]}")
            try:
                kf = self._keyframe(s, project, opts, remake=True)
            except GflowError as exc:
                report.failed[s.id] = str(exc)
                self.log(f"[{s.id}] LỖI: {exc}")
                if not exc.fatal and not opts.fail_fast:
                    opts.on_failed(s, exc)
                if exc.fatal:
                    self.rep.drop_queued()
                    report.aborted = f"dừng vì lỗi nghiêm trọng ở {s.id} (exit {exc.exit_code})"
                    break
                continue
            report.done.append(s.id)
            self.log(f"[{s.id}] {'(dry-run) sẽ lưu' if self.g.dry_run else 'OK'} -> {kf}")
        return report

    def _text_video(self, s: Scene, prompt: str, common: dict, opts: RunOptions) -> tuple[Path, str | None, str]:
        """Text-to-video, with the characters' reference images (r2v) when there are any."""
        refs = self.sb.scene_refs(s)  # location picture + characters; never the previous keyframe
        project = common["project"]
        if refs:
            if self.sb.scene_location(s) is not None:
                self._log_refs(s, self.sb.scene_ref_items(s))
            else:
                self.log(f"  ảnh tham chiếu nhân vật: {', '.join(n for n, _ in refs)}")
            cap = ref_caps.video_cap(common.get("model"))
            # Flow characters (or more references than the CLI accepts): attach them by name on the chat page,
            # which has no --ref cap, instead of uploading each picture through `gflow video r2v`. This runs
            # even when this account's `gflow video r2v` is unsupported (the chat page does not use it).
            prefer_ui = self._prefer_ui(refs, project, cap)
            if not prefer_ui and not self.state.data.get("r2v_unsupported"):
                try:
                    send = self._cap_cli_refs([p for _, p in refs], refs, cap, "video r2v")
                    video, media_id = self._with_retries(
                        "render video",
                        lambda: self.g.reference_to_video(self.sb.for_flow_video(prompt, s, refs=True), send, **common),
                        opts.max_retries)
                    return video, media_id, "r2v"
                except GflowError as exc:
                    if exc.exit_code != EXIT_NOT_PORTED:
                        raise
                    # Refused before submit, so no credits were spent.
                    self.state.data["r2v_unsupported"] = True
                    self.state.save()
                    self._remember(r2v_unsupported=True)
                    if self.g.ui_available():
                        self.log("  ! gflow chưa hỗ trợ video theo ảnh tham chiếu trên tài khoản này (chưa trừ "
                                 "credit); gắn nhân vật qua giao diện chat của Flow.")
                        prefer_ui = True
                    else:
                        self.log("  ! Tài khoản Flow này chưa hỗ trợ video theo ảnh tham chiếu qua gflow (chưa trừ "
                                 "credit). Dùng Chữ → Video thường.")
            # Either the scene prefers the chat page, or `gflow video r2v` is unsupported but the chat page is up:
            # attach every reference by name there rather than drop the characters to a plain Chữ → Video.
            if prefer_ui or (self.state.data.get("r2v_unsupported") and self.g.ui_available()):
                self.log("  → Tạo video có nhân vật tham chiếu qua giao diện chat của Flow (gắn nhân vật theo tên).")
                video, media_id = self._ref_video_via_ui(s, prompt, self.ui_refs(refs, project), common)
                return video, media_id, "flow-ui-r2v"
        video, media_id = self._with_retries("render video", lambda: self.g.text_to_video(self.sb.for_flow_video(prompt, s), **common),
                                             opts.max_retries)
        return video, media_id, "t2v"

    def _render_text_only(self, s: Scene, common: dict, opts: RunOptions) -> Path:
        prompt = self.sb.text_only_prompt(s)
        self.log(f"  (Chữ → Video) {prompt[:120]}")
        if not self.g.dry_run:
            self.state.update(s.id, status=SUBMITTING, fingerprint=self.sb.scene_fingerprint(s), error=None,
                              submitted_at=manual_clip.stamp_now())
        video, media_id, how = self._text_video(s, prompt, common, opts)
        if not self.g.dry_run:
            if not Path(video).is_file():
                raise GflowError(f"gflow báo thành công nhưng không thấy file {video}", exit_code=1)
            self.state.update(s.id, status=DONE, video=str(video), media_id=media_id, rendered_as=how,
                              submitted_at=None)
        return Path(video)

    def _render_scene(self, s: Scene, project: str, opts: RunOptions) -> Path:
        dry = self.g.dry_run
        model = s.model or self.sb.model
        out = self.clip_path(s)
        common = dict(aspect=self.sb.aspect, model=model, duration=s.duration, project=project, out=out)

        start_image: Path | None = None
        ui = self.i2v_unsupported and self.g.ui_available()  # gflow can't: drive the Flow chat page instead
        if s.mode == "keyframe" and self.i2v_unsupported and self.sb.fallback_t2v and not ui:
            return self._render_text_only(s, common, opts)
        if s.mode == "keyframe":
            remade_now = (not self.has_keyframe(s)) or (s.id in opts.force_keyframes)
            start_image = self._keyframe(s, project, opts, remake=s.id in opts.force_keyframes)
            if not dry and start_image is not None and (opts.pre_qc_gate or bool(self.sb.qc_gate)):
                from . import qc

                kqc = qc.current_keyframe_qc(self.out, s.id, start_image)
                if kqc is None:
                    kqc = qc.select_best_keyframe(self.sb, s, [start_image], **opts.ai_kw)
                    kqc["sig"] = qc.clip_sig(start_image)
                    qc.save_keyframe_qc(self.out, s.id, kqc)
                if kqc.get("verdict") == "FAIL" and not remade_now:
                    self.log(f"  ↻ [ViMax Pre-QC] Keyframe sẵn có của {s.id} bị đánh dấu FAIL — tạo lại ứng viên mới (miễn phí) trước khi gọi API video…")
                    start_image = self._keyframe(s, project, opts, remake=True)
                    kqc = qc.current_keyframe_qc(self.out, s.id, start_image)
                if (opts.strict_pre_qc or bool(self.sb.qc_gate)) and kqc and kqc.get("verdict") == "FAIL":
                    why_fail = "; ".join(kqc.get("issues") or ["keyframe không đạt chuẩn"])
                    raise GflowError(
                        f"Cổng Pre-QC (ViMax) chặn gọi API tạo video cho {s.id} (chưa trừ credit): {why_fail}",
                        exit_code=45,
                    )
        elif s.mode == "i2v":
            start_image = Path(s.image)  # validated by the storyboard
            if not dry and not start_image.is_file():
                raise GflowError(f"không tìm thấy ảnh {start_image}", exit_code=2)

        if not dry:
            self.state.update(s.id, status=SUBMITTING, fingerprint=self.sb.scene_fingerprint(s), error=None,
                              submitted_at=manual_clip.stamp_now())

        prompt = self.sb.video_prompt(s)
        if start_image is None:
            video, media_id, how = self._text_video(s, prompt, common, opts)
            if not dry:
                if not Path(video).is_file():
                    raise GflowError(f"gflow báo thành công nhưng không thấy file {video}", exit_code=1)
                self.state.update(s.id, status=DONE, video=str(video), media_id=media_id, rendered_as=how,
                              submitted_at=None)
            return Path(video)
        if ui:
            return self._render_via_ui(s, start_image, prompt, common, refs=self._start_frame_refs(s, project))
        call = lambda: self.g.image_to_video(start_image, self.sb.for_flow_video(prompt, s), end_image=s.end_image, **common)
        try:
            video, media_id = self._with_retries("render video", call, opts.max_retries)
        except GflowError as exc:
            if exc.exit_code != EXIT_NOT_PORTED or start_image is None:
                raise
            # Refused before submit, so no credits were spent: forget the "submitting" mark.
            if not dry:
                self.state.update(s.id, status=None, fingerprint=None, submitted_at=None)
            self.log(f"  ! gflow từ chối Ảnh → Video trước khi gửi (chưa trừ credit): {exc}")
            self.state.data["i2v_unsupported"] = True
            self.state.data["i2v_error"] = str(exc)
            self.state.save()
            self._remember(i2v_unsupported=True, i2v_error=str(exc))
            if self.g.ui_available():
                self.log("  → Làm Ảnh → Video qua giao diện chat của Flow (như bấm “+” rồi “Add to prompt” bằng tay).")
                return self._render_via_ui(s, start_image, prompt, common, refs=self._start_frame_refs(s, project))
            if s.mode == "i2v":
                raise GflowError(
                    "tài khoản Flow của bạn (giao diện mới flow.google.com) chưa hỗ trợ tạo video từ ảnh qua gflow. "
                    "Đổi cảnh này sang kiểu “Chữ → Video” và mô tả ảnh trong prompt.",
                    exit_code=2, payload=exc.payload) from exc  # scene-specific: keep rendering the others
            if not self.sb.fallback_t2v:
                raise GflowError(
                    "gflow chưa làm được Ảnh → Video trên tài khoản Flow này nên đã dừng (chưa trừ credit). "
                    "Cập nhật gflow-cli rồi bấm “Thử lại Ảnh → Video”, hoặc bật “Tự chuyển sang Chữ → Video” "
                    "trong tab Nhân vật & phong cách.",
                    exit_code=EXIT_NOT_PORTED, payload=exc.payload) from exc  # fatal: stop the run
            self.log("  → Đã bật “Tự chuyển sang Chữ → Video”: render cảnh này và các cảnh sau bằng Chữ → Video.")
            return self._render_text_only(s, common, opts)

        if not dry:
            if not Path(video).is_file():
                raise GflowError(f"gflow báo thành công nhưng không thấy file {video}", exit_code=1)
            self.state.update(s.id, status=DONE, video=str(video), media_id=media_id, rendered_as=None,
                              submitted_at=None)
        return Path(video)

    def _adopt_manual_clip(self, s: Scene, *, unverified_ok: bool = False, dry: bool | None = None) -> bool:
        """A render was interrupted after Flow billed it, and the user downloaded the clip from Flow
        by hand into clips/<id>.mp4: take that file instead of rendering (and paying) again.

        Only a complete clip saved after the submission ("ok"), or with `unverified_ok` the clip of a legacy
        interrupted scene. `dry` None follows the gflow dry-run. The only place a clip is adopted."""
        dry = self.g.dry_run if dry is None else dry
        mc = self.manual_clip_state(s)
        if not (mc == "ok" or (unverified_ok and mc == "unverified")):
            return False
        clip = self.clip_path(s)
        if dry:
            self.log(f"[{s.id}] (dry-run) sẽ dùng clip bạn đã tải về ({clip})")
            return True
        self.log(manual_clip.adopt_line(s.id, clip))
        self.state.update(s.id, status=DONE, video=str(clip), fingerprint=self.sb.scene_fingerprint(s),
                          error=None, rendered_as="manual", submitted_at=None)
        return True

    def adopt_legacy_clip(self, s: Scene) -> tuple[str | None, str]:
        """Take clips/<id>.mp4 for a legacy interrupted scene (CLI --adopt, web "Dùng clip này"), after
        checking the file. Always writes the state, whatever `g.dry_run` is (the web route uses a dry gflow so
        nothing can reach Flow). Returns (None, message) when adopted, else ("not_adoptable" | "clip_invalid",
        reason)."""
        if not self.is_legacy_interrupted(s):
            if self.state.scene(s.id).get("status") != SUBMITTING:
                return "not_adoptable", "cảnh không ở trạng thái bị ngắt"
            return "not_adoptable", "cảnh đã có mốc gửi, app tự nhận clip mới khi chạy"
        clip = self.clip_path(s)
        mc = self.manual_clip_state(s)
        if mc == "unverified":
            if self._adopt_manual_clip(s, unverified_ok=True, dry=False):
                return None, manual_clip.adopt_line(s.id, clip)
            mc = self.manual_clip_state(s)  # the file changed or vanished between the two checks
            if mc == "unverified":
                return "clip_invalid", "clip vừa thay đổi, thử lại"
        if mc is None:
            return "clip_invalid", f"không thấy {clip}"
        if mc == "unchecked":
            return "clip_invalid", "Chưa cài ffprobe nên không kiểm được clip (brew install ffmpeg)"
        return "clip_invalid", "không đọc được trọn clip, có thể tải dở — tải lại từ Flow"

    def _blocked_message(self, s: Scene, opts: RunOptions) -> str:
        """Why an interrupted scene is not sent, what to do with the clip, and how to resend it."""
        clip = self.clip_path(s)
        web = opts.confirm is not None
        mc = self.manual_clip_state(s)
        how = ("bấm “Gửi lại” trên thẻ cảnh và tick ô xác nhận trong hộp Render" if web
               else f"chạy lại với --force {s.id}" if mc == "unverified"  # --retry-unknown skips it (AC10)
               else f"chạy lại với --retry-unknown hoặc --force {s.id}")
        meta = model_meta.load()
        if dur.is_bad(self.sb, s, meta):
            # a resend is refused anyway (the UI tick box is off for it): say the duration comes first
            allowed = dur.allowed_text(dur.allowed_for(self.sb, s, meta) or [])
            how = (f"sửa tay `duration:` ({s.duration} giây, {s.model or self.sb.model} chỉ nhận {allowed}; "
                   f"bị ngắt nên app không tự làm tròn) rồi {how}")
        msg = ("lần chạy trước bị ngắt khi đang render — có thể đã trừ credit. Nếu video đã có trên Flow, "
               f"tải về và lưu thành {clip} rồi chạy lại; nếu chưa có, {how}")
        if mc == "stale":
            msg += (f". Có {clip} nhưng clip cũ hơn lần gửi; nếu chắc đây là bản vừa tải từ Flow, "
                    f"chạy `touch {clip}` rồi chạy lại")
        elif mc == "invalid":
            msg += f". Có {clip} nhưng không đọc được trọn clip, có thể tải dở — tải lại từ Flow"
        elif mc == "unchecked":
            msg += f". Có {clip} nhưng chưa cài ffprobe nên không kiểm được clip"
        elif mc == "unverified":
            msg += (". Có clip trong thư mục nhưng chưa rõ mới hay cũ: "
                    + ("bấm “Dùng clip này” trên thẻ cảnh" if web else
                       f"chạy lại với --adopt {s.id} để dùng clip này, hoặc --force {s.id} để gửi lại "
                       "(có thể tốn credit)"))
        return msg

    def _reject_duplicate_media(self, s: Scene, video: Path | str, media_id: str | None) -> None:
        """Never accept a clip the chat driver downloaded that already belongs to another scene: move it out of
        clips/<id>.mp4 (or the next run would adopt it here) and raise. No-op when the media id is new."""
        other = next((sid for sid, st in self.state.data["scenes"].items()
                      if sid != s.id and media_id and st.get("media_id") == media_id), None)
        if not other:
            return
        tag = re.sub(r"[^A-Za-z0-9_-]", "", media_id)[:12] or "x"
        dup = self.clip_path(s).with_name(f"{s.id}.dup-{tag}.mp4")
        # Only ever touch a file in our clips/ that is not another scene's clip (the driver's
        # local_path is not checked to be clips/<id>.mp4).
        vpath = Path(video).resolve()
        theirs = {self.clip_path(x).resolve() for x in self.sb.scenes if x.id != s.id} | {
            Path(st["video"]).resolve() for sid, st in self.state.data["scenes"].items()
            if sid != s.id and st.get("video")}
        if (self.out / "clips").resolve() not in vpath.parents or vpath in theirs:
            moved = f"; KHÔNG dời file {video} vì không phải clip của cảnh này, hãy kiểm tra tay"
        else:
            try:
                Path(video).replace(dup)
                moved = f"; đã chuyển file sang {dup}"
            except OSError:
                try:
                    Path(video).unlink(missing_ok=True)
                    moved = "; đã xoá file tải về"
                except OSError:
                    moved = f"; KHÔNG dời được file {video}, hãy xoá tay trước khi chạy lại"
        raise GflowError(f"video tải về trùng với cảnh {other} (media {media_id}); video mới có thể vẫn "
                         "đang tạo trên Flow — hãy kiểm tra trên Flow" + moved, exit_code=42,
                         payload={"error": {"spent": True}})

    def _start_frame_refs(self, s: Scene, project: str) -> list[Path | str]:
        """The characters attached next to the start picture (Flow characters by name, others as pictures) so
        their faces stay identical: at most 2, the ones who speak or act first (Flow takes 3 images in all on
        Veo Lite; with more it stops and asks which mode to use, and the render hangs). None on Veo: since
        3/12/2026 Flow refuses two characters there and wants audio references with reference pictures, each
        refusal costing a 4-minute wait, so the start picture (made from the portraits) goes alone."""
        if (self.sb.model or "").startswith("veo"):
            if self.sb.start_frame_char_refs(s):
                self.log("  Veo: chỉ gửi ảnh mở đầu (Flow không nhận ảnh nhân vật kèm theo).")
            return []
        picked = self.sb.start_frame_char_refs(s)
        left = [n for n, _ in self.sb.scene_ui_char_refs(s) if n not in {x for x, _ in picked}]
        if left:
            self.log(f"  Nhân vật gửi kèm ảnh bắt đầu: {', '.join(n for n, _ in picked)} "
                     f"(bỏ {', '.join(left)}: Flow chỉ nhận 3 ảnh, ưu tiên người nói / tương tác).")
        return self.ui_refs(picked, project)

    def _send_with_fewer_refs(self, s: Scene, start_image: Path, prompt: str, common: dict,
                              refs: list[Path | str] | None) -> tuple[Path, str | None]:
        """Send the clip; when Flow declines because of the character references themselves (too many pictures,
        or "the model does not support character references"), no offer was made and nothing billed, so send it
        again with the main character only, then with the start picture alone. Rewording cannot help those."""
        while True:
            try:
                return self.g.ui_image_to_video(start_image, self.sb.for_flow_video(prompt, s, refs=bool(refs)),
                                                refs=refs, **common)
            except GflowError as exc:
                over, unsupported = REF_LIMIT.search(str(exc)), REF_UNSUPPORTED.search(str(exc))
                muse = bool(MUSE_REFUSED.search(str(exc)))
                if not refs or not (over or unsupported or muse):
                    raise
                if muse:
                    # Muse often refuses a clip only while character pictures ride along (27/11/2026: three of four
                    # scenes refused three times each passed at once without them). Free to try again.
                    self.log("  ! Muse từ chối cảnh này: gửi lại chỉ với ảnh mở đầu, không kèm ảnh nhân vật.")
                    refs = []
                elif over and len(refs) > 1:
                    one = self.sb.start_frame_char_refs(s, limit=1)
                    self.log(f"  ! Flow báo quá số ảnh tham chiếu (chưa trừ credit): gửi lại chỉ kèm {one[0][0]}.")
                    refs = self.ui_refs(one, common["project"])
                else:
                    self.log("  ! Flow không nhận ảnh nhân vật kèm theo (chưa trừ credit): gửi lại chỉ với ảnh mở đầu.")
                    refs = []

    def _render_via_ui(self, s: Scene, start_image: Path, prompt: str, common: dict,
                       refs: list[Path | str] | None = None) -> Path:
        """Image-to-video by driving the Flow chat page (flow_ui.py). `refs` = extra character references (Flow
        characters by name / pictures) attached after the start frame. Never retried: Flow may have billed it."""
        if s.end_image:
            self.log("  ! Ảnh kết thúc chưa dùng được qua giao diện chat; chỉ dùng ảnh bắt đầu.")
        if not self.g.dry_run:
            self.state.update(s.id, status=SUBMITTING, fingerprint=self.sb.scene_fingerprint(s), error=None,
                              submitted_at=manual_clip.stamp_now())
        video, media_id = self._send_with_fewer_refs(s, start_image, prompt, common, refs)
        if not self.g.dry_run:
            if not Path(video).is_file():
                raise GflowError(f"không thấy file video {video}", exit_code=1)
            self._reject_duplicate_media(s, video, media_id)
            self.state.update(s.id, status=DONE, video=str(video), media_id=media_id, rendered_as="flow-ui",
                              submitted_at=None)
        return Path(video)

    def _ref_video_via_ui(self, s: Scene, prompt: str, refs: list[Path | str], common: dict) -> tuple[Path, str | None]:
        """Reference-to-video by driving the Flow chat page: no start frame, the characters are attached (Flow
        characters by name, others as pictures) with no --ref cap. Never retried: Flow may have billed it. The
        caller (which already marked the scene "submitting") writes the "done" state."""
        video, media_id = self.g.ui_image_to_video(None, self.sb.for_flow_video(prompt, s, refs=bool(refs)), refs=refs,
                                                   **common)
        if not self.g.dry_run:
            if not Path(video).is_file():
                raise GflowError(f"không thấy file video {video}", exit_code=1)
            self._reject_duplicate_media(s, video, media_id)
        return Path(video), media_id

    # --- thumbnail -------------------------------------------------------------

    def thumbnail_paths(self) -> tuple[Path, Path]:
        """(picture from Flow, finished cover with the title)."""
        return self.out / "thumbnail_raw.png", self.out / "thumbnail.jpg"

    def thumbnail_sig(self) -> dict:
        refs = [f"{n}:{hashlib.sha256(p.read_bytes()).hexdigest()[:12]}" for n, p in self.sb.thumbnail_refs()]
        return {"prompt": self.sb.thumbnail_prompt(), "refs": refs, "aspect": self.sb.aspect}

    def has_thumbnail_image(self) -> bool:
        raw, _ = self.thumbnail_paths()
        return raw.is_file() and self.state.data.get("thumbnail") == self.thumbnail_sig()

    def make_thumbnail(self, opts: RunOptions, *, remake: bool = False) -> Path:
        """Cover picture on Flow (free; reused while its prompt is unchanged) + the title printed on it."""
        raw, final = self.thumbnail_paths()
        if remake or not self.has_thumbnail_image():
            project = self.ensure_project()
            prompt = self.sb.thumbnail_prompt()
            refs = self.sb.thumbnail_refs()
            self.log(f"[thumbnail] ảnh bìa: {prompt[:100]}")
            kw = dict(out=raw, aspect=self.sb.aspect, model=self.sb.image_model, project=project)
            img = None
            if refs:
                img = self._image_with_refs("tạo ảnh bìa theo ảnh nhân vật", prompt, refs, project, kw, opts)
            if img is None:
                img = self._with_retries("tạo ảnh bìa", lambda: self.g.text_to_image(self.sb.for_flow(prompt), **kw),
                                         opts.max_retries)
            if self.g.dry_run:
                self.log(f"[thumbnail] (dry-run) sẽ lưu -> {final}")
                return final
            if Path(img) != raw and Path(img).is_file():
                raw.parent.mkdir(parents=True, exist_ok=True)
                raw.write_bytes(Path(img).read_bytes())
            self.state.data["thumbnail"] = self.thumbnail_sig()
            self.state.save()
        else:
            self.log("[thumbnail] dùng lại ảnh bìa đã có, chỉ in lại tiêu đề")
        render_cover(raw, final, aspect=self.sb.aspect, text=self.sb.thumbnail.text or self.sb.title, log=self.log)
        self.log(f"[thumbnail] OK -> {final}")
        return final


def send_list(pipe: Pipeline, only: Collection[str] | None, force: Collection[str],
              retry_unknown: bool, confirm: Collection[str] | None = None) -> list[Scene]:
    """Scenes a video run would actually submit to Flow (kind "send" of `Pipeline.video_plan`)."""
    return [s for s, kind in pipe.video_plan(only, force, retry_unknown, confirm) if kind == "send"]
