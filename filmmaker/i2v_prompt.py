"""Structured image-to-video prompts for the basic formats (Phim điện ảnh, Phim bộ, Phim ngắn, Clip ngắn).

Follows the house I2V prompt guide ("Quy Tắc & Cấu Trúc Prompt Chuẩn Cho Hệ Thống Tạo Video AI Tự Động"):
1. only motion (the picture already holds the look), 2. people named by [position + visual tag], never by name,
3. silent binding for listeners, 4. one spoken line of at most 12 words, no quotes / apostrophes,
5. one or two physical action beats, 6. no long negatives (one short closing sentence),
7. no duration / aspect / resolution in the words.

Dialogue scenes also follow the eyeline guide ("Veo Dialogue & Eyeline Lock Specification"), against Lens-Locking
(the speaker turning to stare into the lens when the mouth opens) and Eyeline Mismatch: a locked-off viewpoint first,
positions and gaze in 2D frame coordinates (frame left / right, off-screen left / right), the gaze anchor right
before the speech verb, a lip lock after the line, and no camera / lens / viewer / cinematic words at all.

The scene keeps the parts (`VideoShot`); `assemble` joins them with the guide's templates and `clean_*` applies
the validation checklist (quotes, contractions, word count, silent binding) in code, before anything is sent.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field, field_validator

from .rules import (  # noqa: F401  (re-exported as i2v_prompt.<NAME>)
    CLOSING, DEFAULT_SOUND, DIALOGUE_PACING, MAX_WORDS, NO_TEXT_IMAGE, NO_TEXT_POSITIVE, NO_TEXT_SHORT, ONE_SPEAKER_RULE, SILENT_BINDING,
)

# Review 2: the start frame already holds the place and the light; "... matching the starting frame" only dilutes.
_FRAME_MATCH = re.compile(r"(?i),?\s*(?:\b(?:under|in|with)\b[^,.;]*?)?\bmatching the (?:starting|opening|previous|first|start) (?:frame|image|shot)")
# Sentence-start position anchors: two of them in `action` = two people acting at once (review 2: 1 active, 1 passive).
_ANCHOR = re.compile(r"(?i)(?:^|[.;!]\s+)(?:on the (?:far )?(?:left|right)|in the (?:center|centre|middle|back|background|foreground)|"
                     r"in front|at the (?:left|right|back|front))\b")

# Rule 4: "don't" -> "do not" before every apostrophe is dropped.
_CONTRACTIONS = [
    (r"\bcan't\b", "cannot"), (r"\bwon't\b", "will not"), (r"\bshan't\b", "shall not"), (r"\blet's\b", "let us"),
    (r"\b(\w+)n't\b", r"\1 not"), (r"\b(I)'m\b", r"\1 am"), (r"\b(\w+)'re\b", r"\1 are"), (r"\b(\w+)'ll\b", r"\1 will"),
    (r"\b(\w+)'ve\b", r"\1 have"), (r"\b(\w+)'d\b", r"\1 would"),
    (r"\b(it|that|he|she|there|here|what|who|where|how)'s\b", r"\1 is"),
]
_QUOTES = re.compile(r"[\"'“”‘’«»„`]")
# Rule 7: technical parameters do not belong in the words.
_TECH = re.compile(r"(?i)(?:\b(?:vertical|horizontal|portrait|landscape)\s+)?\b(?:9:16|16:9|1:1|4:3|3:4)\b(?:\s*(?:frame|format|aspect(?: ratio)?|video))?"
                   r"|(?:\b(?:in|for|over|lasting)\s+)?\b\d+(?:\.\d+)?\s*(?:-|\s)?(?:seconds?|secs?|s)\b(?:\s+(?:long|clip|video))?"
                   r"|\b(?:4k|8k|1080p|720p|60\s*fps|24\s*fps|30\s*fps)\b")


def _same_case(old: str, new: str) -> str:
    return new[0].upper() + new[1:] if old[:1].isupper() and new else new


def clean_text(text: str | None) -> str:
    """Apostrophe contractions expanded, quotes removed, technical numbers removed, spaces normalised."""
    t = " ".join(str(text or "").split())
    if not t:
        return ""
    t = t.replace("’", "'").replace("‘", "'")
    for pat, rep in _CONTRACTIONS:
        t = re.sub(pat, lambda m, rep=rep: _same_case(m.group(0), m.expand(rep)), t, flags=re.IGNORECASE)
    t = _QUOTES.sub("", t)
    t = _TECH.sub("", t)
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)
    t = re.sub(r"([,.;:])\1+", r"\1", t)
    t = re.sub(r"^[\s,.;:]+", "", t)
    return " ".join(t.split()).strip(" ,;")


def strip_technical(text: str | None) -> str:
    """Rule 7 only (no aspect / duration / resolution words), for still-image prompts: apostrophes stay, so a
    possessive like "Dad's face" keeps the name the character references are found by."""
    t = _TECH.sub("", " ".join(str(text or "").split()))
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)
    t = re.sub(r"([,.;:])\1+", r"\1", t)
    return re.sub(r"^[\s,.;:]+", "", t).strip(" ,;")


def clean_line(text: str | None) -> str:
    """A spoken line: clean_text, without the final full stop (the template adds one)."""
    return clean_text(text).rstrip(" .")


def word_count(text: str | None) -> int:
    return len(re.findall(r"[\w'-]+", str(text or ""), re.UNICODE))


# A sentence end (. ! ? … or "...") with more words after it.
_SENTENCE_BREAK = re.compile(r"(?:[.!?。！？]+|…)\s*(?=\S)")
# Scripts written without spaces between words (Thai, Lao, Khmer, Myanmar, Japanese, Chinese): there a space
# ends a phrase or a sentence, so "ทอเสร็จแล้วเหรอคะแม่อุ๊ย ความลับเหรอคะ" is two.
_NO_SPACE_SCRIPT = re.compile(r"[\u0E00-\u0EFF\u1000-\u109F\u1780-\u17FF\u3040-\u30FF\u4E00-\u9FFF]")


def line_parts(line: str | None) -> int:
    """How many sentences / phrases a spoken line has (1 for an empty or one-sentence line)."""
    t = clean_line(line)
    if not t:
        return 1
    n = 1 + len(_SENTENCE_BREAK.findall(t))
    if _NO_SPACE_SCRIPT.search(t):
        n = max(n, len(t.split()))
    return n


class Speaker(BaseModel):
    position: str = Field(default="", description="Where the speaker is in the frame, in frame coordinates: "
                          "'frame left', 'frame right' or 'frame center'.")
    visual_tag: str = Field(description="What the camera sees, never a name: 'the little girl in the yellow dress'; "
                            "'The subject' / 'she' / 'he' only when one person is in the frame.")
    voice_style: str = Field(default="", description="Tone and pace, e.g. 'excited, clear'.")
    line: str = Field(description="ONE short sentence of at most 12 words, no quotes or apostrophes.")
    action: str = Field(default="", description="Physical delivery gesture in present tense, e.g. 'leans forward "
                        "slightly'.")
    head_angle: str = Field(default="", description="'three-quarter profile' (default) or 'side profile'. Never "
                            "facing the viewpoint straight on.")
    gaze: str = Field(default="", description="Where the speaker looks, in frame coordinates: 'frame right', 'frame "
                      "left', 'off-screen left', 'off-screen right', or the visual tag of a listener in the frame. "
                      "Empty: the tool picks the side facing the listener (or the opposite frame edge).")
    gaze_level: str = Field(default="", description="'at eye level' (default), 'slightly upward' or 'slightly downward'.")
    character: str | None = Field(default=None, description="Exact character name of the speaker. Never written into the "
                           "video prompt (the model only sees the picture); it picks the character's fixed voice.")


class Listener(BaseModel):
    position: str = Field(default="", description="In frame coordinates: 'frame left', 'frame right', 'frame center'.")
    visual_tag: str = Field(description="e.g. 'the woman in the beige sweater'.")
    silent_action: str = Field(default="", description="A small silent reaction, e.g. 'listening attentively with a "
                               "gentle closed-mouth smile'. The lip lock is added by the tool.")


SHOT_SIZES = ("extreme close-up", "close-up", "medium close-up", "medium shot", "over-the-shoulder", "two-shot",
              "wide shot")


class Beat(BaseModel):
    """One timed part of a clip (a "tiểu cảnh"): its own framing, who it shows, what they do and, at most, one line.
    The program sets the seconds from the lines' length (`beat_times`)."""
    shot: str = Field(description="Framing of this part: 'close-up', 'medium close-up', 'medium shot', "
                      "'over-the-shoulder' (from behind the listener), 'two-shot' or 'wide shot', optionally with "
                      "one slow move ('slow push-in'). A part with a line is a close-up / medium close-up / "
                      "over-the-shoulder of the speaker.")
    subject: str = Field(description="[frame position + visual tag] of who this part shows, e.g. 'frame left, the "
                         "old man in the plaid shirt'. Never a name.")
    action: str = Field(default="", description="1 observable physical beat, present tense ('lowers his gaze', "
                        "'sets the bowl down'); no feelings, no names.")
    speaker: str = Field(default="", description="Visual tag of who speaks in this part (the person the shot shows), "
                         "empty when nobody speaks.")
    line: str = Field(default="", description="The words said in this part: ONE short sentence of at most 12 "
                      "words, no quotation marks, no apostrophes. Empty for a silent part.")
    voice_style: str = Field(default="", description="Tone and pace of the line, e.g. 'warm, slow'.")
    gaze: str = Field(default="", description="Where the speaker looks in frame coordinates ('frame right', "
                      "'off-screen left'), toward the partner.")
    character: str | None = Field(default=None, description="Exact character name of the speaker (never sent to the "
                                  "video model; it picks the voice and the subtitle).")

    def says(self) -> str:
        return clean_line(self.line) if clean_text(self.speaker or self.subject) else ""


BEAT_PAD = 0.7  # seconds around a line inside its part (start + held reaction)
BEAT_SILENT = 1.5  # a silent part (an establishing look, a reaction, a gesture)
BEAT_MIN = 1.0


def beat_need(beat: Beat) -> float:
    """Seconds a part needs: its line at a natural pace plus a short pad, or a fixed short time when silent."""
    from .durations import speech_seconds

    line = beat.says()
    return max(BEAT_MIN, speech_seconds(line) + BEAT_PAD) if line else BEAT_SILENT


def beats_need(beats: list[Beat] | None) -> float:
    return sum(beat_need(b) for b in beats or [])


def beat_times(beats: list[Beat], duration: float) -> list[tuple[int, int]]:
    """Whole-second [start, end) of every part in a `duration`-second clip. Parts get what they need; spare
    seconds go to the last part with a line (that speaker holds the reaction), else to every part; a clip too short is
    shared out in proportion. Every part keeps at least one second."""
    if not beats:
        return []
    total = max(len(beats), int(round(duration)))
    need = [beat_need(b) for b in beats]
    talk = [i for i, b in enumerate(beats) if b.says()]
    spare = total - sum(need)
    if spare > 0:
        # Veo starts the next line right after the previous one, so an earlier part that holds longer than its
        # line puts the reply under the wrong face: the spare seconds go to the last part with a line.
        if talk:
            need[talk[-1]] += spare
        else:
            for i in range(len(beats)):
                need[i] += spare / len(beats)
    else:
        # too tight: the lines lose their pad first (a quick reply is fine), then everything shrinks alike
        pads = {i: min(BEAT_PAD, need[i] - BEAT_MIN) for i in talk}
        room = sum(max(0.0, p) for p in pads.values())
        take = min(-spare, room)
        for i, p in pads.items():
            if room > 0:
                need[i] -= take * max(0.0, p) / room
        if sum(need) > total:
            k = total / sum(need)
            need = [x * k for x in need]
    out, t, acc = [], 0, 0.0
    for i, x in enumerate(need):
        acc += x
        end = total if i == len(need) - 1 else max(t + 1, min(total - (len(need) - 1 - i), int(acc + 0.5)))
        out.append((t, end))
        t = end
    return out


def _ts(sec: int) -> str:
    return f"00:{sec:02d}"


class VideoShot(BaseModel):
    """The parts of one image-to-video prompt (basic formats)."""
    camera: str = Field(default="", description="Shot size, depth of field, ONE continuous camera move and the ending "
                        "framing, e.g. 'Static locked-off medium shot, shallow depth of field'.")
    action: str = Field(default="", description="[position + visual tag] + 1-2 observable physical action beats in "
                        "present tense, mouth closed unless speaking. No names, no static look.")
    environment: str = Field(default="", description="Secondary motion and lighting continuity, e.g. 'curtains sway "
                             "softly under warm daylight matching the starting frame'.")
    audio: str = Field(default="", description="Ambient room tone and SFX tied to the movement. No music.")
    speaker: Speaker | None = Field(default=None, description="Only when someone on screen speaks.")
    listeners: list[Listener] | None = Field(default=None, description="Everyone else visible while someone speaks.")
    beats: list[Beat] | None = Field(default=None, description="Timed parts of the clip (several framings and "
                                     "speakers in one clip); when set they replace camera / action / speaker.")

    @field_validator("beats", mode="before")
    @classmethod
    def _blank_beats(cls, v: object) -> object:
        if isinstance(v, list):
            v = [x for x in v if not (isinstance(x, dict) and not str(x.get("subject") or x.get("action") or
                                                                     x.get("line") or "").strip())]
            return v or None
        return v

    def spoken(self) -> list[tuple[str, str, str, str | None]]:
        """(visual tag of who speaks, line, voice style, character name) in the order said: the parts' lines, or
        the one speaker's."""
        if self.beats:
            return [(_tag(b.speaker or b.subject), " ".join(b.line.split()), clean_text(b.voice_style), b.character)
                    for b in self.beats if b.says()]
        sp = self.speaker
        if sp is not None and clean_line(sp.line):
            return [(_tag(sp.visual_tag), " ".join(sp.line.split()), clean_text(sp.voice_style), sp.character)]
        return []

    @field_validator("listeners", mode="before")
    @classmethod
    def _blank_listeners(cls, v: object) -> object:
        if isinstance(v, list):
            v = [x for x in v if not (isinstance(x, dict) and not str(x.get("visual_tag") or "").strip())]
            return v or None
        return v

    @field_validator("speaker", mode="before")
    @classmethod
    def _blank_speaker(cls, v: object) -> object:
        if isinstance(v, dict) and not str(v.get("line") or "").strip() and not str(v.get("visual_tag") or "").strip():
            return None
        return v

    def is_empty(self) -> bool:
        return not (self.camera.strip() or self.action.strip() or self.speaker or self.beats)


def _sentence(text: str) -> str:
    t = clean_text(text).rstrip(" .")
    return f"{t[0].upper()}{t[1:]}." if t else ""


def _who(position: str, tag: str) -> str:
    """'On the right, the little girl in the pink dress' / 'The subject'."""
    pos, tag = clean_text(position).rstrip(" ,."), clean_text(tag).rstrip(" ,.")
    if pos and tag:
        return f"{pos[0].upper()}{pos[1:]}, {tag}"
    t = pos or tag
    return f"{t[0].upper()}{t[1:]}" if t else ""


# A listener's grin / laugh shows an open mouth, and Veo gives the line to a face it sees talking.
_OPEN_SMILE = [(re.compile(r"(?i)\bgrinning(?:\s+\w+ly)?\b"), "smiling with closed lips"),
               (re.compile(r"(?i)\bgrins?(?:\s+\w+ly)?\b"), "smiles with closed lips"),
               (re.compile(r"(?i)\blaughing(?:\s+\w+ly)?\b"), "smiling with closed lips"),
               (re.compile(r"(?i)\blaughs?(?:\s+\w+ly)?\b"), "smiles with closed lips")]


def _silent(action: str, lock: bool = True, smile: bool = True) -> str:
    """A listener's silent action with the lip lock (`lock`) and open-mouth smiles closed (`smile`)."""
    a = _frame_words(clean_text(action).rstrip(" ."))
    if smile:
        for pat, rep in _OPEN_SMILE:
            a = pat.sub(rep, a)
    if not lock:
        return a
    # an older wording of the lock is replaced by the eyeline guide's one
    a = re.sub(r"(?i),?\s*(?:keeps (?:her|his|their)? ?lips completely closed|listening silently|without speaking)", "", a).strip(" ,")
    if re.search(r"(?i)silent with lips closed", a):
        return a
    a = re.sub(r"(?i),?\s*(?:with\s+)?(?:her|his|their)?\s*(?:lips (?:completely )?closed|closed lips)\b", "", a).strip(" ,")
    lock = SILENT_BINDING
    # no "nodding slightly" when the head already moves, or for a listener who disagrees (a nod would say yes)
    if re.search(r"(?i)\b(?:head|nods?|nodding|shak(?:e|es|ing)|frown\w*|skeptic\w*|sceptic\w*|glar\w*|scowl\w*|"
                 r"defensive\w*|angr\w*|annoyed|doubt\w*|folds?|folding|cross(?:es|ing)? (?:her|his|their) arms)\b", a):
        lock = "remaining completely silent with lips closed"
    return f"{a}, {lock}" if a else lock


# --- eyeline lock (dialogue scenes) -------------------------------------------------------------------------

def frame_side(position: str | None) -> str:
    """'On the left' / 'frame left' / 'left' -> 'left'; right / center likewise; '' when unknown."""
    t = (position or "").lower()
    if re.search(r"\bleft\b", t):
        return "left"
    if re.search(r"\bright\b", t):
        return "right"
    if re.search(r"\b(?:center|centre|middle)\b", t):
        return "center"
    return ""


def _other(side: str) -> str:
    return {"left": "right", "right": "left"}.get(side, "")


def _level(text: str | None) -> str:
    t = (text or "").lower()
    return "slightly upward" if "up" in t else "slightly downward" if "down" in t else "at eye level"


def _head(text: str | None) -> str:
    return "side profile" if "side" in (text or "").lower() else "three-quarter profile"


def _tag(tag: str) -> str:
    return _lower_first(clean_text(tag).rstrip(" ,.")) or "the subject"


def _shot_block(shot: VideoShot) -> tuple[str, str]:
    """Block 1 (locked-off viewpoint + focal length) and the kind: 'single' | 'two' | 'group' | 'ots'."""
    cam = (shot.camera or "").lower()
    n = len(shot.listeners or [])
    if n == 1 and re.search(r"over[- ]the[- ]shoulder|\bots\b", cam):
        return "Static over-the-shoulder medium close-up, unmoving composition.", "ots"
    if n == 0:
        size = "close-up" if re.search(r"(?<!medium )close[- ]up", cam) and "medium" not in cam else "medium close-up"
        return f"Locked-off 85mm {size}, stationary viewpoint.", "single"
    if "wide" in cam or n >= 2:
        size = "wide shot" if "wide" in cam else "medium group shot"
        return f"Locked-off 50mm {size}, stationary viewpoint.", "group"
    return "Locked-off 50mm medium two-shot, stationary viewpoint.", "two"


def _gaze(sp: Speaker, shot: VideoShot, side: str) -> tuple[str, str]:
    """(where the speaker turns: 'left' | 'right', the screen-space gaze clause)."""
    level = _level(sp.gaze_level)
    g = clean_text(sp.gaze).lower()
    listeners = [x for x in shot.listeners or [] if clean_text(x.visual_tag)]
    target = None
    if g and not frame_side(g) and listeners:
        target = next((x for x in listeners if clean_text(x.visual_tag).lower() in g or g in clean_text(x.visual_tag).lower()), None)
    if g and target is None and frame_side(g) in ("left", "right") and "off" not in g:
        target = next((x for x in listeners if frame_side(x.position) == frame_side(g)), None)
    if g and target is None and frame_side(g) in ("left", "right"):
        d = frame_side(g)
        if "off" in g:
            return d, f"holds steady focus toward off-screen {d} {level}"
        return d, f"holds steady focus toward the {d} edge of the frame {level}"
    if target is None and listeners:
        target = listeners[0]
    if target is not None:
        where = frame_side(target.position) or _other(side) or "right"
        d = _other(side) or "right" if where == "center" else where  # a center partner: turn inward, say center
        return d, f"locks gaze onto {_tag(target.visual_tag)} on frame {where} {level}"
    d = _other(side) or "right"
    return d, f"holds steady focus toward the {d} edge of the frame {level}"


def _frame_words(t: str) -> str:
    """'toward the left' -> 'toward frame left' (a bare side is read as the frame's, the guide's coordinates)."""
    return re.sub(r"(?i)\b(toward|towards|to|at)\s+the\s+(left|right)\b(?!\s+(?:edge|of))", r"\1 frame \2", t)


def _gesture(text: str | None) -> str:
    """The delivery gesture without 'as she speaks' (the speech verb comes right after the gaze anchor)."""
    t = _frame_words(clean_text(text).rstrip(" ."))
    return re.sub(r"(?i),?\s*(?:as|while)\s+(?:he|she|they|the \w+)\s+speaks?\b", "", t).strip(" ,")


# Forbidden tokens of the eyeline guide: words about the lens / viewer pull the gaze into the lens, even negated.
_LENS_NEGATIONS = re.compile(
    r"(?i)\b(?:(?:do not|does not|never|avoid(?:s|ing)?|without|no)\s+(?:look(?:s|ing)?\s+(?:at|into|toward)|eye contact with|"
    r"glanc(?:e|es|ing)\s+at|break(?:ing)?)\s+(?:the\s+)?(?:camera|lens|viewer|audience|fourth wall))\b[^,.;]*")
_FORBIDDEN = [
    (re.compile(r"(?i)\b(?:looks?|looking|stares?|staring|gazes?|gazing)\s+(?:directly\s+|straight\s+)?(?:at|into|toward)\s+"
                r"(?:the\s+)?(?:camera|lens|viewer|audience)\b"), "turns to three-quarter profile"),
    (re.compile(r"(?i)\bturns?\s+away\s+from\s+(?:the\s+)?(?:camera|lens|viewer)\b"),
     "rotates 180 degrees showing only the back of head and shoulders"),
    (re.compile(r"(?i)\b(walks?|walking)\s+away\s+from\s+(?:the\s+)?(?:camera|lens|viewer)\b"),
     r"\1 off, rotating 180 degrees to show only the back of head and shoulders"),
    (re.compile(r"(?i)\b(?:dynamic|moving)\s+camera\b"), "steady viewpoint"),
    (re.compile(r"(?i)\bcinematic\s+(shots?)\b"), r"\1"),
    (re.compile(r"(?i)\bcinematic\s*,?\s*"), ""),
    (re.compile(r"(?i)\bthe\s+camera\b"), "the view"),
    (re.compile(r"(?i)\bcameras?\b"), "viewpoint"),
    (re.compile(r"(?i)\b(\d+\s*mm)\s+lens\b"), r"\1"),
    (re.compile(r"(?i)\b(wide[- ]angle|telephoto|macro|anamorphic|portrait)\s+lens\b"), r"\1 view"),
    (re.compile(r"(?i)\s*\blens(?:es)?\b"), ""),
    (re.compile(r"(?i)\s*\b(?:toward|at|to)\s+the\s+(?:viewer|audience)\b"), " toward frame center"),
    (re.compile(r"(?i)\s*\b(?:the\s+)?(?:viewer|audience|fourth wall)s?\b"), ""),
    (re.compile(r"(?i)\b(his|her|their)\s+eyes\s+(?:look|looks|stare|stares|are fixed|fix|fixes)\s+(on|at|toward)\b"),
     r"\1 gaze rests \2"),
]


def veo_safe(text: str) -> str:
    """Remove / replace the eyeline guide's forbidden tokens (camera, lens, viewer, audience, fourth wall,
    cinematic, 'do not look at the camera' ...)."""
    t = _LENS_NEGATIONS.sub("stays in three-quarter profile", text)
    for pat, rep_ in _FORBIDDEN:
        t = pat.sub(rep_, t)
    t = re.sub(r"[ \t]+([,.;:])", r"\1", t)
    t = re.sub(r"([,;])\s*([.;])", r"\2", t)
    t = re.sub(r"\.\s*\.", ".", t)
    t = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), t)  # a word dropped at a start
    return re.sub(r"[ \t]{2,}", " ", t).strip()


BODY_RELATIVE = re.compile(r"(?i)\b(?:to|toward|towards|at|on)\s+(?:his|her|their)\s+(?:left|right)\b|"
                           r"\b(?:his|her|their)\s+(?:left|right)(?!\s+(?:hand|arm|leg|foot|shoulder|side|cheek|ear|eye))\b")


def first_frame_staging(shot: VideoShot, facing: str = "profile") -> str:
    """Eyeline guide, I2V first frame: the speaker already turned in profile toward the partner, every mouth closed
    ('' when the scene has no speaker). facing="camera": the speaker is the main face, turned toward the viewpoint."""
    if shot.beats:  # the opening frame is the first part; the later close-ups need large, distinct faces to copy
        first = shot.beats[0]
        if (len(re.findall(r"(?i)\b(?:left|right|cent(?:er|re))\b", first.subject or "")) > 1
                or re.search(r"(?i)two[- ]shot|group|\band\b", f"{first.shot} {first.subject}")):
            return ("Framing: a medium two-shot close to the camera, everyone seen from the waist up and filling "
                    "the frame, faces large, sharp and easy to tell apart (not a wide street view); every mouth "
                    "closed.")
        return "Framing: close to the camera, the face large and sharp; mouth closed."
    sp = shot.speaker
    if not sp or not clean_line(sp.line):
        return ""
    side = frame_side(sp.position)
    d, _ = _gaze(sp, shot, side)
    where = f"positioned on frame {side} " if side in ("left", "right", "center") else ""
    if facing == "camera":
        return (f"Staging for the dialogue: {_tag(sp.visual_tag)} {where}is the main subject with the largest face, "
                "turned toward the viewpoint (front or three-quarter view), face and mouth clearly visible; everyone "
                "else in the frame with neutral closed lips.")
    if facing == "near":
        return (f"Staging for the dialogue: {_tag(sp.visual_tag)} {where}is nearest with the largest face, turned "
                "slightly three-quarter toward the viewpoint, face and mouth clearly visible, gaze on the listener "
                "just beside the viewpoint; everyone else in soft profile or seen from behind, with neutral closed "
                "lips.")
    return (f"Staging for the dialogue: {_tag(sp.visual_tag)} {where}in {_head(sp.head_angle)}, head turned toward "
            f"frame {d}, gaze held there {_level(sp.gaze_level)}; everyone in the frame with neutral closed lips.")


def _a(phrase: str) -> str:
    return ("an " if phrase[:1].lower() in "aeiou" else "a ") + phrase


def _cap(t: str) -> str:
    return t[0].upper() + t[1:] if t else t


def _end(line: str) -> str:
    """The line with its own ! ? … kept, else a full stop."""
    return line if line[-1:] in "!?…" else f"{line}."


def _with_env(act: str, env: str) -> str:
    """'action, while environment' — but never a second 'while', and nothing when the environment repeats the action."""
    if not env:
        return act
    if not act:
        return env
    if _lower_first(env)[:40] in act.lower():
        return act
    return f"{act}. {_cap(env)}" if re.search(r"(?i)\bwhile\b", act) else f"{act}, while {_lower_first(env)}"


def _audio_line(sound: str, opts: dict | None = None) -> str:
    o = _opts(opts)
    sound = sound or (DEFAULT_SOUND if o["default_sound"] else "")
    parts = [f"Audio: {_cap(sound)}." if sound else "", CLOSING if o["closing"] else ""]
    return " ".join(p for p in parts if p)


# What `assemble` adds, all on by default (the house guide); Storyboard.shot_options() passes the video rules.
SHOT_DEFAULTS: dict[str, bool | str] = {"no_text": "short", "facing": "profile", "locked_camera": True,
                                        "lens_words": True, "listener_silent": True, "closed_smile": True,
                                        "lip_lock": True, "default_sound": True, "closing": True,
                                        "timed_beats": False, "dialogue_pacing": False, "duration": 8}


def _opts(opts: dict | None) -> dict:
    return {**SHOT_DEFAULTS, **(opts or {})}


def environment(text: str | None) -> str:
    """Secondary motion only: the light / frame continuity clause the start frame already holds is dropped."""
    return clean_text(_FRAME_MATCH.sub("", str(text or ""))).rstrip(" .")


def active_people(action: str | None) -> int:
    """How many people the action sentence-starts with a position anchor (each one acts)."""
    return len(_ANCHOR.findall(clean_text(action)))


# Review 1: diffusion models merge "identical" look-alikes into one body; siblings are told apart by hair / clothes.
_IDENTICAL = [
    (re.compile(r"(?i)\bidentical\s+twin\s+(?:sister|brother)?\s*(?:to|of)\s+"), "sister of "),
    (re.compile(r"(?i)\b(two|the)\s+identical\s+twin\s+(girls|boys|sisters|brothers|children|kids)\b"), r"\1 \2 who look alike"),
    (re.compile(r"(?i)\bidentical\s+(twins?|sisters?|brothers?|siblings?|girls|boys)\b"), r"\1 who look alike"),
    (re.compile(r"(?i)\b(looks?|looking)\s+(?:exactly\s+)?identical\b"), r"\1 alike"),
    (re.compile(r"(?i)\b(?:exact|perfect)\s+(?:copy|copies|clone|clones|duplicate)s?\s+of\b"), "similar to"),
    (re.compile(r"(?i)\b(?:the\s+)?(?:exact\s+)?same\s+((?:\w+\s+)?face)\b"), r"a similar \1"),
]


# Google's child-safety filter blocks pictures of children described with an exact age ("age 8", "8-year-old"),
# above all as a full-body shot on a plain studio background. A minor's age becomes "young" (adults keep theirs).
_AGE = re.compile(r"(?i)\b(?:(?:about|around|approximately|roughly|nearly|almost)\s+)?"
                  r"(?:aged?\s+(\d{1,2})\b|(\d{1,2})\s*[- ]\s*(?:years?|yrs?)\s*[- ]\s*old\b|"
                  r"(\d{1,2})\s+years?\s+of\s+age\b)")
# "10 months old", "about 18 months": always a baby
_MONTHS = re.compile(r"(?i),?\s*\b(?:(?:about|around|approximately|roughly|nearly|almost)\s+)?\d{1,2}\s*[- ]?\s*"
                     r"months?(?:\s*[- ]\s*old)?\b")


def child_safe(text: str) -> str:
    """Wording Google's child-safety filter lets through (tested on Flow: "Vietnamese girl, age 8, round cheeks"
    was blocked, "A cheerful Vietnamese schoolgirl ..." passed): a minor's exact age is dropped, girl / boy become
    schoolgirl / schoolboy, and cheek details go. Adults keep their age."""
    minor = False

    def sub(m: re.Match) -> str:
        nonlocal minor
        n = int(next(g for g in m.groups() if g))
        if n >= 18:
            return m.group(0)
        minor = True
        return "young"
    t = _AGE.sub(sub, text)
    if _MONTHS.search(t):
        minor = True
        t = _MONTHS.sub("", t)
    if re.search(r"(?i)\b(?:school(?:girl|boy)|little (?:girl|boy)|child|kid|toddler)\b", t) or minor:
        # tested on Flow: the same child prompt passed without "lively expression" and was blocked with it
        t = re.sub(r"(?i),?\s*\b(?:lively|neutral|playful|innocent|cute|sweet|bright|blank)\s+expression\b", "", t)
    if minor:
        # a baby / toddler girl stays one (not a "schoolgirl")
        t = re.sub(r"(?i)(?<!toddler )(?<!baby )(?<!infant )\b(girl|boy)\b",
                   lambda m: ("S" if m.group(0)[0].isupper() else "s") + "chool" + m.group(1).lower(), t)
        t = re.sub(r"(?i),\s*young\b", "", t)
    # tested on Flow: "A little Vietnamese girl ..." blocked three times, "A cheerful Vietnamese schoolgirl ..." passed
    t = re.sub(r"(?i)\b(?:little|young|small)\s+((?:[A-Z][\w-]*\s+)?)(girl|boy)\b",
               lambda m: f"{m.group(1)}school{m.group(2).lower()}", t)
    t = re.sub(r"(?i)\b(?:round|chubby|rosy|plump|soft)\s+cheeks\b,?\s*", "", t)
    if re.search(r"(?i)\bschool(?:girl|boy)\b|\b(?:child|kid|toddler|baby)\b", t):  # body words on a child
        t = re.sub(r"(?i)\b(?:round\s+)?(?:chubby|plump|pudgy)\s+(face|cheeks|arms|legs|body)\b", r"round \1", t)
        t = re.sub(r"(?i)\b(?:chubby|plump|pudgy),?\s*", "", t)
    t = re.sub(r"(?i)\ban young\b", lambda m: "A young" if m.group(0)[0] == "A" else "a young", t)
    t = re.sub(r"(?i)\byoung,?\s+young\b", "young", t)
    t = re.sub(r"\s+([,.])", r"\1", t)
    return t.rstrip(", ") if not text.rstrip().endswith(",") else t


_MINOR_WORDS = re.compile(r"(?i)\b(?:girl|boy|schoolgirl|schoolboy|child|kid|toddler|baby|infant|teen(?:ager)?|"
                         r"daughter|son|granddaughter|grandson|niece|nephew|preschooler|kindergartener)s?\b")
_ADULT_WORDS = re.compile(r"(?i)\b(?:man|woman|men|women|lady|gentleman|mother|father|mom|dad|grandmother|"
                          r"grandfather|grandma|grandpa|wife|husband|adult)\b")
_SMALL_CHILD = re.compile(r"(?i)\b(?:baby|infant|toddler|newborn|months?\s+old)\b")


#: A sentence of a character description that is about a later scene, not the look in the reference portrait.
_LATER_LOOK = re.compile(
    r"(?i)\b(?:scenes?\b|onwards?\b|later\b|by the end\b|at the end\b|in the (?:final|last|closing|ending)\b|"
    r"from (?:the |that )?\w+(?: \w+)? on\b|after (?:the|that)\b|afterwards\b|eventually\b|until\b)")


def base_look(description: str) -> str:
    """The character's look for the reference portrait: the description without sentences about later scenes
    ("From the dusk scene onward a checked cloth rests on his shoulder; in the final scene ..."). A portrait drawn
    with a later-scene item carries it into every keyframe from the first scene on."""
    parts = re.split(r"(?<=[.!?;])\s+", (description or "").strip())
    kept = [p for p in parts if p and not _LATER_LOOK.search(p)]
    out = " ".join(kept).strip()
    return out if out else (description or "").strip()


def is_minor(description: str) -> bool:
    """A character description of a child: an age under 18, or child words (girl, boy, baby...) and no adult ones.
    "a young woman" or "the boy's father" are adults; "a 15-year-old boy" and "toddler girl" are children."""
    ages = [int(next(g for g in m.groups() if g)) for m in _AGE.finditer(description)]
    if ages:
        return min(ages) < 18
    lead = description.split(",")[0]  # "Vietnamese woman, mother of a toddler" is an adult
    return bool(_MINOR_WORDS.search(lead)) and not _ADULT_WORDS.search(lead)


def child_portrait(description: str, style: str = "") -> str:
    """Reference-picture prompt for a child that Google's child-safety filter lets through (tested on Flow): an
    everyday film still of the child DOING something at home, a natural sentence starting "A cheerful ...", no
    exact age, no body details, no studio "reference image" pose. Babies and toddlers sit and play instead."""
    desc = child_safe(description.strip().rstrip("."))
    # tested on Flow: the opening "A cheerful <child>" passes where a bare descriptor list is blocked
    desc = re.sub(r"(?i)^(?:a|an|the)\s+(?!cheerful\b)", "", desc)
    if not desc.lower().startswith("cheerful"):
        desc = f"cheerful {desc}"
    desc = "A " + desc
    if _SMALL_CHILD.search(description):
        action = "sitting on a soft play mat in a bright, everyday living room, holding a wooden toy"
    else:
        who = ("she" if re.search(r"(?i)\b(?:girl|schoolgirl|daughter|sister|she|her)\b", desc)
               else "he" if re.search(r"(?i)\b(?:boy|schoolboy|son|brother|he|his)\b", desc) else "they")
        action = f"smiling as {who} {'help' if who == 'they' else 'helps'} set the kitchen table in a bright, everyday home"
    base = (f"{desc}, {action}. Medium shot, face clearly visible, fully and casually dressed, softly blurred "
            "background, soft natural light, film still.")
    if style.strip():
        base += f" Style: {style.strip().rstrip('.')}."
    return child_safe(soften_identical(base))


def soften_identical(text: str) -> str:
    """'two identical twin girls' -> 'two girls who look alike' (still pictures of the basic formats)."""
    for pat, rep in _IDENTICAL:
        text = pat.sub(rep, text)
    return text


def _lower_first(t: str) -> str:
    return t[0].lower() + t[1:] if t and not t[:2].isupper() else t


def assemble(shot: VideoShot, *, audio_mode: str | None, language: str | None, narration: str | None = None,
             opts: dict | None = None) -> str:
    """The prompt sent to Flow, from the guide's templates.

    audio_mode "dialogue" with a speaker -> template 2 (one speaker, silent binding for the others);
    "voiceover" with narration -> template 2 with a narrator and everyone on screen silent;
    anything else -> template 1 (the silence said by real sounds, no negatives).
    `opts` turns parts of the guide off (SHOT_DEFAULTS: all on), from the film's video rules."""
    o = _opts(opts)
    safe = veo_safe if o["lens_words"] else (lambda t: t)
    no_text = f" {NO_TEXT_SHORT}" if o["no_text"] not in ("off", "positive") else ""
    camera = _sentence(shot.camera)
    env = environment(shot.environment)
    sound = clean_text(shot.audio).rstrip(" .")
    lang = f" in {language}" if language else ""
    sp = shot.speaker
    if shot.beats:
        return safe(_beats(shot, audio_mode=audio_mode, language=language, env=env, sound=sound, opts=o,
                           no_text=no_text))
    if audio_mode == "dialogue" and sp and clean_line(sp.line):
        text = _dialogue(shot, sp, language=language, env=env, sound=sound, opts=o)
        if line_parts(sp.line) > 1 and any(clean_text(x.visual_tag) for x in shot.listeners or []):
            text = _before_audio(text, ONE_SPEAKER_RULE.format(who=_cap(_tag(sp.visual_tag))))
        if o["dialogue_pacing"] and not o["timed_beats"]:  # timed beats already place the line in a window
            text = _before_audio(text, DIALOGUE_PACING)
        return safe(text)
    if audio_mode == "voiceover" and clean_line(narration):
        voice_style = clean_text(sp.voice_style).rstrip(" .") if sp else ""
        head = (f"A narrator voice-over speaks{lang} in {_a(voice_style or 'calm, warm storytelling')} voice: "
                f"{_end(clean_line(narration))}{no_text}")
        act = clean_text(shot.action).rstrip(" .")
        body = _with_env(act, env)
        parts = [p for p in (camera, _sentence(body), "Everyone in the frame keeps lips closed.",
                             NO_TEXT_POSITIVE if o["no_text"] == "positive" else "") if p]
        return safe(f"{head}\nVisual: {' '.join(parts)}\n{_audio_line(sound, o)}".rstrip())
    act = clean_text(shot.action).rstrip(" .")
    body = _with_env(act, env)
    positive = NO_TEXT_POSITIVE if o["no_text"] == "positive" else ""
    return safe(" ".join(p for p in (camera, _sentence(body), positive, _audio_line(sound, o)) if p))


def _beats(shot: VideoShot, *, audio_mode: str | None, language: str | None, env: str, sound: str, opts: dict,
           no_text: str) -> str:
    """A clip told in timed parts: '[00:00-00:02] Medium shot of ...', '[00:02-00:05] Cut to close-up of ..., who
    says in Thai: ...'. Each line is tied to the one person the part shows; everyone else keeps lips closed.
    The 'single continuous shot' closing is never added here: the parts are cuts on purpose."""
    beats = shot.beats or []
    dur = int(opts.get("duration") or 8)
    times = beat_times(beats, dur)
    lang = f" in {language}" if language else ""
    talk = audio_mode == "dialogue"
    out = [f"One {dur}-second clip of one moment in one place, told in {len(beats)} timed shots that cut between "
           "angles; everyone keeps the face, clothes and place of the starting frame."]
    said: list[str] = []
    for i, (b, (a, z)) in enumerate(zip(beats, times)):
        size = re.sub(r"(?i)\s+of\s+.*$", "", clean_text(b.shot)).rstrip(" .,") or "medium shot"
        subject = clean_text(b.subject).rstrip(" .")
        several = len(re.findall(r"(?i)\b(?:left|right|cent(?:er|re))\b", subject)) > 1
        if several:  # a two-shot / group: the subject already places everyone
            who = ""
            frame = f"{'Cut to ' if i else ''}{size}: {subject}"
        else:
            side = frame_side(subject)
            who = _tag(_POSITION_PREFIX.sub("", subject))
            where = {"left": " on frame left", "right": " on frame right",
                     "center": " in the center of the frame"}.get(side, "")
            frame = f"{'Cut to ' if i else ''}{size} of {who}{where}"
            if i and side in ("left", "right"):  # tie the close-up to one person of the opening frame (batch 28/11:
                # Veo blended the father's face with the son's shirt when the cut named only the tag)
                frame += (f", the same person who is on frame {side} in the opening shot, alone in this shot "
                          "with their own face and clothes")
        act = clean_text(b.action).rstrip(" .")
        if act and who and not _HAS_ACTOR.match(act):  # 'lowers his gaze' -> 'the old man lowers his gaze'
            act = f"{who} {act}"
        act = _sentence(act)
        line = b.says() if talk else ""
        stamp = f"[{_ts(a)}-{_ts(z)}]"
        if line:
            spk = _tag(b.speaker or who or "the speaker")
            style = clean_text(b.voice_style).rstrip(" .")
            gaze = clean_text(b.gaze).rstrip(" .")
            look = f", three-quarter profile, gaze toward {gaze}" if gaze else ", three-quarter profile"
            voice = f" in {_a(style)} voice" if style else ""
            out.append(f"{stamp} {_cap(frame)}{look}. {act + ' ' if act else ''}{_cap(spk)} speaks{lang}{voice}, "
                       f"mouth clearly visible: {_end(line)} Then {spk} closes the mouth and holds the reaction.")
            said.append(f"{_ts(a)} {spk}")
        else:
            out.append(f"{stamp} {_cap(frame)}. {act + ' ' if act else ''}Nobody speaks, lips closed.".rstrip())
    if env:
        out.append(_sentence(env))
    if talk and said:
        out.append(f"Speakers in order: {'; '.join(said)}. Each line is said once, only by that person; nobody "
                   "else says any words.")
    if no_text.strip():
        out.append(no_text.strip())
    sound = sound or (DEFAULT_SOUND if opts.get("default_sound", True) else "")
    if sound:
        out.append(f"Audio: {_cap(sound)}.")
    return " ".join(p for p in out if p)


_HAS_ACTOR = re.compile(r"(?i)^(?:the|a|an|he|she|they|both|his|her|their|everyone|nobody|frame|on)\b")
_POSITION_PREFIX = re.compile(r"(?i)^\s*(?:on\s+)?(?:the\s+)?(?:frame\s+)?(?:left|right|cent(?:er|re))"
                              r"(?:\s+of\s+the\s+frame)?\s*,?\s*")


def _before_audio(text: str, sentence: str) -> str:
    """`sentence` put before the prompt's Audio line (or its closing sentence), else at the end."""
    for mark in ("Audio:", CLOSING):
        at = text.find(mark)
        if at >= 0:
            head = text[:at].rstrip()
            return f"{head} {sentence} {text[at:]}" if head else f"{sentence} {text[at:]}"
    return f"{text.rstrip()} {sentence}"


#: A speaker the shot keeps turned away from the viewer.
FROM_BEHIND = re.compile(r"(?i)\bfrom behind\b|\bback view\b|\bback to (?:us|the (?:viewer|viewpoint|camera))\b")


def _dialogue(shot: VideoShot, sp: Speaker, *, language: str | None, env: str, sound: str,
              opts: dict | None = None) -> str:
    """The eyeline guide's 5 blocks: [1 locked-off viewpoint + focal length] [2 identity + frame position]
    [3 head angle + screen-space gaze anchor] [4 speech verb, tone, line] [5 lip lock + listeners]."""
    o = _opts(opts)
    block1, kind = _shot_block(shot)
    if not o["locked_camera"]:  # the scene's own camera sentence instead of the locked-off viewpoint
        block1 = _sentence(shot.camera)
    facing = o["facing"]
    no_text = f" {NO_TEXT_SHORT}" if o["no_text"] not in ("off", "positive") else ""
    lip_lock = o["lip_lock"]
    # Veo 3.1 timestamps: the line in a window, then a silent tail (replaces the lip-lock sentence)
    dur = int(o.get("duration") or 8)
    talk = max(3, dur - 3)
    timed = bool(o.get("timed_beats"))
    t_say = f"[00:00-00:{talk:02d}] " if timed else ""
    side = frame_side(sp.position)
    tag = _tag(sp.visual_tag)
    d, gaze = _gaze(sp, shot, side)
    style = clean_text(sp.voice_style).rstrip(" .")
    lang = f" in {language}" if language else ""
    speech = f"speaking{lang} in {_a(style)} voice" if style else f"speaking{lang}"
    line = _end(clean_line(sp.line))
    gesture = _gesture(sp.action)
    listeners = [x for x in shot.listeners or [] if clean_text(x.visual_tag)]
    out: list[str] = []
    if FROM_BEHIND.search(f"{sp.head_angle or ''} {sp.visual_tag or ''}"):
        # A speaker staged with their back to us: "turns head toward frame ..." made Veo show the face.
        pos = f"Positioned on frame {side}, " if side else ""
        if block1:
            out.append(block1)
        out.append(f"{t_say}{pos}{tag} {gesture + ', then ' if gesture else ''}keeps facing away with the face hidden "
                   f"for the whole shot, the head never turning around, {speech}: {line}{no_text}")
        for lst in listeners:
            lside = frame_side(lst.position)
            where = f"On frame {lside}, " if lside else ""
            out.append(_sentence(f"{where}{_tag(lst.visual_tag)} "
                                 f"{_silent(lst.silent_action, o['listener_silent'], o['closed_smile'])}"))
    elif facing in ("camera", "near"):  # the speaker's mouth clearly visible; listeners turn to the speaker
        pos = f"Positioned on frame {side}, " if side else ""
        if block1:
            out.append(block1)
        face = ("faces the viewpoint with face and mouth clearly visible" if facing == "camera" else
                "turns slightly three-quarter toward the viewpoint with face and mouth clearly visible, gaze on the "
                "listener just beside the viewpoint")
        out.append(f"{t_say}{pos}{tag} {gesture + ', then ' if gesture else ''}{face}, {speech}: {line}{no_text}")
        if timed:
            out.append(f"[00:{talk:02d}-00:{dur:02d}] {tag} stops talking, lips closed" + ("; the others react silently." if listeners else "."))
        elif lip_lock:
            out.append(f"After finishing the line, {tag} closes mouth.")
        for lst in listeners:
            lside = frame_side(lst.position)
            where = f"On frame {lside}, " if lside else ""
            out.append(_sentence(f"{where}{_tag(lst.visual_tag)} turns toward {tag}, "
                                 f"{_silent(lst.silent_action, o['listener_silent'], o['closed_smile'])}"))
    elif kind == "ots":
        lst = listeners[0]
        lside = frame_side(lst.position) or _other(side) or "left"
        out.append(f"{block1 + ' ' if block1 else ''}Softly out-of-focus in foreground {lside} is the shoulder of "
                   f"{_tag(lst.visual_tag)} seen from behind; exactly two people present in the scene.")
        pos = f"Positioned on frame {side or _other(lside)} facing forward-{lside}"
        out.append(f"{t_say}{pos}, {tag} {gesture + ', then ' if gesture else ''}tilts head {_level(sp.gaze_level)} and locks gaze "
                   f"onto the position of {_tag(lst.visual_tag)} at foreground {lside}, {speech}: {line}{no_text}")
        if timed:
            out.append(f"[00:{talk:02d}-00:{dur:02d}] {tag} stops talking, lips closed, keeping that exact eyeline.")
        elif lip_lock:
            out.append(f"After finishing the line, {tag} closes mouth while maintaining that exact eyeline.")
    else:
        if kind == "two":
            out.append("Characters face and look only at each other throughout the scene.")
        out.append(block1)
        pos = f"Positioned on frame {side} in {_head(sp.head_angle)}, " if side else f"In {_head(sp.head_angle)}, "
        out.append(f"{t_say}{pos}{tag} {gesture + ', then ' if gesture else ''}turns head toward frame {d} and {gaze}, "
                   f"{speech}: {line}{no_text}")
        if timed:
            out.append(f"[00:{talk:02d}-00:{dur:02d}] {tag} stops talking, lips closed, keeping that exact eyeline" +
                       ("; the others react silently." if listeners else "."))
        elif lip_lock:
            out.append(f"After finishing the line, {tag} closes mouth while maintaining that exact eyeline.")
        for lst in listeners:
            lside = frame_side(lst.position)
            where = f"On frame {lside}, " if lside else ""
            # every listener faces the speaker: toward the speaker's side, or toward the center from a side
            if side in ("left", "right") and lside != side:
                toward = side
            elif lside in ("left", "right"):
                toward = _other(lside)
            else:
                toward = _other(d)
            many = re.search(r"(?i)\b(?:two|three|four|both|children|kids|people|family|girls|boys|twins|sisters|brothers)\b",
                             clean_text(lst.visual_tag))
            faces = f" face{'' if many else 's'} frame {toward}," if toward else ""
            out.append(_sentence(f"{where}{_tag(lst.visual_tag)}{faces} "
                                 f"{_silent(lst.silent_action, o['listener_silent'], o['closed_smile'])}"))
    if env:
        out.append(_sentence(env))
    if o["no_text"] == "positive":
        out.append(NO_TEXT_POSITIVE)
    out.append(_audio_line(sound, o))
    return " ".join(p for p in out if p)


def axis_breaks(shots: list[tuple[str, VideoShot]]) -> dict[str, str]:
    """Eyeline guide check 5, the 180-degree axis: in consecutive dialogue scenes with different speakers (shot /
    reverse shot), one speaker is on frame left looking right and the other on frame right looking left.
    {scene id: why} for the second scene of a pair that breaks it."""
    out: dict[str, str] = {}
    prev: tuple[str, Speaker, str, str] | None = None  # (id, speaker, side, gaze direction)
    for sid, shot in shots:
        sp = shot.speaker
        if not sp or not clean_line(sp.line):
            prev = None
            continue
        side = frame_side(sp.position)
        d, _ = _gaze(sp, shot, side)
        if prev is not None and clean_text(sp.visual_tag).lower() != clean_text(prev[1].visual_tag).lower():
            if side in ("left", "right") and side == prev[2]:
                out[sid] = (f"speaker on frame {side} like the previous speaker ({prev[0]}): the reply must be on frame "
                            f"{_other(side)}")
            elif d == prev[3]:
                out[sid] = (f"speaker looks toward frame {d} like the previous speaker ({prev[0]}): the reply must "
                            f"look toward frame {_other(d)}")
        prev = (sid, sp, side, d)
    return out


_TAG_FILLER = {"the", "a", "an", "in", "with", "on", "of", "and", "frame", "left", "right", "center", "centre"}


def _tags_alike(a: str | None, b: str | None) -> bool:
    """Two visual tags that would not tell the people apart: the same words, or one's words inside the other's
    (Replicate: characters described alike swap lines)."""
    wa = {w for w in re.findall(r"[a-z]+", clean_text(a).lower()) if w not in _TAG_FILLER}
    wb = {w for w in re.findall(r"[a-z]+", clean_text(b).lower()) if w not in _TAG_FILLER}
    if not wa or not wb:
        return False
    return wa <= wb or wb <= wa


def warnings(shot: VideoShot, *, audio_mode: str | None, narration: str | None, names: list[str]) -> list[str]:
    """What breaks the guide (Vietnamese, for the editor and `filmmaker check`). Quotes, contractions, technical
    numbers and silent binding are fixed by `assemble`, so only what code cannot fix is reported."""
    out: list[str] = []
    if not clean_text(shot.camera):
        out.append("Thiếu máy quay (cỡ cảnh + một chuyển động máy).")
    if not clean_text(shot.action) and not (shot.speaker and clean_text(shot.speaker.action)):
        out.append("Thiếu hành động (1–2 nhịp hành động nhìn thấy được).")
    sp = shot.speaker
    line = clean_line(sp.line) if sp else ""
    if audio_mode == "dialogue" and sp and line:
        if word_count(line) > MAX_WORDS:
            out.append(f"Câu thoại {word_count(line)} từ (tối đa {MAX_WORDS}): hãy rút gọn hoặc tách sang cảnh khác.")
        if line_parts(line) > 1 and shot.listeners:
            out.append(f"Câu thoại có {line_parts(line)} câu/vế: Veo dễ cho người nghe nói vế sau. Prompt đã dặn chỉ "
                       "một người nói; tốt nhất viết thành một câu liền hoặc tách sang cảnh khác.")
        if not clean_text(sp.visual_tag):
            out.append("Người nói thiếu đặc điểm nhận dạng (vị trí + ngoại hình).")
        if len(shot.listeners or []) and not clean_text(sp.position):
            out.append("Có nhiều người trong khung hình: người nói cần vị trí (ví dụ On the right).")
        alike = [x.visual_tag for x in shot.listeners or [] if _tags_alike(sp.visual_tag, x.visual_tag)]
        if alike:
            out.append(f"Người nói và người nghe được tả gần giống nhau ({clean_text(alike[0])}): Veo dễ giao nhầm câu; "
                       "thêm đặc điểm khác hẳn (màu áo, tóc, tuổi).")
    if audio_mode == "voiceover" and clean_line(narration) and word_count(clean_line(narration)) > MAX_WORDS:
        out.append(f"Lời thuyết minh {word_count(clean_line(narration))} từ (tối đa {MAX_WORDS}).")
    many = bool(sp and shot.listeners)
    talking = audio_mode == "dialogue" and bool(sp and line)  # then `action` is not sent (speaker + listeners are)
    if not talking and active_people(shot.action) >= 2:
        out.append("Nhiều người cùng hành động trong một clip: để 1 người chủ động, người kia chỉ phản ứng nhẹ "
                   "(tay + đồ vật nhỏ dễ biến dạng).")
    if talking and re.search(r"(?i)\b(?:gasps?|giggles?|giggling|laugh(?:s|ter|ing)?|cheers?|chatter|murmurs?|screams?|squeals?)\b",
                             shot.audio or ""):
        out.append("Cảnh có người nói mà âm thanh có tiếng người khác (cười, thở hắt…): Veo có thể giao câu thoại nhầm người.")
    if re.search(r"(?i)\b(?:no|without)\s+(?:music|dialogue|speech|voices?|talking)\b", shot.audio or ""):
        out.append("Âm thanh có câu phủ định (no music / no dialogue): hãy tả im lặng bằng âm thanh thật.")
    beats = len(re.findall(r"\b(?:then|before|after that|afterwards|finally)\b", shot.action or "", re.IGNORECASE))
    if beats >= 2:
        out.append("Hành động có vẻ quá nhiều nhịp: giữ 1–2 hành động mỗi clip để mặt không biến dạng.")
    texts = [shot.camera, shot.action, shot.environment, sp.visual_tag if sp else "", sp.action if sp else "",
             *[f"{x.visual_tag} {x.silent_action}" for x in shot.listeners or []]]
    blob = " ".join(t or "" for t in texts)
    used = [n for n in names if n.strip() and re.search(rf"\b{re.escape(n.strip())}\b", blob, re.IGNORECASE)]
    if used:
        out.append(f"Prompt video gọi tên riêng ({', '.join(used)}): Veo chỉ thấy ảnh, hãy dùng vị trí + ngoại hình.")
    if talking:
        said = " ".join(t or "" for t in (sp.action, sp.gaze, *[x.silent_action for x in shot.listeners or []]))
        if BODY_RELATIVE.search(said):
            out.append("Hướng nhìn theo cơ thể nhân vật (his/her left/right): hãy dùng tọa độ khung hình "
                       "(frame left/right, off-screen left/right).")
        if re.search(r"(?i)\beyes\b", said):
            out.append("Cảnh thoại nên tả ánh nhìn bằng gaze/focus thay vì “eyes” (dễ làm mắt nhìn thẳng ống kính).")
        if not frame_side(sp.position):
            out.append("Người nói chưa có vị trí trên khung hình (frame left / frame right).")
        size = re.search(r"(?i)\b(?:extreme\s+)?close[- ]?up|\b(?:waist|chest|knees?)[- ]up\b|\bclose two[- ]shot\b",
                         shot.camera or "")
        if size and _shot_block(shot)[1] == "two":
            out.append(f"Camera ghi cỡ cảnh “{size.group(0)}” nhưng prompt video cảnh hai người luôn là “medium "
                       "two-shot”: cỡ khung thật do keyframe quyết định (sửa image_prompt).")
    if many and any(re.search(r"(?:^|[.;]\s*)(?:he|she)\b", (t or "").strip(), re.IGNORECASE)
                    for t in (shot.action, sp.visual_tag if sp else "", *[x.visual_tag for x in shot.listeners or []])):
        out.append("Cảnh nhiều người: tránh he/she mơ hồ, dùng vị trí + ngoại hình.")
    return out
