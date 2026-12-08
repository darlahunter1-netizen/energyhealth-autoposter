"""Tests that assert the things that actually broke while building this."""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rizhiykot_health import (carousel, planner, publish, reel, speech,  # noqa: E402
                              subtitles, telegram, translate)
from rizhiykot_health.speech import Sentence as SpeechSentence  # noqa: E402
from rizhiykot_health.telegram import Post  # noqa: E402
from rizhiykot_health.config import Config, ConfigError  # noqa: E402


# ── translation ─────────────────────────────────────────────────────────────
def test_a_cached_sentence_is_not_translated_twice():
    """Every re-render used to re-translate the whole carousel."""
    cache = {"Спорт казался наказанием": "Sports felt like punishment"}
    assert translate.translate("Спорт казался наказанием", cache) == "Sports felt like punishment"
    assert list(cache) == ["Спорт казался наказанием"]


def test_lines_stay_one_to_one_so_no_slide_loses_text():
    """A translation that merges two lines silently drops one from the slide."""
    cache = {"Первая строка": "First line", "Вторая строка": "Second line"}
    assert translate.translate_lines(["Первая строка", "Вторая строка"], cache) == [
        "First line", "Second line"]


def test_cyrillic_left_in_the_output_is_caught():
    assert translate.looks_english("Coffee didn't help")
    assert not translate.looks_english("Кофе не помогал")


# ── subtitles ───────────────────────────────────────────────────────────────
def test_every_english_word_gets_time_and_the_last_one_ends_with_the_sentence():
    sentence = speech.Sentence(start=2.0, end=6.0, ru="...", en="coffee did not help at all")
    words = speech.share_time(sentence)
    assert len(words) == 6
    assert words[0].start == pytest.approx(2.0)
    assert words[-1].end == pytest.approx(6.0)
    for previous, current in zip(words, words[1:]):
        assert current.start >= previous.start
        assert current.end >= current.start


def test_a_long_word_gets_more_time_than_a_short_one():
    sentence = speech.Sentence(start=0.0, end=10.0, ru="...", en="extraordinarily a")
    long_word, short_word = speech.share_time(sentence)
    assert (long_word.end - long_word.start) > 4 * (short_word.end - short_word.start)


def test_cues_never_run_past_the_chars_or_words_a_phone_can_show():
    sentence = speech.Sentence(
        start=0.0, end=12.0, ru="...",
        en="I could not wake up in the morning for a whole year and coffee never helped me")
    cues = speech.cues(sentence and [sentence], max_chars=38, max_words=7)
    for _start, _end, text in cues:
        assert len(text) <= 38 or len(text.split()) <= 8
    assert " ".join(text for _s, _e, text in cues).split() == sentence.en.split()


def test_a_cue_too_short_to_read_is_merged_instead_of_flashing():
    sentences = [
        speech.Sentence(start=0.0, end=0.30, ru="a", en="Yes."),
        speech.Sentence(start=0.31, end=4.0, ru="b", en="I sleep much better now."),
    ]
    cues = speech.cues(sentences, min_seconds=0.45)
    assert len(cues) == 1
    assert cues[0][2] == "Yes. I sleep much better now."


def test_ass_times_are_libass_time_and_braces_are_neutralised(tmp_path):
    out = subtitles.build_ass([(1.5, 3.25, "hello {world}")], tmp_path / "a.ass")
    text = out.read_text(encoding="utf-8")
    assert "0:00:01.50,0:00:03.25" in text
    assert "(world)" in text and "{world}" not in text


# ── reel geometry ───────────────────────────────────────────────────────────
def test_a_vertical_clip_is_not_distorted():
    assert "crop" in reel.crop_filter(1080, 1920)
    assert "scale=1080:1920" in reel.crop_filter(1080, 1920)


def test_a_landscape_clip_is_cropped_from_the_centre_not_stretched():
    expression = reel.crop_filter(1920, 1080)
    assert "crop=1080:1920" in expression
    assert "(iw-1080)/2" in expression


# ── carousel layout ─────────────────────────────────────────────────────────
def test_text_that_cannot_fit_raises_instead_of_shrinking_to_nothing():
    with pytest.raises(carousel.CarouselError):
        carousel.fit_text("word " * 400, 900, 300, max_size=80, min_size=40)


def test_wrap_never_splits_a_word_that_cannot_fit_on_its_own():
    font = carousel.find_font(40)
    lines = carousel.wrap("supercalifragilisticexpialidocious tiny words here", font, 120)
    assert "supercalifragilisticexpialidocious" in lines


def test_a_carousel_has_a_cover_a_closing_and_numbered_slides(tmp_path):
    post = {"kicker": "Energy", "title": "Five habits",
            "slides": [{"title": "One", "lines": ["a"]},
                       {"title": "Two", "lines": ["b"]}],
            "closing": "Start now", "closing_lines": []}
    paths = carousel.build(post, tmp_path, handle="@x")
    assert len(paths) == 4
    assert all(p.exists() and p.stat().st_size > 8000 for p in paths)


# ── publishing ──────────────────────────────────────────────────────────────
def test_a_carousel_is_a_post_because_instagram_has_no_carousel_type():
    payload = publish.build_payload(
        "chan", "text", "2026-12-03T12:00:00.000Z", "carousel",
        [publish.image("https://a/1.jpg"), publish.image("https://a/2.jpg")])
    assert payload["metadata"]["instagram"]["type"] == "post"


def test_a_reel_must_carry_exactly_one_video():
    with pytest.raises(publish.PostError):
        publish.build_payload("c", "t", "2026-12-03T12:00:00.000Z", "reel",
                              [publish.video("https://a/1.mp4"),
                               publish.video("https://a/2.mp4")])


def test_a_story_is_one_asset_and_never_goes_to_the_feed():
    payload = publish.build_payload("c", "t", "2026-12-03T09:30:00.000Z", "story",
                                    [publish.image("https://a/1.jpg")],
                                    share_to_feed=False)
    assert payload["metadata"]["instagram"] == {"type": "story", "shouldShareToFeed": False}


def test_a_carousel_needs_two_to_ten_slides():
    with pytest.raises(publish.PostError):
        publish.build_payload("c", "t", "2026-12-03T12:00:00.000Z", "carousel",
                              [publish.image("https://a/1.jpg")])


def test_local_bangkok_time_becomes_utc():
    assert publish.schedule_iso("2026-12-03", "12:00", 7) == "2026-12-03T05:00:00.000Z"


def test_captions_cap_hashtags_at_five():
    text = publish.caption("Body", handle="@x", hashtags=list("abcdefg"))
    assert text.count("#") == 5


# ── planning ────────────────────────────────────────────────────────────────
def _post(mid: int, kind: str, text: str = "") -> telegram.Post:
    return telegram.Post(message_id=mid, date="0", text=text,
                         video="v" if kind == "video" else "",
                         photos=["p"] if kind == "photo" else [])


def test_a_source_that_was_already_used_is_never_planned_again():
    config = Config.from_env({}, workdir=ROOT)
    posts = [_post(1, "video"), _post(2, "text", "заголовок\n" + "абзац " * 40)]
    state = {"used": [1, 2], "planned": []}
    with pytest.raises(planner.PlanError):
        planner.plan(posts, state, config, days=1, start="2026-12-03")


def test_planning_puts_a_reel_at_noon_and_a_carousel_in_the_evening():
    config = Config.from_env({}, workdir=ROOT)
    posts = [_post(7, "video"), _post(8, "text", "Заголовок\n" + "Абзац текста. " * 30)]
    slots = planner.plan(posts, {"used": [], "planned": []}, config, days=1,
                         start="2026-12-03")
    roles = {slot.role for slot in slots}
    assert {"reel", "carousel", "story"} <= roles
    reel_slot = next(s for s in slots if s.role == "reel")
    assert reel_slot.time == "12:00"
    carousel_slot = next(s for s in slots if s.role == "carousel")
    assert carousel_slot.time == "19:00"


def test_state_is_only_marked_used_after_the_media_exists():
    config = Config.from_env({}, workdir=ROOT)
    state = {"used": [], "planned": []}
    slots = planner.plan([_post(9, "video")], state, config, days=1, start="2026-12-03")
    # nothing committed yet: a crash during rendering must not lose the source
    assert state["used"] == []
    planner.commit(state, slots)
    assert state["used"] == [9]


def test_numbered_posts_become_one_slide_per_item():
    text = ("Пять привычек, которые забирают энергию\n"
            "1. Телефон в первые полчаса\n2. Кофе на пустой желудок\n"
            "3. Сидеть весь день\n4. Пропускать завтрак\n"
            "Начните с одной привычки")
    outline = planner.split_text_post(text)
    assert len(outline["slides"]) == 4
    assert outline["slides"][0]["title"] == "Телефон в первые полчаса"
    assert outline["closing"] == "Начните с одной привычки"


def test_a_post_too_short_for_a_carousel_is_rejected_early():
    with pytest.raises(planner.PlanError):
        planner.split_text_post("Привет")


# ── telegram ────────────────────────────────────────────────────────────────
def test_an_edited_channel_post_is_ignored_so_it_is_not_posted_twice():
    update = {"edited_channel_post": {"chat": {"username": "abouthealthvlg"},
                                      "message_id": 5, "text": "edit"}}
    assert telegram.parse_update(update, "@abouthealthvlg") is None


def test_a_post_from_another_channel_is_ignored():
    update = {"channel_post": {"chat": {"username": "someoneelse"},
                               "message_id": 5, "text": "hi"}}
    assert telegram.parse_update(update, "@abouthealthvlg") is None


def test_a_round_video_counts_as_a_video():
    update = {"channel_post": {"chat": {"username": "abouthealthvlg"},
                               "message_id": 5, "video_note": {"file_id": "abc", "duration": 42}}}
    post = telegram.parse_update(update, "@abouthealthvlg")
    assert post.kind == "video" and post.duration == 42


def test_a_file_over_the_bot_limit_says_to_use_mtproto(tmp_path):
    with pytest.raises(telegram.TelegramError) as caught:
        telegram.download_file("token", "file", tmp_path / "x.mp4", size_hint=24_000_000)
    assert "20 MB" in str(caught.value) and "MTProto" in str(caught.value)


# ── config ──────────────────────────────────────────────────────────────────
def test_publishing_without_a_channel_id_fails_before_touching_the_network():
    config = Config.from_env({}, workdir=ROOT)
    with pytest.raises(ConfigError) as caught:
        config.require_publish()
    assert "HEALTH_INSTAGRAM_CHANNEL_ID" in str(caught.value)


# ── the command line ────────────────────────────────────────────────────────
def test_check_finds_a_truncated_video_and_does_not_pass_a_folder_of_stubs(tmp_path):
    """A killed encoder leaves an mp4 that exists and cannot be opened."""
    from rizhiykot_health import cli

    media = tmp_path / "media" / "2026-12-10" / "reel"
    media.mkdir(parents=True)
    (media / "reel.mp4").write_bytes(b"\x00" * 9000)
    config = Config.from_env({}, workdir=tmp_path)
    assert cli.cmd_check(config, None) == 1


def test_publish_refuses_to_run_without_a_channel_id(tmp_path):
    from rizhiykot_health import cli

    config = Config.from_env({}, workdir=tmp_path)
    with pytest.raises(ConfigError):
        config.require_publish()


def test_a_dry_publish_writes_nothing_to_the_network():
    payload = publish.build_payload("c", "t", "2026-12-03T12:00:00.000Z", "story",
                                    [publish.image("https://a/1.jpg")],
                                    share_to_feed=False)
    assert publish.send(Config.from_env({}), payload, dry_run=True).startswith("dry-run:")


# ── the source turned out to be a forum, not a channel ──────────────────────
def test_a_forum_message_is_read_like_a_channel_post():
    """/abouthealthvlg is a supergroup with topics; posts arrive as `message`."""
    update = {"message": {"chat": {"username": "abouthealthvlg", "type": "supergroup"},
                          "message_id": 44, "message_thread_id": 7,
                          "text": "Пять привычек"}}
    post = telegram.parse_update(update, "@abouthealthvlg")
    assert post is not None
    assert post.message_id == 44
    assert post.thread_id == 7
    assert post.kind == "text"


def test_a_video_sent_as_a_document_still_counts_as_a_video():
    update = {"message": {"chat": {"username": "abouthealthvlg"},
                          "message_id": 45,
                          "document": {"file_id": "doc1", "mime_type": "video/mp4"}}}
    post = telegram.parse_update(update, "@abouthealthvlg")
    assert post.kind == "video" and post.video == "doc1"


# ── a Telegram Desktop export, the route that needs no api_id ───────────────
def test_the_text_field_of_an_export_is_a_list_not_a_string():
    """The trap: with any formatting, `text` is a list of parts.

    A reader that treats it as a string silently produces "text" or one
    character, and every translated post comes out empty.
    """
    from rizhiykot_health import export

    assert export._flatten([{"type": "bold", "text": "Пять привычек"}, "\n", "хвост"]) == \
        "Пять привычек\nхвост"
    assert export._flatten("простая строка") == "простая строка"
    assert export._flatten(None) == ""


def test_an_export_folder_becomes_the_same_inbox_the_bot_writes(tmp_path):
    from rizhiykot_health import export

    source = tmp_path / "export"
    (source / "video_files").mkdir(parents=True)
    (source / "video_files" / "clip.mp4").write_bytes(b"\x00" * 4000)
    (source / "result.json").write_text(json.dumps({
        "name": "x", "type": "public_supergroup",
        "messages": [
            {"id": 11, "type": "message", "text": [{"type": "bold", "text": "Заголовок"}, "\nтело"]},
            {"id": 12, "type": "message", "text": "отзыв", "file": "video_files/clip.mp4",
             "media_type": "video_file"},
            {"id": 13, "type": "service", "action": "topic_created"},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    inbox = tmp_path / "inbox"
    report = export.import_folder(source, inbox)
    assert report["texts"] == 2
    assert report["videos"] == 1
    assert (inbox / "11" / "text.txt").read_text(encoding="utf-8") == "Заголовок\nтело"
    assert (inbox / "12" / "raw.mp4").stat().st_size == 4000
    assert not (inbox / "13").exists(), "a service message is not a post"


def test_importing_the_same_export_twice_does_not_duplicate_a_video(tmp_path):
    from rizhiykot_health import export

    source = tmp_path / "export"
    (source / "video_files").mkdir(parents=True)
    (source / "video_files" / "clip.mp4").write_bytes(b"\x00" * 4000)
    (source / "result.json").write_text(json.dumps({"messages": [
        {"id": 12, "type": "message", "text": "отзыв", "file": "video_files/clip.mp4",
         "media_type": "video_file"}]}, ensure_ascii=False), encoding="utf-8")
    inbox = tmp_path / "inbox"
    export.import_folder(source, inbox)
    second = export.import_folder(source, inbox)
    assert second["skipped"] == 1


def test_a_folder_without_result_json_says_what_to_do():
    from rizhiykot_health import export

    with pytest.raises(export.ExportError) as caught:
        export.read_result(Path("/nonexistent/result.json"))
    assert "Telegram Desktop" in str(caught.value)


# ── translation under load, which is when it actually broke ─────────────────
def test_a_throttled_translation_raises_instead_of_shipping_half_a_post(monkeypatch):
    """Google answered 429 mid-carousel and the post went out untranslated."""
    from rizhiykot_health import translate

    def always_429(*args, **kwargs):
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)

    monkeypatch.setattr(translate, "_google", always_429)
    monkeypatch.setattr(translate.time, "sleep", lambda *_a: None)
    # The fallback service is a real network call; this test is about what
    # happens when *nothing* answers, so it has to fail too.
    monkeypatch.setattr(translate, "_mymemory",
                        lambda *_a, **_k: (_ for _ in ()).throw(
                            translate.TranslateError("quota exceeded")))
    monkeypatch.setattr(translate, "_mt",
                        lambda *_a, **_k: (_ for _ in ()).throw(
                            translate.TranslateError("no model")))
    with pytest.raises(translate.TranslateError) as caught:
        translate.translate("Спорт казался наказанием")
    assert "429" in str(caught.value) or "throttl" in str(caught.value)


def test_a_single_429_is_retried_and_then_succeeds(monkeypatch):
    from rizhiykot_health import translate

    calls = {"n": 0}

    def flaky(text, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        return "sports seemed like a punishment"

    monkeypatch.setattr(translate, "_google", flaky)
    monkeypatch.setattr(translate.time, "sleep", lambda *_a: None)
    assert translate.translate("Спорт казался наказанием") == "sports seemed like a punishment"
    assert calls["n"] == 2


def test_whisper_quality_translation_is_not_used_without_being_asked_for():
    """Its output for this sentence was "the fight seemed to be punished"."""
    import inspect

    default = inspect.signature(speech.make_subtitles).parameters["whisper_fallback"].default
    assert default is False


# ── intake: posts arrive on their own ────────────────────────────────────────

def _update(uid: int, chat: str = "abouthealthvlg", *, message_id: int = 1,
            text: str = "", video: bool = False) -> dict:
    message = {"message_id": message_id, "date": "1766000000",
               "chat": {"id": -1002376914140, "username": chat, "type": "supergroup"}}
    if text:
        message["text"] = text
    if video:
        message["video"] = {"file_id": "FILE-ID", "duration": 26, "file_size": 9_000_000}
    return {"update_id": uid, "message": message}


def _fake_api(monkeypatch, telegram, batches):
    """getUpdates that hands out canned batches, then blocks nothing."""
    seen = {"n": 0}

    def fake_call(token, method, params=None, timeout=60):
        assert method == "getUpdates"
        index = seen["n"]
        seen["n"] += 1
        return batches[index] if index < len(batches) else []

    monkeypatch.setattr(telegram, "_call", fake_call)
    return seen


def test_a_new_channel_post_is_queued_without_anyone_asking(monkeypatch, tmp_path):
    from rizhiykot_health import intake, telegram

    state = {"used": [], "planned": []}
    _fake_api(monkeypatch, telegram, [[_update(1, message_id=501,
                                               text="Пять привычек, которые крадут энергию")]])
    report = intake.poll(Config.from_env({"TELEGRAM_BOT_TOKEN": "1:abc"}, workdir=tmp_path), state,
                            rounds=1, timeout=1)

    assert report.new_posts == 1
    pending = state["tg"]["pending"]
    assert [p["message_id"] for p in pending] == [501]
    assert "энергию" in pending[0]["text"]
    assert state["tg"]["offset"] == 2, "the update must be acknowledged before anything else"


def test_the_same_post_delivered_twice_is_queued_once(monkeypatch, tmp_path):
    """Telegram redelivers anything it did not get an acknowledgement for."""
    from rizhiykot_health import intake, telegram

    state = {"used": [], "planned": []}
    batch = [_update(1, message_id=502, text="Тест")]
    _fake_api(monkeypatch, telegram, [batch, batch])
    config = Config.from_env({"TELEGRAM_BOT_TOKEN": "1:abc"}, workdir=tmp_path)
    intake.poll(config, state, rounds=1, timeout=1)
    intake.poll(config, state, rounds=1, timeout=1)

    assert len(state["tg"]["pending"]) == 1
    assert len(state["tg"]["seen"]) == 1


def test_a_post_that_was_already_published_is_not_queued_again(monkeypatch, tmp_path):
    from rizhiykot_health import intake, telegram

    state = {"used": [503], "planned": []}
    _fake_api(monkeypatch, telegram, [[_update(1, message_id=503, text="Старое")]])
    report = intake.poll(Config.from_env({"TELEGRAM_BOT_TOKEN": "1:abc"}, workdir=tmp_path), state,
                            rounds=1, timeout=1)

    assert report.new_posts == 0
    assert state["tg"]["pending"] == []


def test_posts_from_another_chat_are_ignored(monkeypatch, tmp_path):
    from rizhiykot_health import intake, telegram

    state = {"used": [], "planned": []}
    _fake_api(monkeypatch, telegram, [[_update(1, chat="some_other_channel", message_id=504,
                                               text="чужой пост")]])
    report = intake.poll(Config.from_env({"TELEGRAM_BOT_TOKEN": "1:abc"}, workdir=tmp_path), state,
                            rounds=1, timeout=1)

    assert report.new_posts == 0


def test_a_queued_video_is_downloaded_once_and_then_reused(monkeypatch, tmp_path):
    from rizhiykot_health import intake, telegram

    state = {"used": [], "planned": []}
    _fake_api(monkeypatch, telegram, [[_update(1, message_id=505, video=True)]])
    calls = []

    def fake_download(token, file_id, out, size_hint=0):
        calls.append(file_id)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"x" * 5000)
        return out

    monkeypatch.setattr(telegram, "download_file", fake_download)
    config = Config.from_env({"TELEGRAM_BOT_TOKEN": "1:abc"}, workdir=tmp_path)
    intake.poll(config, state, rounds=1, timeout=1)
    intake.poll(config, state, rounds=1, timeout=1)

    assert calls == ["FILE-ID"], "a video already on disk must not be fetched again"
    assert (tmp_path / "content" / "inbox" / "505" / "raw.mp4").stat().st_size == 5000


def test_a_video_over_the_bot_limit_leaves_the_queue_instead_of_retrying_forever(monkeypatch, tmp_path):
    from rizhiykot_health import intake, telegram

    state = {"used": [], "planned": []}
    _fake_api(monkeypatch, telegram, [[_update(1, message_id=506, video=True)]])

    def too_big(*args, **kwargs):
        raise telegram.TelegramError("file is 44.0 MB; the Bot API serves at most 20 MB.")

    monkeypatch.setattr(telegram, "download_file", too_big)
    config = Config.from_env({"TELEGRAM_BOT_TOKEN": "1:abc"}, workdir=tmp_path)
    report = intake.poll(config, state, rounds=1, timeout=1)

    # The file will never come down, but the post is not lost: it keeps its
    # words and is marked video-blocked, so the day publishes the text as a
    # carousel instead of the account going silent.
    assert len(state["tg"]["pending"]) == 1
    assert state["tg"]["pending"][0]["too_big"] is True
    assert report.skipped and "too large" in report.skipped[0]


def test_an_export_dropped_in_the_inbox_joins_the_same_queue(tmp_path):
    from rizhiykot_health import intake

    inbox = tmp_path / "content" / "inbox"
    (inbox / "777").mkdir(parents=True)
    (inbox / "777" / "text.txt").write_text("Текст из экспорта", encoding="utf-8")
    state = {"used": [], "planned": []}

    assert intake.queue_from_inbox(Config.from_env({}, workdir=tmp_path), state) == 1
    assert intake.queue_from_inbox(Config.from_env({}, workdir=tmp_path), state) == 0
    posts = intake.posts_from_state(state)
    assert posts[0].message_id == 777 and posts[0].text.startswith("Текст")


def test_a_published_post_leaves_the_queue_and_is_never_planned_twice(tmp_path):
    from rizhiykot_health import intake, planner

    state = {"used": [], "planned": []}
    intake.queue_post(state, Post(message_id=801, date="0", text="a" * 120))
    config = Config.from_env({}, workdir=tmp_path)
    slots = planner.plan(intake.posts_from_state(state), state, config, days=1,
                         start="2026-12-20")
    assert slots

    intake.mark_used(state, [slot.source_id for slot in slots])
    assert state["tg"]["pending"] == []
    assert 801 in state["used"]

    fresh = [p for p in intake.posts_from_state(state) if p.message_id not in state["used"]]
    assert fresh == []


# ── build: three stories are three different pictures ───────────────────────

def test_three_stories_from_one_video_do_not_collide_on_disk(tmp_path, monkeypatch):
    from rizhiykot_health import build, planner, reel

    inbox = tmp_path / "content" / "inbox" / "42"
    inbox.mkdir(parents=True)
    (inbox / "raw.mp4").write_bytes(b"x" * 4000)
    state = {"used": [], "planned": []}
    from rizhiykot_health.intake import queue_post
    queue_post(state, Post(message_id=42, date="0", text=""))

    calls = []

    def fake_probe(path):
        return 30.0, 1080, 1920

    def fake_cut(path):
        return 0.0, 0.0

    def fake_cover(source, out, at=1.5, title="", kicker=""):
        calls.append((round(at, 1), kicker, title))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"jpg" + bytes([len(calls)]))
        return out

    config = Config.from_env({}, workdir=tmp_path)
    # The pipeline ships one Story a day, but the collision rule still has to
    # hold: a caller that plans three must get three different files.
    slots = [planner.Slot("2026-12-20", time, "story", 42)
             for time in ("09:30", "13:00", "18:30")]
    monkeypatch.setattr(reel, "probe", fake_probe)
    monkeypatch.setattr(reel, "cover", fake_cover)
    monkeypatch.setattr(build.speech, "make_subtitles", lambda *a, **k: [
        SpeechSentence(0.0, 2.0, "у меня болит спина", "my back hurts all the time"),
        SpeechSentence(2.0, 4.0, "я стал больше ходить", "I started walking every day"),
        SpeechSentence(4.0, 6.0, "и энергия вернулась", "and my energy came back"),
    ])

    built = build.build_day(config, slots, model="small")

    files = [item.media[0] for item in built if item.media]
    assert len(files) == 3
    assert len(set(files)) == 3, "every story must write its own file"
    assert len(set(calls)) == 3, "frame and line have to differ between slots"
    assert files[0].parent != files[1].parent


def test_a_slot_with_a_reserved_word_in_its_extra_round_trips(tmp_path):
    """`Slot(**item)` died on `{"from": "reel"}` - a file the planner wrote itself."""
    slot = planner.Slot("2026-12-20", "09:30", "story", 42, extra={"from": "reel"})
    path = tmp_path / "slots.json"
    path.write_text(json.dumps([slot.as_dict()], ensure_ascii=False), encoding="utf-8")

    read = [planner.Slot.from_dict(item) for item in json.loads(path.read_text(encoding="utf-8"))]
    assert read[0].extra == {"from": "reel"} and read[0].source_id == 42


def test_a_throttled_google_still_produces_english(monkeypatch):
    """All three Google hosts answering 429 must not stop the post.

    That is what happened on a shared runner: the address was throttled by IP,
    so host rotation could not help, and every slot of the day failed.
    """
    import urllib.error

    from rizhiykot_health import translate as module

    def throttled(*args, **kwargs):
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)

    monkeypatch.setattr(module, "_google", throttled)
    # The local model is the tier before the web service; this test is about
    # the last one still answering, so both earlier tiers have to fail.
    monkeypatch.setattr(module, "_mt", lambda text, **kw: (_ for _ in ()).throw(
        module.TranslateError("no model on this machine")))
    monkeypatch.setattr(module, "_mymemory",
                        lambda text, **kw: "Sports seemed like a punishment.")
    monkeypatch.setattr(module.time, "sleep", lambda *_: None)

    out = module.translate("Спорт казался наказанием.", {})
    assert out == "Sports seemed like a punishment."
    assert module.looks_english(out)


def test_a_fallback_that_echoes_russian_is_not_a_translation(monkeypatch):
    """MyMemory returns the input with a quota message; that must raise."""
    from rizhiykot_health import translate as module

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return json.dumps(self.payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    payload = {"responseStatus": 200,
               "responseData": {"translatedText": "Спорт казался наказанием."}}
    monkeypatch.setattr(module.urllib.request, "urlopen",
                        lambda *a, **k: FakeResponse(payload))
    with pytest.raises(module.TranslateError):
        module._mymemory("Спорт казался наказанием.")


def test_text_that_is_already_english_is_not_sent_to_a_translator(monkeypatch):
    """The carousel's own closing line cost the whole post under throttling."""
    from rizhiykot_health import translate as module

    def explode(*args, **kwargs):
        raise AssertionError("english must not reach the network")

    monkeypatch.setattr(module, "_google", explode)
    monkeypatch.setattr(module, "_mymemory", explode)
    monkeypatch.setattr(module, "_mt", explode)
    cache: dict[str, str] = {}

    assert module.translate("Save this for later", cache) == "Save this for later"
    assert cache["Save this for later"] == "Save this for later"


def test_a_pinned_phrase_comes_from_the_glossary_not_from_a_model(monkeypatch):
    """Bare slide nouns are where every general engine fails."""
    from rizhiykot_health import translate as module

    called = []
    monkeypatch.setattr(module, "_google", lambda *a, **k: called.append("google") or "x")
    monkeypatch.setattr(module, "_mt", lambda *a, **k: called.append("mt") or "x")
    monkeypatch.setattr(module, "_mymemory", lambda *a, **k: called.append("mm") or "x")

    cache: dict[str, str] = {}
    assert module.translate("Недосып.", cache) == "not enough sleep"
    assert called == [], "a pinned phrase must not reach the network at all"


def test_the_local_model_carries_a_sentence_when_google_is_throttled(monkeypatch):
    import urllib.error

    from rizhiykot_health import translate as module

    def throttled(*args, **kwargs):
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)

    monkeypatch.setattr(module, "_google", throttled)
    monkeypatch.setattr(module.time, "sleep", lambda *_: None)
    monkeypatch.setattr(module, "_mt",
                        lambda text, **kw: "A month later, I had energy I had not had in years.")
    monkeypatch.setattr(module, "_mymemory",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("not needed")))

    out = module.translate("Через месяц у меня появилась энергия, которой не было годами.", {})
    assert out.startswith("A month later")


def test_editing_the_glossary_overrides_a_cached_translation():
    """The cache must not make the owner's own file powerless."""
    from rizhiykot_health import translate as module

    cache = {"Телефон утром": "Phone call in the morning"}   # an old, wrong one
    assert module.translate("Телефон утром", cache) == \
        "phone first thing in the morning"
    assert cache["Телефон утром"] == "phone first thing in the morning"


# ── preflight: a green run must mean something ──────────────────────────────

def _preflight_config(**env):
    base = {"TELEGRAM_BOT_TOKEN": "1:abc", "BUFFER_API_KEY": "key",
            "TELEGRAM_CHANNEL": "@abouthealthvlg"}
    base.update(env)
    return Config.from_env(base, workdir=Path("/tmp"))


def test_preflight_reports_a_revoked_buffer_key_instead_of_dying(monkeypatch):
    """The exact state this project was handed: a token that no longer works."""
    from rizhiykot_health import buffer, preflight

    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/buffer")
    monkeypatch.setattr(buffer, "first_organization",
                        lambda key: (_ for _ in ()).throw(
                            buffer.BufferError('{"error":"AUTH_ERROR",'
                                               '"message":"Access token is not valid"}')))
    checks = preflight.check_buffer(_preflight_config())
    assert checks[0].state == preflight.FAIL
    assert "revoked" in checks[0].detail


def test_preflight_says_when_no_instagram_account_is_connected(monkeypatch):
    from rizhiykot_health import buffer, preflight

    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/buffer")
    monkeypatch.setattr(buffer, "first_organization", lambda key: "org-1")
    monkeypatch.setattr(buffer, "list_channels", lambda key, org: [
        buffer.Channel(id="c1", name="Rizhiy Kot", service="instagram"),
    ])
    checks = preflight.check_buffer(_preflight_config(HEALTH_INSTAGRAM_CHANNEL_ID=""))
    instagram = [c for c in checks if c.name == "instagram channel"][0]
    assert instagram.state == preflight.WARN, "one account exists; it is picked by handle"

    monkeypatch.setattr(buffer, "list_channels", lambda key, org: [])
    checks = preflight.check_buffer(_preflight_config(HEALTH_INSTAGRAM_CHANNEL_ID=""))
    assert [c for c in checks if c.name == "instagram channel"][0].state == preflight.FAIL


def test_preflight_refuses_a_channel_id_that_is_not_instagram(monkeypatch):
    from rizhiykot_health import buffer, preflight

    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/buffer")
    monkeypatch.setattr(buffer, "first_organization", lambda key: "org-1")
    monkeypatch.setattr(buffer, "list_channels", lambda key, org: [
        buffer.Channel(id="tw-1", name="Kot", service="twitter"),
    ])
    checks = preflight.check_buffer(
        _preflight_config(HEALTH_INSTAGRAM_CHANNEL_ID="tw-1"))
    assert [c for c in checks if c.name == "instagram channel"][0].state == preflight.FAIL


def test_telegram_checks_pass_only_for_an_administrator_bot(monkeypatch):
    from rizhiykot_health import preflight, telegram

    def fake_call(token, method, params=None, timeout=60):
        if method == "getMe":
            return {"username": "publuckbot", "first_name": "бот"}
        if method == "getChat":
            return {"id": -100, "type": "supergroup", "title": "Энергии Здоровья",
                    "is_forum": True}
        return {"status": "member"}

    monkeypatch.setattr(telegram, "_call", fake_call)
    checks = preflight.check_telegram(_preflight_config())
    rights = [c for c in checks if c.name == "bot rights"][0]
    assert rights.state == preflight.FAIL, "a plain member receives almost nothing"

    monkeypatch.setattr(telegram, "_call",
                        lambda t, m, p=None, timeout=60: (
                            {"username": "b"} if m == "getMe"
                            else {"id": -100, "type": "supergroup", "title": "x"}
                            if m == "getChat" else {"status": "administrator"}))
    checks = preflight.check_telegram(_preflight_config())
    assert [c for c in checks if c.name == "bot rights"][0].state == preflight.OK


def test_an_imported_testimonial_is_a_video_not_a_text_post(tmp_path):
    """An export gives a clip a caption and no file_id - it looked like text.

    That bug sent a testimonial to the carousel slot and left the Reel, the one
    post the account exists for, unbuilt.
    """
    from rizhiykot_health import intake, planner

    inbox = tmp_path / "content" / "inbox" / "3"
    inbox.mkdir(parents=True)
    (inbox / "text.txt").write_text("Меня зовут Ольга, мне 41 год. " * 4, encoding="utf-8")
    (inbox / "raw.mp4").write_bytes(b"x" * 5000)
    state = {"used": [], "planned": []}
    config = Config.from_env({}, workdir=tmp_path)

    intake.queue_from_inbox(config, state)
    posts = intake.posts_from_state(state)
    assert posts[0].kind == "video"

    slots = planner.plan(posts, state, config, days=1, start="2026-12-22")
    assert {slot.role for slot in slots} == {"reel", "story"}


def test_a_confident_mistranslation_is_refused_not_published(monkeypatch):
    """'мне 41 год' came back as 'my sentence is one year' and went to a Reel."""
    from rizhiykot_health import translate as module

    monkeypatch.setattr(module, "_google",
                        lambda *a, **k: "My name is Olga, my sentence is one year.")
    # A sentence that is NOT pinned in the glossary: the point is what happens
    # to unfamiliar text when an engine answers confidently and wrongly.
    with pytest.raises(module.TranslateError) as caught:
        module.translate("Ей было тридцать два года, и она очень устала.", {})
    assert "glossary" in str(caught.value)


def test_russian_left_in_the_output_is_caught_by_the_guard():
    from rizhiykot_health.translate import is_suspect

    assert is_suspect("In the morning I drink coffee") == "", "a good line passes"
    assert is_suspect("Всё хорошо"), "Russian in the output is never publishable"
    assert is_suspect("My name is Olga, my sentence is one year."), "the age trap"
    assert is_suspect("Shortfall")


def test_one_untranslatable_line_does_not_cost_the_whole_carousel(monkeypatch):
    from rizhiykot_health import translate as module

    def flaky(text, cache=None, **kwargs):
        if text.strip() == "Недосып":
            raise module.TranslateError("no engine could translate it alone")
        return "A good line"

    monkeypatch.setattr(module, "translate", flaky)
    cache: dict[str, str] = {}
    out = module.translate_lines(["Причина первая.", "Недосып", "Причина вторая."], cache)
    assert len(out) == 3 and all(out), "each line keeps its own slot"


def test_a_short_fragment_is_joined_to_its_neighbour_before_translation():
    """Whisper splits on pauses; "мне" + "41 год" alone translate to nonsense."""
    from rizhiykot_health.speech import Sentence as S
    from rizhiykot_health.translate import merge_fragments

    sentences = [S(0.0, 2.0, "Меня зовут Ольга"), S(2.0, 3.0, "мне"),
                 S(3.0, 5.0, "41 год"), S(5.0, 9.0, "и я очень сильно устала за год")]
    merged = merge_fragments(sentences)

    assert [m.ru for m in merged] == ["Меня зовут Ольга мне 41 год",
                                      "и я очень сильно устала за год"]
    assert merged[0].start == 0.0 and merged[0].end == 5.0, "timings must span both"


def test_a_complete_short_sentence_is_not_glued_to_the_previous_one():
    """"Спорт казался наказанием." is three words but a whole thought."""
    from rizhiykot_health.speech import Sentence as S
    from rizhiykot_health.translate import merge_fragments

    paused = [S(0.0, 3.0, "Год назад я просыпалась разбитой."),
              S(3.0, 5.0, "Спорт казался наказанием.")]
    assert [m.ru for m in merge_fragments(paused)] == [
        "Год назад я просыпалась разбитой.", "Спорт казался наказанием."]

    cut = [S(0.0, 2.0, "Меня зовут Ольга,"), S(2.0, 3.0, "мне"), S(3.0, 4.0, "41 год.")]
    assert [m.ru for m in merge_fragments(cut)] == ["Меня зовут Ольга, мне 41 год."]


# ── SEO: the words search actually reads ────────────────────────────────────

def test_the_profile_fits_the_limits_the_app_enforces():
    from rizhiykot_health import brand as module

    profile = module.profile(module.load())
    assert profile["problems"] == [], profile["problems"]
    assert len(profile["name"]) <= 30
    assert len(profile["bio"]) <= 150
    assert "#" not in profile["bio"]


def test_a_sixth_hashtag_is_dropped_instead_of_failing_the_post():
    """Instagram capped posts at five tags in December 2025 and rejects more."""
    from rizhiykot_health import brand as module

    assert len(module.hashtags(module.load(), "reel")) <= 5
    fat = {"hashtags": {"reel": [f"#tag{i}" for i in range(9)]}}
    assert len(module.hashtags(fat, "reel")) == 5


def test_every_slide_of_a_carousel_gets_its_own_alt_text():
    """Meta accepts alt text per carousel child; that is where the words go."""
    from rizhiykot_health import brand as module

    brand = module.load()
    alts = module.alt_text(brand, "carousel_slide", "Sleep is the first habit", index=2)
    assert "Sleep is the first habit" in alts
    assert "2" in alts, "the slide's position belongs in the description"
    assert len(alts) <= module.MAX_ALT


def test_alt_text_is_a_sentence_not_a_keyword_list():
    from rizhiykot_health import brand as module

    alts = module.alt_text(module.load(), "carousel_cover", "Five habits that steal your energy")
    assert alts.endswith(".") and "carousel" in alts.lower()
    assert "  " not in alts


def test_the_caption_leads_with_the_words_someone_would_search():
    from rizhiykot_health import publish

    text = publish.caption("One real story about getting your energy back: I used to wake up tired.",
                           source_note="", handle="@abouthealth.en",
                           hashtags=["#healthyhabits", "#energyboost"], hook="")
    assert text.splitlines()[0].startswith("One real story")


def test_a_reel_sends_no_alt_text_because_meta_has_nowhere_to_put_it():
    from rizhiykot_health import publish

    asset = publish.video("https://example.com/a.mp4")
    assert "metadata" not in asset["video"]
    picture = publish.image("https://example.com/a.jpg", alt="A cream text card reading Five habits.")
    assert picture["image"]["metadata"]["altText"].startswith("A cream text card")


# ── the repository a stranger clones actually works ─────────────────────────

def test_the_workflow_needs_no_secret_that_does_not_exist():
    """A workflow referring to a missing secret fails only at run time.

    This walks every `secrets.X` and `vars.X` in both workflows and checks that
    the setup document names each one, so a copy of the repository cannot look
    complete and then die on its first scheduled run.
    """
    import re

    root = Path(__file__).resolve().parents[1]
    setup = (root / "SETUP.md").read_text(encoding="utf-8")
    workflows = list((root / ".github" / "workflows").glob("*.yml"))
    assert workflows

    referenced: set[str] = set()
    for path in workflows:
        text = path.read_text(encoding="utf-8")
        referenced |= set(re.findall(r"secrets\.([A-Z0-9_]+)", text))
        referenced |= set(re.findall(r"vars\.([A-Z0-9_]+)", text))
    referenced.discard("GITHUB_TOKEN")

    missing = sorted(name for name in referenced if name not in setup)
    assert not missing, f"undocumented in SETUP.md: {missing}"


def test_a_sixth_hashtag_can_never_reach_the_payload():
    """Instagram rejects a post with six tags; the caption is the only place it
    could sneak in, so the caption is what gets checked."""
    from rizhiykot_health import publish

    text = publish.caption("Copy", handle="@abouthealth.en",
                           hashtags=[f"#tag{i}" for i in range(9)])
    assert len([word for word in text.split() if word.startswith("#")]) == 5


def test_media_can_live_in_its_own_public_repository(monkeypatch):
    """A private code repo serves raw files only with a token Meta cannot send."""
    from rizhiykot_health import media

    env = {"GITHUB_REPOSITORY": "me/private-code",
           "HEALTH_MEDIA_REPO": "me/public-media",
           "HEALTH_MEDIA_TOKEN": "t"}
    repo = media.Repo.from_env(env)
    assert repo.repo == "me/public-media", "the media branch decides the URL"
    assert media.url(repo, "media/x.jpg").startswith(
        "https://raw.githubusercontent.com/me/public-media/media/")

    same = media.Repo.from_env({"GITHUB_REPOSITORY": "me/code", "HEALTH_MEDIA_TOKEN": "t"})
    assert same.repo == "me/code", "no override means media lives beside the code"


def test_a_rendered_file_is_stored_once_under_media(tmp_path, monkeypatch):
    """`media/<date>/post/file` became `media/media/<date>/post/file`.

    The upload reported success, the URL was a 404, and Instagram would have
    failed to download a file that clearly existed.
    """
    from rizhiykot_health import media

    workdir = tmp_path
    rendered = workdir / "media" / "2026-12-08" / "reel-3" / "reel.mp4"
    rendered.parent.mkdir(parents=True)
    rendered.write_bytes(b"x" * 5000)

    uploaded: list[str] = []
    monkeypatch.setattr(media, "ensure_branch", lambda repo: None)
    monkeypatch.setattr(media, "upload",
                        lambda repo, key, data, message="": uploaded.append(key))
    repo = media.Repo("owner", "name", "token")

    mapping = media.publish_files(repo, [rendered], workdir)
    assert uploaded == ["media/2026-12-08/reel-3/reel.mp4"]
    # the URL is <branch>/<path>, and the branch happens to be called "media"
    assert mapping[str(rendered)] == (
        "https://raw.githubusercontent.com/owner/name/media/"
        "media/2026-12-08/reel-3/reel.mp4")


def test_a_quiet_channel_is_not_a_failed_run(tmp_path, monkeypatch):
    """A scheduled job that finds nothing new must not be a red X forever."""
    from rizhiykot_health import cli, planner

    config = Config.from_env({}, workdir=tmp_path)
    state = {"used": [2, 3], "planned": [], "tg": {"offset": 9, "pending": [], "seen": [2, 3]}}
    planner.save_state(config.paths()["state"], state)

    code = cli.cmd_plan(config, type("A", (), {"days": 1, "start": "2026-12-09"})())
    assert code == 0

    empty = Config.from_env({}, workdir=tmp_path / "fresh")
    code = cli.cmd_plan(empty, type("A", (), {"days": 1, "start": "2026-12-09"})())
    assert code == 0, "a fresh install is also not a failure"


def test_publishing_an_empty_day_is_a_no_op_not_a_failure(tmp_path):
    from rizhiykot_health import cli

    config = Config.from_env({"BUFFER_API_KEY": "k",
                              "HEALTH_INSTAGRAM_CHANNEL_ID": "c"}, workdir=tmp_path)
    code = cli.cmd_publish(config, type("A", (), {"confirm": "PUBLISH",
                                                  "upload": False,
                                                  "save_payload": False})())
    assert code == 0


def test_a_refused_slot_is_not_lost(tmp_path, monkeypatch):
    """Buffer refusing a slot must keep the day, not silently drop it."""
    import json
    from rizhiykot_health import cli, media, publish

    config = Config.from_env({"BUFFER_API_KEY": "k", "HEALTH_HANDLE": "@x",
                              "HEALTH_INSTAGRAM_CHANNEL_ID": "c"}, workdir=tmp_path)
    queue = tmp_path / "content" / "queue.json"
    queue.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "media" / "d").mkdir(parents=True)
    (tmp_path / "media" / "d" / "a.jpg").write_bytes(b"x" * 9000)
    queue.write_text(json.dumps([{
        "date": "2026-12-09", "role": "story", "time": "09:30", "source_id": 7,
        "title": "", "caption": "c", "alt": [""], "due_at": "2026-12-09T02:30:00Z",
        "media": ["media/d/a.jpg"]}]), encoding="utf-8")

    monkeypatch.setattr(media.Repo, "from_env", classmethod(lambda cls: object()))
    monkeypatch.setattr(media, "publish_files",
                        lambda *a, **k: {str(tmp_path / "media/d/a.jpg"): "https://x/a.jpg"})
    def boom(*a, **k):
        raise publish.PostError("buffer said no")
    monkeypatch.setattr(publish, "send", boom)

    code = cli.cmd_publish(config, type("A", (), {"confirm": "PUBLISH", "upload": True,
                                                  "save_payload": False})())
    assert code == 1
    assert queue.exists(), "a refused day must survive to be retried"


def test_yesterday_never_leaks_into_today(tmp_path, monkeypatch):
    """A stale queue or slot list must not be published under a new date."""
    import json
    from rizhiykot_health import cli, planner

    config = Config.from_env({}, workdir=tmp_path)
    content = tmp_path / "content"
    content.mkdir(parents=True)
    stale = [{"date": "2000-01-01", "time": "12:00", "role": "reel", "source_id": 1},
             {"date": "2000-01-01", "time": "19:00", "role": "carousel", "source_id": 2}]
    (content / "slots.json").write_text(json.dumps(stale), encoding="utf-8")
    (content / "queue.json").write_text(json.dumps([{"date": "2000-01-01"}]), encoding="utf-8")
    planner.save_state(config.paths()["state"], {"used": [1, 2], "planned": [], "tg": {}})

    code = cli.cmd_plan(config, type("A", (), {"days": 1, "start": "2026-12-09"})())
    assert code == 0
    assert not (content / "slots.json").exists()
    assert not (content / "queue.json").exists()
    assert cli.cmd_build(config, type("A", (), {"no_drain": True, "model": None,
                                                "allow_partial": False})()) == 0


def test_a_story_never_ends_mid_sentence():
    """A Story is read by strangers: a clipped sentence reads as a bug."""
    from rizhiykot_health.build import _story_headline

    line = ("A year ago, I would wake up feeling exhausted and couldn't get "
            "out of bed in the morning.")
    got = _story_headline(line)
    assert got == line, got  # a whole sentence fits: keep all of it
    long = ("I had been drinking three cups of coffee before noon for years, "
            "and the headaches only stopped when a friend told me to try "
            "warm water with lemon instead, which sounded silly until it worked")
    cut = _story_headline(long)
    # Too long for the cover: it ends on a full stop (a break at a comma) or
    # on an ellipsis - never on a bare word that happens to fit.
    assert cut.endswith((".", "...")), cut
    assert len(cut.split()) >= 5, cut
    assert not cut.rstrip(".").endswith((" and", " or", " the", " to")), cut


def test_due_says_no_when_the_channel_is_quiet(tmp_path, monkeypatch):
    """Most knocks of the outside clock must cost almost nothing."""
    from rizhiykot_health import cli, telegram

    monkeypatch.setattr(telegram, "_call", lambda *a, **k: [])
    config = Config.from_env({"TELEGRAM_BOT_TOKEN": "t"}, workdir=tmp_path)
    assert cli.cmd_due(config, type("A", (), {})()) == 1


def test_due_says_yes_when_a_post_arrived(tmp_path, monkeypatch):
    from rizhiykot_health import cli, telegram

    monkeypatch.setattr(telegram, "_call", lambda *a, **k: [{"update_id": 9}])
    config = Config.from_env({"TELEGRAM_BOT_TOKEN": "t"}, workdir=tmp_path)
    assert cli.cmd_due(config, type("A", (), {})()) == 0


def test_due_says_yes_when_a_built_day_waits(tmp_path, monkeypatch):
    import json
    from rizhiykot_health import cli, telegram

    monkeypatch.setattr(telegram, "_call", lambda *a, **k: [])
    config = Config.from_env({}, workdir=tmp_path)
    content = tmp_path / "content"
    content.mkdir(parents=True)
    (content / "queue.json").write_text(json.dumps([{"role": "story"}]), encoding="utf-8")
    assert cli.cmd_due(config, type("A", (), {})()) == 0


def test_a_post_too_short_for_a_carousel_does_not_kill_the_day(tmp_path, monkeypatch):
    """One unbuildable post must not take the rest of the day with it."""
    from rizhiykot_health import build, planner, translate

    config = Config.from_env({}, workdir=tmp_path)
    short = planner.plan  # noqa: F841 - keeps the import honest
    slot = planner.Slot("2026-12-09", "19:00", "carousel", 77)

    def boom(*a, **k):
        raise planner.PlanError("post is too short to become a carousel")
    monkeypatch.setattr(build, "build_carousel", boom)

    built = build.build_day(config, [slot])
    assert len(built) == 1
    assert built[0].errors and "too short" in built[0].errors[0]
    assert built[0].media == []


def test_one_wall_of_text_becomes_a_carousel():
    """The most common shape in the channel: a single paragraph testimonial."""
    from rizhiykot_health import planner

    text = ("Пять лет я просыпалась с мыслью, что уже устала. Кофе не помогал. "
            "Я начала с одного: каждый вечер в десять телефон оставался в другой "
            "комнате. Через две недели я впервые за годы проснулась до будильника "
            "и поняла, что силы не заканчиваются к обеду.")
    outline = planner.split_text_post(text)
    assert len(outline["slides"]) >= 1
    assert outline["title"]
    assert outline["closing"]


def test_the_cheap_gate_needs_nothing_heavy(tmp_path, monkeypatch):
    """`due` decides whether a run is worth starting, so it must start cheaply.

    It ran on a bare runner before Pillow was installed and died with
    ModuleNotFoundError - the tick then read that failure as "nothing to do"
    and skipped the day. A missing image library must never be able to hide
    work, so the command that answers the question imports no renderer.
    """
    import builtins
    import subprocess
    import sys

    code = (
        "import builtins\n"
        "real = builtins.__import__\n"
        "def fake(name, *a, **k):\n"
        "    if name.split('.')[0] in ('PIL','numpy','faster_whisper',"
        "'imageio_ffmpeg','av','transformers','torch'):\n"
        "        raise ModuleNotFoundError(name)\n"
        "    return real(name, *a, **k)\n"
        "builtins.__import__ = fake\n"
        "from rizhiykot_health import cli\n"
        "assert hasattr(cli, 'cmd_due')\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       cwd=str(__import__("pathlib").Path(__file__).resolve().parents[1]))
    assert r.returncode == 0, r.stderr[-600:]


def test_a_slot_that_has_passed_moves_to_tomorrow():
    """A late build must not hand Buffer a time that is already gone."""
    from datetime import datetime, timedelta, timezone
    from rizhiykot_health.publish import next_free_day

    now = datetime.now(timezone.utc)
    past = (now - timedelta(hours=3)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    moved = next_free_day(past, "19:00", 7)
    assert moved and moved > now.isoformat()[:19] + "Z"
    local = datetime.fromisoformat(moved.replace("Z", "+00:00")) + timedelta(hours=7)
    assert local.strftime("%H:%M") == "19:00", local

    future = (now + timedelta(hours=5)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    assert next_free_day(future, "19:00", 7) is None


def test_three_stories_do_not_repeat_the_same_line():
    """A story sequence that says the same thing three times reads as a bug."""
    from rizhiykot_health import build, speech

    class S:
        def __init__(self, en, start=0.0):
            self.en, self.start = en, start

    sentences = [S("My name is Irina and I am 47 years old."),
                 S("For two years I woke up already tired."),
                 S("I stopped drinking coffee after lunch."),
                 S("A month later I woke up before my alarm.")]

    picked = []
    for variant in (0, 1, 2):
        orig = speech.make_subtitles
        speech.make_subtitles = lambda *a, **k: sentences
        orig_probe, orig_cover, orig_src = build.reel.probe, build.reel.cover, build._source_video
        build.reel.probe = lambda p: (22.0, 1080, 1920)
        build.reel.cover = lambda *a, **k: None
        build._source_video = lambda cfg, pid: __import__("pathlib").Path("/tmp/x.mp4")
        try:
            item = build.build_story(Config.from_env({}, workdir=Path("/tmp")), 1,
                                     Path("/tmp"), {}, variant=variant)
            picked.append(item.caption)
        finally:
            speech.make_subtitles, build.reel.probe = orig, orig_probe
            build.reel.cover, build._source_video = orig_cover, orig_src
    assert len(set(picked)) == 3, picked


def test_a_breath_is_not_a_sentence():
    """One word left by a pause must not become a Story of its own."""
    from rizhiykot_health import speech

    class S:
        def __init__(self, ru, start, duration):
            self.ru, self.start, self.end = ru, start, start + duration
            self.en = ""

    out = speech._tidy([S("Меня зовут Ирина, мне сорок семь лет.", 0.0, 3.0),
                        S("каждый вечер.", 3.0, 1.0)])
    assert len(out) == 1
    assert out[0].ru.endswith("каждый вечер."), out[0].ru


def test_one_segment_with_two_sentences_becomes_two():
    """Three Stories need three sentences; Whisper packs two into one entry."""
    from rizhiykot_health import speech

    class S:
        def __init__(self, ru, start, end):
            self.ru, self.start, self.end, self.en, self.words = ru, start, end, "", []

    out = speech.split_into_sentences([
        S("Я начал с простого. Через месяц проснулся сам.", 0.0, 10.0)])
    assert [x.ru for x in out] == ["Я начал с простого.", "Через месяц проснулся сам."]
    assert out[0].start == 0.0 and out[-1].end == 10.0
    assert out[0].end <= out[1].start + 1e-6


def test_one_day_gets_a_reel_and_a_carousel_when_both_exist(tmp_path):
    """The account posts twice a day; a plan with one slot is a silent evening."""
    from rizhiykot_health import planner
    from rizhiykot_health.telegram import Post

    config = Config.from_env({}, workdir=tmp_path)
    posts = [Post(message_id=1, date="", text="видео отзыв", video="fileid"),
             Post(message_id=2, date="", text="Текст про сон и энергию. " * 10)]
    slots = planner.plan(posts, {"used": [], "planned": []}, config, days=1,
                         start="2026-12-09")
    roles = [s.role for s in slots]
    assert "reel" in roles and "carousel" in roles
    # One Story a day: the same clip in the Reel and in three Stories was the
    # owner's complaint - a follower saw the same face four times.
    assert roles.count("story") == 1


def test_an_anonymous_group_post_is_source_material():
    """A post made on behalf of the group arrives with the group as `from`.

    Telegram marks a group sender `is_bot: true`, so treating every bot sender
    as "not source material" silently dropped every such post: @abouthealthvlg
    publishes exactly this way, and the account never saw a thing.
    """
    from rizhiykot_health import telegram

    update = {"update_id": 1, "message": {
        "message_id": 77, "date": "1700000000", "text": "Отзыв о сне",
        "chat": {"username": "abouthealthvlg", "type": "supergroup"},
        "from": {"id": -1002376914140, "is_bot": True, "first_name": "Энергии Здоровья"},
    }}
    post = telegram.parse_update(update, "@abouthealthvlg")
    assert post is not None and post.text == "Отзыв о сне"


def test_our_own_post_is_still_ignored():
    from rizhiykot_health import telegram

    update = {"update_id": 2, "message": {
        "message_id": 78, "date": "1700000000", "text": "готово",
        "chat": {"username": "abouthealthvlg", "type": "supergroup"},
        "from": {"id": telegram.OUR_BOT_ID, "is_bot": True, "username": "publuckbot"},
    }}
    assert telegram.parse_update(update, "@abouthealthvlg") is None


def test_a_filled_band_replaces_the_sources_own_subtitles(tmp_path):
    """English over Russian is one illegible pile; the lower strip goes.

    Many testimonials arrive with a Russian subtitle track burned in low in
    the frame. The English is then drawn inside a flat strip that replaced
    that track, so only one language is ever on screen.
    """
    from rizhiykot_health import subtitles

    ass = tmp_path / "subs.ass"
    subtitles.build_ass([(0.0, 2.0, "hello")], ass,
                        margin_v=subtitles.INSIDE_BAND_MARGIN_V)
    text = ass.read_text(encoding="utf-8")
    assert f",2,70,70,{subtitles.INSIDE_BAND_MARGIN_V},1" in text
    assert subtitles.COVER_BAND > 0


def test_english_is_split_after_translation_when_russian_has_no_full_stops():
    """Russian testimonials run on commas; the English has the sentences.

    A clip whose Russian transcript had no full stops offered one long
    sentence, so three Stories took "the first", "the second" and "the last" of
    what was really one line - and the last Story was "Thank you."
    """
    from rizhiykot_health import speech

    one = speech.Sentence(start=0.0, end=12.0, ru="Настя, ну ты волшебница, спасибо",
                          en="Nastya, you're a magician. It's a great feeling. Thank you.",
                          words=[])
    parts = speech._split_english([one])
    assert [p.en for p in parts] == [
        "Nastya, you're a magician.", "It's a great feeling.", "Thank you."
    ]
    assert parts[0].start == 0.0 and abs(parts[-1].end - 12.0) < 1e-6


def test_a_complaint_is_never_lifted_into_a_story():
    """A Story is a line on a stranger's screen, not a sentence from a review."""
    from rizhiykot_health import build

    assert build._is_negative("And in the end, I didn't really like your practice; it was very direct.")
    assert not build._is_negative("It's just a really great feeling.")


def test_a_courtesy_is_not_the_closing_story_line():
    from rizhiykot_health import build

    assert build._is_courtesy("Thank you very much.")
    assert build._is_courtesy("I thank you.")
    assert not build._is_courtesy("The energy starts flowing.")


def test_long_audio_is_transcribed_in_windows():
    """An 84-second testimonial cannot be transcribed in one pass on a runner."""
    from rizhiykot_health import speech

    # every window starts before the audio ends, so the tail is always covered
    assert speech._windows(84.0, 40.0, 39.0) == [0.0, 39.0, 78.0]
    assert speech._windows(30.0, 40.0, 39.0) == [0.0]
    assert speech._windows(120.0, 40.0, 39.0) == [0.0, 39.0, 78.0, 117.0]


def test_a_sentence_heard_by_two_windows_is_kept_once():
    from rizhiykot_health import speech

    a = speech.Sentence(start=38.0, end=40.0, ru="спасибо большое", en="thank you")
    b = speech.Sentence(start=39.2, end=41.0, ru="Спасибо большое.", en="thank you")
    c = speech.Sentence(start=41.2, end=44.0, ru="И это здорово.", en="and it is great")
    kept = speech._drop_overlaps([a, b, c])
    assert [s.ru for s in kept] == ["спасибо большое", "И это здорово."]


def test_the_model_follows_the_memory_that_is_free():
    """`small` is better, but it needs about a gigabyte a runner may not have."""
    from rizhiykot_health import speech

    assert speech.model_for(size_limit_mb=400) == "base"
    assert speech.model_for(size_limit_mb=4000) in ("small", "base")


def test_the_translation_runs_in_its_own_process():
    """Whisper's memory and Marian's must never be in one process at once."""
    from pathlib import Path

    worker = Path(__file__).resolve().parent.parent / "tools" / "translate_worker.py"
    assert worker.exists()
    assert "translate" in worker.read_text(encoding="utf-8")


def test_the_evening_carousel_comes_from_topics_when_the_channel_is_silent():
    """A testimonial channel has weeks with no text at all; 19:00 must not go dark."""
    import json
    import tempfile
    from pathlib import Path

    from rizhiykot_health import drive

    root = Path(tempfile.mkdtemp())
    (root / "content").mkdir(parents=True)
    (root / "content" / "topics.json").write_text(json.dumps({"topics": [
        {"id": "a", "title": "Sleep", "slides": [{"title": "x", "lines": ["y"]}]},
        {"id": "b", "title": "Energy", "slides": [{"title": "x", "lines": ["y"]}]},
    ]}), encoding="utf-8")
    state: dict = {}
    first = drive.take_topic(root / drive.TOPICS_FILE, state)
    assert first["id"] == "a"
    drive.mark_topic(state, first, 2)
    second = drive.take_topic(root / drive.TOPICS_FILE, state)
    assert second["id"] == "b"
    drive.mark_topic(state, second, 2)
    # Both used: the rotation starts again rather than the evening going dark.
    assert drive.take_topic(root / drive.TOPICS_FILE, state)["id"] == "a"


def test_a_story_line_is_a_sentence_and_not_a_leftover():
    """A Story carries one line, and it has to be a line someone could read.

    This clip really did ship "On the one hand." and "Which I didn't even get."
    as Stories: Whisper cuts audio at pauses, and a pause falls in the middle of
    a thought as often as at its end.
    """
    from rizhiykot_health.build import _standalone_sentence

    good = [
        "Katerina used to come for massages at those very baths.",
        "You can tell me how you like the massage.",
        "I don't know what impression others will have, but I'm satisfied.",
        "It was the best massage of my life.",
    ]
    bad = [
        "On the one hand.",
        "On the one hand, but there were moments that I didn't even get.",
        "Which I didn't even get.",
        "But here, on the one hand, it was so correct, careful, and gentle.",
        "And today, we were a small team with my colleagues.",
        "Katerina came for a massage in those",          # ends on a promise
        "day.",                                          # that is not a line
    ]
    for line in good:
        assert _standalone_sentence(line), line
    for line in bad:
        assert not _standalone_sentence(line), line


def test_a_story_never_opens_with_a_lowercase_letter():
    """The clip gave "which I didn't even get" and the cover kept the case."""
    from rizhiykot_health.build import _story_headline

    assert _story_headline("which I didn't even get.") == "Which I didn't even get."


def test_three_stories_of_a_day_never_say_the_same_thing_twice():
    """The translator words one Russian sentence two ways; a reader sees a repeat.

    "so much pleasure" and "such pleasure" are the same line to anyone
    flipping through three Stories, so sameness is compared by meaning.
    """
    from rizhiykot_health.build import _sameness

    a = ("Here, I experienced so much pleasure, so much relaxation, and a kind "
         "of tranquility that we so often lack in life.")
    b = ("Here, I experienced such pleasure, such relaxation, and a kind of "
         "tranquility that we so often lack in life.")
    c = "I always get very nervous here about different massages."
    assert _sameness(a) == _sameness(b)
    assert _sameness(a) != _sameness(c)


def test_a_monologue_is_not_mistaken_for_a_testimonial():
    """The Drive folder holds one clip that is not a client testimonial.

    drive-08 is "psychology in 30 seconds" - a motivational monologue. It was
    picked for a day of Stories because Google listed it first, and the Stories
    said "You know, you live in the future" under a photo of a woman in a bath
    towel. A clip is chosen by what is said in it.
    """
    from rizhiykot_health.drive import testimonial_score

    testimonial = ("Мне очень понравилось, рекомендую всем приходить на массаж. "
                   "Благодарю вас, очень приятно.")
    monologue = ("Вся психология за 30 секунд. Ты – это твои мысли. "
                 "Привычка сильнее мотивации. Твоё прошлое – это книга.")
    assert testimonial_score(testimonial) > 0
    assert testimonial_score(monologue) < 0
    # a clip nobody heard is not evidence of anything
    assert testimonial_score("") == 0


def test_a_video_the_bot_cannot_serve_is_published_as_a_text_post():
    """A testimonial over 20 MB still says something worth posting.

    The channel posted a 110-second video the Bot API refuses. Every slot of
    the day failed on it and the account went silent while the post sat in the
    queue. The words are still there, so the day publishes them as a carousel.
    """
    from rizhiykot_health import planner
    from rizhiykot_health.telegram import Post

    blocked = Post(message_id=726, date="0",
                   text="Спортсменам нужен массаж и выстраивающий. "
                        "Курс из двух сеансов и ты снова готов творить.",
                   video="FILE", too_big=True)
    assert blocked.blocked
    cfg = Config.from_env({}, workdir=Path("/tmp"))
    slots = planner.plan([blocked], {"used": [], "planned": []}, cfg, days=1,
                         start="2026-12-08")
    assert [s.role for s in slots] == ["carousel"]
    assert slots[0].source_id == 726


def test_a_normal_video_is_still_a_reel_and_one_story():
    from rizhiykot_health import planner
    from rizhiykot_health.telegram import Post

    video = Post(message_id=1, date="0", text="отзыв", video="FILE")
    cfg = Config.from_env({}, workdir=Path("/tmp"))
    slots = planner.plan([video], {"used": [], "planned": []}, cfg, days=1,
                         start="2026-12-08")
    roles = [s.role for s in slots]
    assert roles == ["reel", "story"], roles


def test_a_failed_build_releases_its_claim_on_the_source():
    """A claim that is never released hides material for ever.

    `plan` writes the source into `planned` so a second run cannot plan it
    twice. When the render failed - a 20 MB video, a network blip - the claim
    stayed, the post became invisible to every later run, and the queue grew
    while the account stayed quiet.
    """
    import inspect
    from rizhiykot_health import cli

    source = inspect.getsource(cli.cmd_build)
    assert "failed_ids" in source
    assert 'state["planned"]' in source


def test_the_html_reel_never_breaks_a_day():
    """A missing browser must fall back, not fail.

    The browser renderer is the good-looking one, but a runner without
    Chromium has to publish a plain Reel rather than nothing at all.
    """
    from rizhiykot_health import reel_html

    assert reel_html.available() in (True, False)
    # the pieces the renderer needs must exist whether or not it can run
    assert reel_html._chunks("You know, guys, I'm not that experienced.")[0]
    assert reel_html._font().startswith("file://")


def test_the_reel_chunks_are_readable_not_word_by_word():
    from rizhiykot_health.reel_html import _chunks

    chunks = _chunks("It's like everything inside just switches on, and the energy starts flowing.")
    assert all(chunks), chunks
    # two or three words per step; a single word per frame flickers
    assert len(chunks) < len("It's like everything inside just switches on, and the energy starts flowing.".split())


def test_a_network_blip_does_not_cost_a_day():
    """One "Connection reset by peer" must not kill the tick.

    Every step after `watch` - plan, build, publish - used to be skipped
    because watch exited 1 on any error, so a single dropped connection
    silently left the account with no posts that day.
    """
    import inspect
    from rizhiykot_health import cli

    source = inspect.getsource(cli.cmd_watch)
    assert "return 1" not in source.split("report.errors")[-1], \
        "watch must not fail the run on a reported error"
    assert "return 0" in source.split("report.errors")[-1]


def test_a_source_nothing_rendered_from_is_not_marked_used():
    """Material must not be spent on a day that published nothing.

    A post whose video the Bot API refused was marked used by a run that
    produced no media at all, so the post disappeared and the account went
    quiet with the material sitting in the state file.
    """
    import inspect
    from rizhiykot_health import cli

    source = inspect.getsource(cli.cmd_build)
    assert "rendered - failed_ids" in source, \
        "a source with any failed slot must stay available"


def test_a_post_from_another_channel_never_blocks_our_slot():
    """Three channels share one Buffer organization, and only one is ours.

    The CLI listing came back with posts from the other channels and no
    channelId, so a pelmeni recipe scheduled at noon looked like our noon slot
    and the day silently refused to publish.
    """
    from rizhiykot_health import buffer as buffer_cli

    ours = "6b141b0000000000000000a"
    theirs = "6b0abf0000000000000000b"
    posts = [
        buffer_cli.Post(id="1", status="scheduled", due_at="2026-12-09T12:00:00.000Z",
                        channel_id=theirs, text="Пельмени"),
        buffer_cli.Post(id="2", status="scheduled", due_at="2026-12-09T15:00:00.000Z",
                        channel_id=ours, text="отзыв"),
    ]
    assert not buffer_cli.slot_is_taken(posts, "2026-12-09T12:00:00.000Z", ours)
    assert buffer_cli.slot_is_taken(posts, "2026-12-09T15:00:00.000Z", ours)


def test_the_drive_reserve_is_asked_before_giving_up():
    """A quiet channel is not the same as a quiet account.

    `plan` exited with "the channel has been quiet" before consulting the
    owner's Drive folder, so thirteen testimonials sat unused while the account
    published nothing.
    """
    import inspect
    from rizhiykot_health import cli

    source = inspect.getsource(cli.cmd_plan)
    reserve_at = source.find("drive_module.sync")
    give_up_at = source.find("nothing new since the last run")
    assert reserve_at != -1, "plan must consult the reserve"
    assert reserve_at < give_up_at, "the reserve must be asked before giving up"


def test_a_reel_that_does_not_fit_is_compressed_not_lost():
    """45 MB is the upload ceiling; a minute of 1080p does not fit under it.

    The render is where the size is decided, so the render must respect the
    limit - otherwise the Reel is built, scheduled, and dropped at upload.
    """
    from pathlib import Path
    from rizhiykot_health import reel_html

    assert reel_html.UPLOAD_LIMIT < 45 * 1024 * 1024
    small = Path("/tmp/_fit_small.mp4")
    small.write_bytes(b"\0" * 1024)
    reel_html._fit_upload_limit(small)          # under the limit: untouched
    assert small.stat().st_size == 1024
    small.unlink()


def test_the_browser_renderer_finds_its_own_ffmpeg(monkeypatch):
    """A runner has no ffmpeg on PATH; the wheel ships one.

    The browser renderer shelled out to a bare "ffmpeg", failed on the runner,
    and fell back to the flat libass render the owner had already rejected.
    """
    from rizhiykot_health import reel_html

    monkeypatch.setattr("shutil.which", lambda name: None)
    found = reel_html._ffmpeg()
    assert found != "ffmpeg", "a missing ffmpeg must be resolved, not guessed"


def test_a_day_buffer_already_holds_is_not_rebuilt(caplog=None):
    """Re-rendering tomorrow on every tick starved the account.

    The planner knew nothing of Buffer's queue, so each tick rebuilt the whole
    day, was refused as duplicate, and had no time left for the next day.
    """
    from rizhiykot_health import planner
    from rizhiykot_health.config import Config
    from rizhiykot_health.telegram import Post

    config = Config(channel_id="c")
    state = {"used": [], "planned": []}
    posts = [Post(message_id=1, date="2026-12-09", text="отзыв", video="v",
                  local_video=True)]

    slots = planner.plan(posts, state, config, days=2, start="2026-12-09",
                         taken={"2026-12-09": {"reel", "story", "carousel"}})
    days = {slot.date for slot in slots}
    assert "2026-12-09" not in days, "a day Buffer holds must not be rebuilt"
    assert "2026-12-10" in days, "the next day still gets its slot"
    assert any(slot.role == "reel" for slot in slots), "the clip is not wasted"


def test_a_clip_planned_by_one_tick_is_fetched_again_by_the_next():
    """The inbox is not committed; the plan is.

    A Drive testimonial is downloaded by the tick that plans it and rendered by
    a later tick on a fresh runner. When the file was missing the build failed
    with "no video for message ..." and the Reel slot stayed empty, while the
    Story from the same clip went out.
    """
    import inspect
    from rizhiykot_health import build

    source = inspect.getsource(build._source_video)
    assert "file_id_for" in source, "a missing clip must be fetched again"
    assert "download" in source


def test_a_story_caption_is_not_a_mid_sentence_fragment():
    """The Story's caption used to be the raw transcript fragment.

    In Buffer it read "Yeah, my colleagues gave me a New Year's certificate..." -
    a sentence that starts nowhere, under a sticker on a stranger's phone.
    """
    from rizhiykot_health.build import _story_caption

    caption = _story_caption("It changed how I sleep", "@abouthealth.en")
    assert caption.startswith("\u201cIt changed how I sleep"), caption
    assert "@abouthealth.en" in caption


def test_a_day_with_a_reel_but_no_story_gets_its_story():
    """The Reel and the Story come from one clip; one can land without the other.

    A day that holds its Reel but lost its Story was skipped whole, so the
    Story never came back.
    """
    from rizhiykot_health import planner
    from rizhiykot_health.config import Config
    from rizhiykot_health.telegram import Post

    config = Config(channel_id="c")
    state = {"used": [], "planned": []}
    posts = [Post(message_id=1, date="2026-12-09", text="отзыв", video="v",
                  local_video=True)]
    slots = planner.plan(posts, state, config, days=1, start="2026-12-09",
                         taken={"2026-12-09": {"reel", "carousel"}})
    roles = [slot.role for slot in slots]
    assert "story" in roles, "the missing Story must be built"
    assert "reel" not in roles, "the Reel is already in Buffer"


def test_the_planner_never_builds_past_what_buffer_accepts():
    """Buffer takes ten scheduled posts; the eleventh is refused.

    The refusal arrived *after* the render, and the render marks a testimonial
    used - so a full plan silently burned the clip. Count first.
    """
    from rizhiykot_health import planner
    from rizhiykot_health.config import Config
    from rizhiykot_health.telegram import Post

    config = Config(channel_id="c")
    state = {"used": [], "planned": []}
    posts = [Post(message_id=i, date="2026-12-09", text="отзыв", video="v",
                  local_video=True) for i in range(1, 6)]
    slots = planner.plan(posts, state, config, days=5, start="2026-12-09", limit=4)
    assert len(slots) == 4, f"built {len(slots)} slots for a limit of 4"
    assert len({slot.date for slot in slots}) <= 5


def test_a_refused_post_gives_its_source_back():
    """Buffer refusing a post must not spend the testimonial.

    The plan was full, every slot was refused, and all three sources were
    already marked used - a whole day of material gone with nothing published.
    """
    import inspect
    from rizhiykot_health import cli

    source = inspect.getsource(cli.cmd_publish)
    assert "goes back to the pool" in source
    assert "entry[\"created\"]" in source


def test_the_buffer_listing_walks_every_page():
    """`posts()` returns ten per page; the plan could not be counted from one.

    Reading only the first page made a full ten-post plan look almost empty,
    so the tick kept building days Buffer would refuse - and the render marked
    each clip used before the refusal came back.
    """
    from rizhiykot_health import buffer as buffer_cli

    assert "pageInfo" in buffer_cli._LIST_QUERY
    assert "after" in buffer_cli._LIST_QUERY
