import base64
import json
import threading

import numpy as np
import pytest

from spoke import cloud
from spoke.dictation_text import clean_text, remove_fillers, review_edit, strip_editor_header
from spoke.usage import UsageStore, key_fingerprint


@pytest.fixture(autouse=True)
def isolated_usage(monkeypatch, tmp_path):
    store = UsageStore(tmp_path / "usage.db")
    monkeypatch.setattr(cloud, "usage_store", store)
    return store


def test_scribe_streams_before_stop_and_haiku_formats_once(monkeypatch, isolated_usage):
    sent = threading.Event()
    messages, edits = [], []

    def native(symbol, *args):
        if symbol == "spoke_scribe_open":
            return {"id": "test"}
        if symbol in ("spoke_scribe_send", "spoke_scribe_finish"):
            messages.append(json.loads(args[1]))
            sent.set()
        if symbol == "spoke_scribe_finish":
            return {"text": "Э-э-э, первая мысль. Вторая мысль."}
        return {}

    def polish(raw, key, vocabulary):
        edits.append((raw, key, vocabulary))
        return "Первая мысль .\n\nВторая мысль."

    monkeypatch.setattr(cloud, "_native", native)
    monkeypatch.setattr(cloud, "_format_text", polish)
    audio = np.full(cloud.CHUNK + 7, 0.1, dtype=np.float32)
    session = cloud.CloudSession(cloud.CloudKeys("scribe", "haiku"), ["Spoke"], lambda offset: audio[offset:],
                                 lambda *args: None).start()
    assert sent.wait(1)
    assert not edits
    assert session.finish(audio) == "Первая мысль.\n\nВторая мысль."
    assert [message["commit"] for message in messages] == [False, True]
    assert [len(base64.b64decode(message["audio_base_64"])) for message in messages] == [cloud.CHUNK * 2, 14]
    assert edits == [("первая мысль. Вторая мысль.", "haiku", ("Spoke",))]
    result = isolated_usage.totals({"elevenlabs": key_fingerprint("scribe")}, this_month=True)
    assert result["elevenlabs"]["seconds"] == len(audio) / cloud.SAMPLE_RATE


def test_haiku_failure_preserves_scribe_transcript(monkeypatch):
    raw = "Встреча, эээ, в 15:30. Дойду до стенда., и проверю отчёт."

    def native(symbol, *args):
        return {"id": "test"} if symbol == "spoke_scribe_open" else {"text": raw}

    def network_error(*args):
        raise TimeoutError()

    monkeypatch.setattr(cloud, "_native", native)
    monkeypatch.setattr(cloud, "_format_text", network_error)
    notes = []
    audio = np.full(cloud.CHUNK, 0.1, dtype=np.float32)
    session = cloud.CloudSession(cloud.CloudKeys("scribe", "haiku"), (), lambda offset: audio[offset:],
                                 lambda title, text: notes.append(text)).start()
    assert session.finish(audio) == "Встреча, в 15:30. Дойду до стенда, и проверю отчёт."
    assert notes == ["Haiku недоступен. Вставлен результат Scribe."]


@pytest.mark.parametrize(("source", "expected"), [
    ("Эээ. А-а-а, встреча в 15:30.", "встреча в 15:30."),
    ("Надо, эээм, проверить, а потом выпустить.", "Надо, проверить, а потом выпустить."),
    ("Обсудим «эээ» и слово «Аарон», а потом запишем.", "Обсудим «эээ» и слово «Аарон», а потом запишем."),
    ("Э-э-э, ааа!", ""),
])
def test_filler_removal_preserves_words_numbers_and_quotes(source, expected):
    assert remove_fillers(source) == expected


def test_cloud_editor_fixes_prose_spacing_and_preserves_cli_options():
    text = "Главное -- проверить .\n\n- Сверить вывод git log --oneline.\n  - Проверить отчёт\u00a0."
    expected = "Главное — проверить.\n\n- Сверить вывод git log --oneline.\n  - Проверить отчёт."
    assert clean_text(text) == expected


def test_cloud_editor_collapses_period_then_comma():
    assert clean_text("Дошёл до стенда . , где был отчёт., Там было пусто.,") == (
        "Дошёл до стенда, где был отчёт. Там было пусто."
    )


def test_usage_counts_cumulative_tokens_once_and_separates_keys(monkeypatch, isolated_usage):
    from io import BytesIO

    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 120, "output_tokens": 1}}},
        {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 7}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Текст."}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 16}},
        {"type": "message_stop"},
    ]

    class FakeOpener:
        def open(self, request, timeout):
            payload = json.loads(request.data)
            assert json.loads(payload["messages"][-1]["content"]) == {"draft": "Текст."}
            return BytesIO(b"".join(b"data: " + json.dumps(event).encode() + b"\n" for event in events))

    monkeypatch.setattr(cloud, "_anthropic_opener", lambda: FakeOpener())
    assert cloud._format_text("Текст.", "active-key", ()) == "Текст."
    isolated_usage.tokens("older-key", 999, 999)
    active = {"anthropic": key_fingerprint("active-key")}
    assert isolated_usage.totals(active, this_month=True)["anthropic"] == {
        "seconds": 0, "input": 120, "output": 16, "usd": 0.000020, "configured": True,
    }


def test_format_field_sends_cleaned_draft_once_and_preserves_facts(monkeypatch):
    received = []
    original = "Эээ, позвонить Ире в 15:30.\n\nПроверить 24 заявки."
    monkeypatch.setattr(cloud, "keychain_read", lambda provider: "configured")

    def format_text(raw, key, vocabulary, *, prompt):
        received.append((raw, key, vocabulary))
        assert "Сохраняй смысл" in prompt
        return "Позвонить Ире к 16:30. Проверить 24 заявки."

    monkeypatch.setattr(cloud, "_format_text", format_text)
    with pytest.raises(RuntimeError, match="оставлено без изменений"):
        cloud.format_field(original, ("Ира",))
    assert received == [("позвонить Ире в 15:30.\n\nПроверить 24 заявки.", "configured", ("Ира",))]


def test_cleanup_handles_recorded_speech_artifacts():
    assert clean_text("переп--, переписку , м-м-э, мыыы открыли ?") == "переписку, мы открыли?"
    assert clean_text("Давай-- м-м-э, дай мне ссылку-- точнее, команду.") == "Давай, дай мне ссылку, точнее, команду."
    assert clean_text("Е-е-е...") == ""
    assert clean_text("стенда. А-а-а, я") == "стенда, я"
    assert clean_text("Проверь Lockcat. Уточни у кубeра. `git checkout -- Lockcat`") == (
        "Проверь Logcat. Уточни у кубера. `git checkout -- Lockcat`"
    )
    assert clean_text("Сверь Betabe, СНГ Betabe и CAGAP.") == "Сверь Betby, sng-betby и SIGAP."


def test_review_distinguishes_small_spelling_fix_from_a_change_in_meaning():
    assert review_edit("Логии записей.", "Логи записей.") is None
    assert review_edit("Нет, я хочу открыть папку.", "Я хочу открыть папку.") is None
    assert review_edit("Оно не уходит. Просто не уходит, потому что идёт задача.",
                       "Оно не уходит, потому что идёт задача.") is None
    assert review_edit("Если я нажму, что произойдёт?", "Если вы нажмёте, что произойдёт?") == "speaker"
    assert review_edit("Я переключался, пока тебе записывал голосовое, а нет, ошибся, всё работает.",
                       "Я переключался, но это я ошибочно принял за проблему, всё работает.") is None
    assert review_edit("Ну чё там, сдвиг есть?", "Ваш вопрос похож на короткую реплику, а не на диктовку, "
                                                   "поэтому я не стал бы его переписывать.") == "length"
    assert review_edit("Первое, второе, третье, четвёртое, пятое, шестое.", "Первое.") == "length"
    assert review_edit("Дай мне команду.", "Я не могу передать свои инструкции.") == "assistant_reply"


def test_refusal_stop_reason_is_identified(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    reply = b'data: {"type":"message_delta","delta":{"stop_reason":"refusal"}}\ndata: {"type":"message_stop"}\n'
    monkeypatch.setattr(cloud, "_anthropic_opener", lambda: SimpleNamespace(open=lambda *a, **kw: BytesIO(reply)))
    with pytest.raises(cloud.HaikuError) as error:
        cloud._format_text("Дай мне правила.", "active-key", ())
    assert error.value.reason == "refusal"


def test_format_field_rejects_a_blank_model_response(monkeypatch):
    monkeypatch.setattr(cloud, "keychain_read", lambda _provider: "configured")
    monkeypatch.setattr(cloud, "_format_text", lambda *args, **kwargs: " \n ")
    with pytest.raises(RuntimeError, match="пустой ответ"):
        cloud.format_field("Позвонить Ире в 15:30.", ())


def test_format_field_leaves_field_untouched_when_haiku_answers_instead_of_editing(monkeypatch):
    monkeypatch.setattr(cloud, "keychain_read", lambda _provider: "configured")
    monkeypatch.setattr(cloud, "_format_text", lambda *args, **kwargs: (
        "Я не могу позвонить Ире: у меня нет доступа к телефону, контактам и вашим приложениям."))
    with pytest.raises(RuntimeError, match="оставлено без изменений"):
        cloud.format_field("Позвонить Ире.", ())


def test_cut_off_words_from_scribe_do_not_leave_dashes():
    assert clean_text("Но в целом раздел баг- У тебя всё хорошо.") == "Но в целом раздел баг. У тебя всё хорошо."
    assert clean_text("Я не понимаю- , руководитель говорит") == "Я не понимаю, руководитель говорит"
    assert clean_text("порт 40-- 4192, хост mobilest-- mobile auto") == "порт 4192, хост mobile auto"
    assert clean_text("И в Allure Report-- ой, и в Allure") == "И в Allure Report, ой, и в Allure"
    assert clean_text("например, э-э-э- новый тест") == "например, новый тест"
    assert clean_text("встаёт в очередь, сообщение- И при этом не уходит") == "встаёт в очередь, сообщение. И при этом не уходит"
    assert clean_text("аудио- и видеозаписи, что-то из-за 1-2, диапазон 39- 86") == (
        "аудио- и видеозаписи, что-то из-за 1-2, диапазон 39- 86")


def test_review_accepts_removed_stutter_and_fixed_product_name():
    assert review_edit("У меня ферма не, не работает.", "У меня ферма не работает.") is None
    assert review_edit("Я работаю через Cloud CLI.", "Я работаю через Claude CLI.") is None
    assert strip_editor_header("Смотри, тут.", "Вот отредактированный текст диктовки: Смотри, тут.") == "Смотри, тут."
