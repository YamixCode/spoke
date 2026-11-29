import sys
from types import SimpleNamespace

import pytest

from spoke import inject
from spoke import text_field


def test_paste_waits_for_modifiers_and_reports_whether_the_app_took_the_text(monkeypatch):
    calls = []
    monkeypatch.setattr(inject, "can_post_events", lambda: True)
    monkeypatch.setattr(inject, "wait_for_modifiers_release", lambda: calls.append(("wait",)) or True)
    monkeypatch.setattr(inject, "_on_main_thread", lambda: False)
    monkeypatch.setattr(inject, "set_clipboard", lambda text: calls.append(("set", text)))
    monkeypatch.setattr(inject, "press_cmd_v", lambda: calls.append(("paste",)))
    monkeypatch.setattr(inject, "_paste_claimed", lambda text: calls.append(("claimed", text)) or ("pasted", 1))
    assert inject.paste_text("Привет", restore=True, trailing_space=True) == {
        "result": "pasted", "modifiers_released": True, "clipboard_skipped": 1}
    assert calls == [("wait",), ("claimed", "Привет ")]
    calls.clear()
    assert inject.paste_text("Привет", restore=False)["result"] == "unverified"
    assert calls == [("wait",), ("set", "Привет"), ("paste",)]
    calls.clear()
    assert inject.paste_text("") == {"result": "empty"} and calls == []


def test_paste_without_accessibility_leaves_text_in_clipboard(monkeypatch):
    copied = []
    monkeypatch.setattr(inject, "can_post_events", lambda: False)
    monkeypatch.setattr(inject, "set_clipboard", copied.append)
    with pytest.raises(inject.PasteError, match="Универсальный доступ"):
        inject.paste_text("Текст")
    assert copied == ["Текст"]


class FakeItem:
    def __init__(self, data=None):
        self.data = dict(data or {})

    @classmethod
    def alloc(cls):
        return cls()

    def init(self):
        return self

    def types(self):
        return list(self.data)

    def dataForType_(self, kind):
        return self.data.get(kind)

    def setData_forType_(self, data, kind):
        self.data[kind] = data
        return True

    def setDataProvider_forTypes_(self, provider, kinds):
        self.provider = provider
        return True


class FakeBoard:
    def __init__(self, items):
        self.items, self.count, self.reader = items, 1, None

    def pasteboardItems(self):
        return self.items

    def clearContents(self):
        self.items, self.count = [], self.count + 1
        return self.count

    def writeObjects_(self, items):
        self.items, self.count = list(items), self.count + 1
        return True

    def setString_forType_(self, text, kind):
        self.items, self.count = [FakeItem({kind: text})], self.count + 1
        return True

    def changeCount(self):
        return self.count


class FakeProvider:
    def __init__(self):
        import threading
        self.served = threading.Event()

    @classmethod
    def alloc(cls):
        return cls()

    def initWithText_(self, text):
        self.text = text
        return self


def fake_appkit(monkeypatch, board):
    module = SimpleNamespace(NSPasteboard=SimpleNamespace(generalPasteboard=lambda: board),
                             NSPasteboardItem=FakeItem, NSPasteboardTypeString="public.utf8-plain-text")
    monkeypatch.setitem(sys.modules, "AppKit", module)
    monkeypatch.setattr(inject, "_provider_class", lambda: FakeProvider)
    monkeypatch.setattr(inject, "CLAIM_TIMEOUT", 0.05)


def test_claimed_paste_restores_readable_clipboard_and_skips_lazy_types(monkeypatch):
    board = FakeBoard([FakeItem({"public.png": b"img", "promised": None})])
    fake_appkit(monkeypatch, board)
    monkeypatch.setattr(inject, "press_cmd_v", lambda: board.items[0].provider.served.set())
    assert inject._paste_claimed("Привет") == ("pasted", 1)
    assert board.items[0].data == {"public.png": b"img"}


def test_unclaimed_paste_keeps_dictation_in_clipboard(monkeypatch):
    board = FakeBoard([FakeItem({"public.utf8-plain-text": "старое"})])
    fake_appkit(monkeypatch, board)
    monkeypatch.setattr(inject, "press_cmd_v", lambda: None)
    assert inject._paste_claimed("Привет") == ("unclaimed", 0)
    assert board.items[0].data == {"public.utf8-plain-text": "Привет"}


@pytest.mark.parametrize("copied", [None, "", "Исходный черновик.", "Другой текст."])
def test_browser_confirmation_rejects_an_unverified_replacement(monkeypatch, copied):
    field = text_field.EditableField(None, 1, None, "AXTextArea", "Исходный черновик.", True)
    monkeypatch.setitem(sys.modules, "ApplicationServices", SimpleNamespace(kAXSelectedTextRangeAttribute="AXRange"))
    monkeypatch.setattr(text_field, "_read", lambda *_args: None)
    monkeypatch.setattr(text_field.EditableField, "_check_unchanged", lambda *_args: None)
    monkeypatch.setattr(text_field.EditableField, "_select_web_text", lambda *_args: None)
    monkeypatch.setattr(text_field, "copy_from_application", lambda *_args: copied)

    with pytest.raises(RuntimeError, match="Веб-редактор не подтвердил текст"):
        field._verify_web_text("Новая редакция.")


def test_browser_confirms_model_result_even_when_ax_flattens_paragraphs(monkeypatch):
    field = text_field.EditableField(None, 1, None, "AXTextArea", "черновик", True)
    monkeypatch.setitem(sys.modules, "ApplicationServices", SimpleNamespace(kAXSelectedTextRangeAttribute="AXRange"))
    monkeypatch.setattr(text_field, "_read", lambda *_args: None)
    checks = []
    monkeypatch.setattr(text_field.EditableField, "_check_unchanged", lambda self, value: checks.append(value))
    monkeypatch.setattr(text_field.EditableField, "_select_web_text", lambda *args: None)
    expected = "Первое.\n\nВторое."
    observed = "Первое. Второе."
    monkeypatch.setattr(text_field, "copy_from_application", lambda *args: observed)
    with pytest.raises(RuntimeError):
        field._verify_web_text(expected, observed)
    monkeypatch.setattr(text_field, "copy_from_application", lambda *args: expected)
    field._verify_web_text(expected, observed)
    assert checks == [observed, observed]


def test_partial_browser_paste_cannot_report_success_through_replace(monkeypatch, tmp_path):
    original = "Исходный черновик."
    field = text_field.EditableField(None, 3, None, "AXTextArea", original, True)
    monkeypatch.setattr(text_field, "DATA_DIR", tmp_path)
    monkeypatch.setitem(sys.modules, "ApplicationServices", SimpleNamespace(kAXTextFieldRole="AXTextField", kAXSelectedTextRangeAttribute="range"))
    monkeypatch.setattr(text_field, "_read", lambda *_: None)
    monkeypatch.setattr(text_field.EditableField, "_check_unchanged", lambda *_: None)
    monkeypatch.setattr(text_field.EditableField, "_select_web_text", lambda *_: None)
    monkeypatch.setattr(text_field.EditableField, "_wait_for_change", lambda *_, **kw: "Обрезано")
    monkeypatch.setattr(text_field.EditableField, "_value", lambda _: "Обрезано")
    monkeypatch.setattr(text_field, "paste_into_application", lambda *args: "Обрезано")
    monkeypatch.setattr(text_field, "copy_from_application", lambda *args: "Обрезано")
    with pytest.raises(RuntimeError, match="не подтвердил"):
        field.replace("Полный текст после обработки редактором.")
    assert next((tmp_path / "recovery").glob("*.txt")).read_text() == original
