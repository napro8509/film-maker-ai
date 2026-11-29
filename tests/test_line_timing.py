"""Scenes sized and cut to their spoken line (Thai batch 26-27/11: short lines in long clips left actors idle)."""

from filmmaker import durations, editor
from filmmaker.editor import ClipInfo, EditPlan, ClipEdit, line_trims, sanitize
from filmmaker.storyboard import Storyboard


def _info(sid, d, speech=None):
    return ClipInfo(id=sid, path=f"/x/{sid}.mp4", duration=d, has_audio=True, speech=speech)


def test_speech_seconds_by_script():
    assert 1.5 < durations.speech_seconds("แม่ไม่เคยลืมลูกเลยนะ") < 3.5  # Thai: by characters
    assert durations.speech_seconds("Con về rồi đây mẹ ơi") < 2.5  # Vietnamese: by syllables
    assert 3 < durations.speech_seconds("I never forgot you, not for a single day.") < 4
    assert durations.speech_seconds("") == 0


def test_fit_to_line_picks_shortest_that_holds_it():
    assert durations.fit_to_line(1.5, [4, 6, 8]) == 4
    assert durations.fit_to_line(3.5, [4, 6, 8]) == 6
    assert durations.fit_to_line(5.0, [4, 6, 8]) == 8
    assert durations.fit_to_line(20, [4, 6, 8]) == 8


class _Meta:
    def durations(self, model):
        return [4, 6, 8] if model == "veo-lite" else None


def _sb(model="veo-lite"):
    return Storyboard.model_validate({
        "title": "t", "model": model,
        "characters": [{"name": "Mae", "description": "an old woman"}],
        "scenes": [
            {"id": "s01", "prompt": "Mae looks up.", "duration": 8,
             "dialogue": [{"character": "Mae", "line": "ลูกกลับมาแล้ว"}]},
            {"id": "s02", "prompt": "Rain on the window.", "duration": 8},
        ]})


def test_new_storyboard_sizes_dialogue_scenes_only_and_turns_on_pacing():
    sb = durations.round_new_storyboard(_sb(), _Meta())
    assert sb.scenes[0].duration == 4  # a short line: 4 s
    assert sb.scenes[1].duration == 8  # no words: as written
    assert sb.rule("video", "dialogue_pacing") is True
    assert "line starts right away" in sb.performance(sb.scenes[0])


def test_models_without_durations_are_left_alone():
    sb = durations.round_new_storyboard(_sb("muse"), _Meta())
    assert sb.scenes[0].duration == 8


def test_pacing_rule_is_off_for_old_films_and_out_of_the_fingerprint():
    sb = _sb()
    before = sb.scene_fingerprint(sb.scenes[0])
    assert "line starts right away" not in sb.performance(sb.scenes[0])
    sb.prompt_rules = {"video": {"dialogue_pacing": True}}
    assert "line starts right away" in sb.performance(sb.scenes[0])
    assert sb.scene_fingerprint(sb.scenes[0]) == before  # finished scenes do not go stale


def test_line_trims_muse_late_start():
    ts, te = line_trims(10.0, [3.4, 6.6])
    assert ts == 3.0 and te == 2.4


def test_line_trims_keeps_a_minimum_and_never_cuts_a_tiny_gap():
    ts, te = line_trims(8.0, [0.5, 1.7])
    assert ts == 0.0 and 8 - ts - te >= editor.LINE_MIN_KEEP
    ts, te = line_trims(4.0, [1.0, 1.5])
    assert abs((4 - ts - te) - editor.LINE_MIN_KEEP) < 1e-6
    assert line_trims(8.0, []) is None and line_trims(8.0, None) is None


def test_sanitize_cuts_rules_and_ai_plans_to_the_line_but_not_manual():
    infos = {"s01": _info("s01", 10.0, [3.4, 6.6]), "s02": _info("s02", 8.0)}
    order = ["s01", "s02"]
    for source in ("rules", "ai"):
        plan = sanitize(EditPlan(clips=[ClipEdit(id="s01", trim_end=0.4)], source=source), infos, order)
        c = {c.id: c for c in plan.clips}
        assert c["s01"].trim_start == 3.0 and c["s01"].trim_end == 2.4
        assert c["s02"].trim_start == 0 and c["s02"].trim_end == 0  # no line measured: untouched
    manual = sanitize(EditPlan(clips=[ClipEdit(id="s01", trim_end=0.4)], source="manual"), infos, order)
    assert manual.clips[0].trim_start == 0 and manual.clips[0].trim_end == 0.4


def test_sanitize_never_cuts_into_the_line():
    infos = {"s01": _info("s01", 8.0, [1.0, 6.5])}
    plan = sanitize(EditPlan(clips=[ClipEdit(id="s01", trim_start=3.0, trim_end=3.0)], source="ai"), infos, ["s01"])
    c = plan.clips[0]
    assert c.trim_start <= 0.9 and 8.0 - c.trim_end >= 6.7


def test_basic_films_get_the_pacing_sentence_too():
    from filmmaker import i2v_prompt
    from filmmaker.i2v_prompt import VideoShot

    shot = VideoShot.model_validate({"camera": "medium close-up", "action": "she looks up",
                                     "speaker": {"visual_tag": "the young woman", "line": "ลูกกลับมาแล้ว"}})
    off = i2v_prompt.assemble(shot, audio_mode="dialogue", language="Thai")
    on = i2v_prompt.assemble(shot, audio_mode="dialogue", language="Thai", opts={"dialogue_pacing": True})
    assert "line starts right away" not in off and "line starts right away" in on
    timed = i2v_prompt.assemble(shot, audio_mode="dialogue", language="Thai",
                                opts={"dialogue_pacing": True, "timed_beats": True})
    assert "line starts right away" not in timed
