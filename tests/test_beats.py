"""Scenes told in timed parts (video_shot.beats): two-shot, then a close-up of each speaker, one line each."""

from filmmaker import basic_planner, durations, editor, i2v_prompt
from filmmaker.i2v_prompt import Beat, VideoShot, beat_times
from filmmaker.qc import scene_lines
from filmmaker.storyboard import Storyboard

FATHER = "the old man in the grey shirt"
SON = "the young man in the blue polo"
BEATS = [
    {"shot": "two-shot", "subject": f"frame center, {FATHER} and {SON}", "action": "the old man sets down his cup"},
    {"shot": "close-up", "subject": f"frame left, {FATHER}", "speaker": FATHER, "line": "พ่อภูมิใจในตัวลูกนะ",
     "character": "Pho", "gaze": "frame right"},
    {"shot": "close-up", "subject": f"frame right, {SON}", "speaker": SON, "line": "ขอบคุณครับพ่อ",
     "character": "Luk", "gaze": "frame left"},
]


def _sb(**scene):
    return Storyboard.model_validate({
        "title": "t", "format": "clip", "audio": "dialogue", "dialogue_language": "Thai",
        "subtitle_language": "Thai", "model": "veo-lite",
        "characters": [{"name": "Pho", "description": "old man", "voice": "elderly male, low"},
                       {"name": "Luk", "description": "young man", "voice": "young male, bright"}],
        "scenes": [{"id": "s01", "mode": "keyframe", "image_prompt": "Pho and Luk at a table", "prompt": ".",
                    "video_shot": {"audio": "quiet kitchen", "beats": BEATS}, **scene}]})


def test_beat_times_fill_the_clip_in_whole_seconds():
    beats = [Beat.model_validate(b) for b in BEATS]
    t = beat_times(beats, 8)
    assert t[0][0] == 0 and t[-1][1] == 8
    assert all(b > a for a, b in t) and all(t[n][1] == t[n + 1][0] for n in range(len(t) - 1))
    assert beat_times(beats, 10)[-1][1] == 10  # Muse
    assert beat_times([Beat(shot="close-up", subject="frame left, x")] * 9, 4)[-1][1] == 9  # >= 1 s each
    quick = [Beat.model_validate(b) for b in (BEATS[0], {**BEATS[1], "line": "พ่อมาแล้ว"}, BEATS[2])]
    assert beat_times(quick, 8)[1] == (2, 3)  # a short early line is cut on time; the last speaker holds


def test_prompt_is_timed_and_names_every_speaker():
    sb = _sb(duration=8)
    s = sb.scenes[0]
    p = sb.for_flow_video(sb.video_prompt(s), s)
    assert "[00:00-00:02]" in p and "[00:05-00:08]" in p
    assert f"Cut to close-up of {FATHER} on frame left" in p
    assert f"{i2v_prompt._cap(SON)} speaks in Thai" in p and "ขอบคุณครับพ่อ" in p
    assert "Speakers in order: 00:02" in p
    assert "no scene cuts" not in p  # the parts are cuts on purpose
    assert f"{i2v_prompt._cap(FATHER)}'s voice: elderly male, low." in p
    assert "Pho" not in sb.video_prompt(s)  # names never reach the video model
    assert "the same person who is on frame right in the opening shot, alone in this shot" in p
    assert "medium two-shot close to the camera" in sb.image_prompt(s)  # large faces for the close-ups to copy


def test_lines_drive_subtitles_qc_and_duration():
    sb = _sb()
    s = sb.scenes[0]
    assert s.narration == "พ่อภูมิใจในตัวลูกนะ\nขอบคุณครับพ่อ"
    assert [x[1] for x in scene_lines(sb, s)] == ["พ่อภูมิใจในตัวลูกนะ", "ขอบคุณครับพ่อ"]

    class Meta:
        def durations(self, m):
            return [4, 6, 8]

    durations.round_new_storyboard(sb, Meta())
    assert s.duration == 8  # set-up + two lines need ~7 s


def test_editor_keeps_the_setup_and_times_each_subtitle():
    sb = _sb(duration=8)
    info = editor.ClipInfo(id="s01", path="x", duration=8.0, has_audio=True, speech=[0.0, 6.3])
    plan = editor.sanitize(editor.EditPlan(source="rules"), {"s01": info}, ["s01"])
    assert plan.clips[0].trim_start == 0
    rows = editor.subtitle_entries(sb, plan, {"s01": info})
    assert [r[2] for r in rows] == ["พ่อภูมิใจในตัวลูกนะ", "ขอบคุณครับพ่อ"]
    assert rows[0][1] <= rows[1][0]


def test_srt_files_time_each_line_under_its_part(tmp_path):
    from filmmaker.assemble import write_subtitle_tracks

    sb = _sb(duration=8)
    info = editor.ClipInfo(id="s01", path="x", duration=8.0, has_audio=True, speech=[0.0, 6.3])
    plan = editor.sanitize(editor.EditPlan(source="rules"), {"s01": info}, ["s01"])
    out = tmp_path / "final.mp4"
    tracks = write_subtitle_tracks(sb, editor.subtitle_times(plan, {"s01": info}), out, log=lambda *_: None,
                                   split=editor.line_splitter(sb, plan, {"s01": info}))
    srt = tracks["th"].read_text(encoding="utf-8")
    assert srt.count("-->") == 2 and "\n2\n" in srt  # one entry per line, not both at once


def test_planner_checks_the_parts():
    names = ["Pho", "Luk"]
    ok = VideoShot.model_validate({"beats": BEATS})
    assert basic_planner.beat_problems(ok, names) == []
    long_line = "พ่อภูมิใจในตัวลูกมากที่สุดในโลกเลยนะลูกรักของพ่อ"
    bad = VideoShot.model_validate({"beats": [
        {"shot": "wide shot", "subject": "frame center, the street"},
        {"shot": "medium shot", "subject": f"frame left, {FATHER}", "speaker": FATHER, "line": "Pho says hello"},
        {"shot": "close-up", "subject": "Pho", "speaker": "Pho", "line": long_line},
        {"shot": "close-up", "subject": f"frame right, {SON}", "speaker": SON, "line": long_line},
    ]})
    found = " | ".join(basic_planner.beat_problems(bad, names))
    assert "a clip lasts at most 8 s" in found
    assert "part 2: a part with a line must be a close-up" in found
    assert "part 3: `subject` must start with the frame position" in found
    assert "part 3 uses the name(s) Pho" in found
    assert "part 1: a wide shot only as a short first part with a clear action" in found


def test_a_line_in_the_two_shot_moves_to_a_close_up_of_the_speaker():
    wide = {"shot": "medium two-shot", "subject": f"frame left {FATHER}, frame right {SON}",
            "action": "the old man in the grey shirt shakes his head", "speaker": FATHER,
            "line": "ทำไมไม่โทรบอกพ่อ", "gaze": "frame right", "character": "Pho"}
    out = basic_planner.split_wide_lines([wide, BEATS[2]])
    assert [b["shot"] for b in out] == ["medium two-shot", "close-up", "close-up"]
    assert out[0]["line"] == "" and out[0]["action"] == wide["action"]
    assert out[1]["subject"] == f"frame left, {FATHER}" and out[1]["line"] == "ทำไมไม่โทรบอกพ่อ"
    assert out[1]["character"] == "Pho"
    assert basic_planner.beat_problems(VideoShot.model_validate({"beats": out}), ["Pho", "Luk"]) == []
    assert basic_planner.split_wide_lines(BEATS) == BEATS  # close-ups with lines are left alone


def test_draft_scene_with_beats_becomes_a_storyboard_scene():
    draft = {"title": "t", "characters": [{"name": "Pho", "description": "old man"}],
             "scenes": [{"id": "s01", "image_prompt": "Pho at a table", "camera": "two-shot", "action": "",
                         "beats": BEATS, "speaker": {"visual_tag": FATHER, "line": "ignored"}}]}
    sb = basic_planner._to_storyboard(draft, fmt="clip", audio="dialogue", visual="realistic", style="",
                                      genres=[], aspect="9:16", language="Thai")
    shot = sb.scenes[0].video_shot
    assert shot.speaker is None and len(shot.beats) == 3
    assert sb.scenes[0].narration.split("\n") == ["พ่อภูมิใจในตัวลูกนะ", "ขอบคุณครับพ่อ"]


def test_single_speaker_scenes_are_unchanged():
    shot = VideoShot.model_validate({"camera": "medium close-up", "action": "she looks up",
                                     "speaker": {"visual_tag": "the young woman", "line": "ลูกกลับมาแล้ว"}})
    p = i2v_prompt.assemble(shot, audio_mode="dialogue", language="Thai")
    assert "[00:" not in p and shot.spoken()[0][1] == "ลูกกลับมาแล้ว"
