"""Вставка текста в приложение, где стоит курсор: через буфер обмена и Cmd+V (работает везде, быстро, поддерживает кириллицу).
Прежний буфер обмена возвращается. Нужно разрешение «Универсальный доступ» (Accessibility) для программы, из которой запущено."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from functools import cache

from spoke.keys import MODIFIERS, REPLAY_MARKER

CLAIM_TIMEOUT = 1.5
MODIFIER_RELEASE_TIMEOUT = 1.0

_ENV = {**os.environ, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}


def get_clipboard() -> str | None:
    try:
        return subprocess.run(["pbpaste"], capture_output=True, env=_ENV, timeout=2).stdout.decode("utf-8", "replace")
    except Exception:
        return None


def set_clipboard(text: str) -> None:
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), env=_ENV, timeout=2, check=False)


def press_command_key(keycode: int, pid: int | None = None) -> None:
    import Quartz
    source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    for pressed in (True, False):
        event = Quartz.CGEventCreateKeyboardEvent(source, keycode, pressed)
        Quartz.CGEventSetFlags(event, Quartz.kCGEventFlagMaskCommand)
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGEventSourceUserData, REPLAY_MARKER)
        if pid is None:
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        else:
            Quartz.CGEventPostToPid(pid, event)


def press_cmd_v() -> None:
    press_command_key(9)


class PasteError(RuntimeError):
    pass


def can_post_events() -> bool:
    import Quartz
    return bool(Quartz.CGPreflightPostEventAccess())


def wait_for_modifiers_release(timeout: float = MODIFIER_RELEASE_TIMEOUT) -> bool:
    import Quartz
    deadline = time.monotonic() + timeout
    while Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateHIDSystemState) & MODIFIERS:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


@cache
def _provider_class():
    import objc
    from Foundation import NSObject

    class SpokePasteProvider(NSObject, protocols=[objc.protocolNamed("NSPasteboardItemDataProvider")]):
        def initWithText_(self, text):
            self = objc.super(SpokePasteProvider, self).init()
            if self is None:
                return None
            self.text = text
            self.served = threading.Event()
            return self

        def pasteboard_item_provideDataForType_(self, board, item, kind):
            item.setString_forType_(self.text, kind)
            self.served.set()

        def pasteboardFinishedWithDataProvider_(self, board):
            pass

    return SpokePasteProvider


def _readable_snapshot(board):
    from AppKit import NSPasteboardItem

    saved, skipped = [], 0
    for item in board.pasteboardItems() or []:
        snapshot, stored = NSPasteboardItem.alloc().init(), False
        for kind in item.types():
            data = item.dataForType_(kind)
            if data is not None and snapshot.setData_forType_(data, kind):
                stored = True
            else:
                skipped += 1
        if stored:
            saved.append(snapshot)
    return saved, skipped


def _paste_claimed(text: str) -> tuple[str, int]:
    from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString

    board = NSPasteboard.generalPasteboard()
    saved, skipped = _readable_snapshot(board)
    provider = _provider_class().alloc().initWithText_(text)
    item = NSPasteboardItem.alloc().init()
    if not item.setDataProvider_forTypes_(provider, [NSPasteboardTypeString]):
        set_clipboard(text)
        press_cmd_v()
        return "unverified", skipped
    board.clearContents()
    if not board.writeObjects_([item]):
        raise PasteError("Не удалось положить текст в буфер обмена.")
    own_count = board.changeCount()
    press_cmd_v()
    if provider.served.wait(CLAIM_TIMEOUT):
        time.sleep(0.05)
        _restore_clipboard(board, own_count, saved)
        return "pasted", skipped
    if board.changeCount() == own_count:
        board.clearContents()
        board.setString_forType_(text, NSPasteboardTypeString)
    return "unclaimed", skipped


def _snapshot_clipboard():
    from AppKit import NSPasteboard, NSPasteboardItem

    board = NSPasteboard.generalPasteboard()
    initial_count = board.changeCount()
    saved = []
    for item in board.pasteboardItems() or []:
        snapshot = NSPasteboardItem.alloc().init()
        for kind in item.types():
            data = item.dataForType_(kind)
            if data is None or not snapshot.setData_forType_(data, kind):
                raise RuntimeError("Буфер обмена нельзя безопасно сохранить. Текст поля не заменён.")
        saved.append(snapshot)
    if board.changeCount() != initial_count:
        raise RuntimeError("Буфер обмена изменился. Повторите оформление текста.")
    return board, initial_count, saved


def _restore_clipboard(board, own_count: int, saved) -> None:
    if board.changeCount() == own_count:
        board.clearContents()
        if saved:
            board.writeObjects_(saved)


def paste_into_application(text: str, pid: int | None, validate, confirm) -> str | None:
    """Paste through the editor while preserving all available clipboard formats."""
    from AppKit import NSPasteboardTypeString

    board, initial_count, saved = _snapshot_clipboard()
    validate()
    if board.changeCount() != initial_count:
        raise RuntimeError("Буфер обмена изменился. Повторите оформление текста.")

    own_count = board.clearContents()
    try:
        if not board.setString_forType_(text, NSPasteboardTypeString):
            raise RuntimeError("Не удалось подготовить вставку.")
        own_count = board.changeCount()
        validate()
        if board.changeCount() != own_count:
            raise RuntimeError("Буфер обмена изменился. Повторите оформление текста.")
        press_command_key(9, pid)
        return confirm()
    finally:
        _restore_clipboard(board, own_count, saved)


def copy_from_application(pid: int, validate) -> str | None:
    from AppKit import NSPasteboardTypeString

    board, initial_count, saved = _snapshot_clipboard()
    validate()
    if board.changeCount() != initial_count:
        raise RuntimeError("Буфер обмена изменился. Повторите оформление текста.")
    press_command_key(8, pid)  # C
    deadline = time.monotonic() + 0.35
    while time.monotonic() < deadline:
        copied_count = board.changeCount()
        if copied_count != initial_count:
            try:
                validate()
                return board.stringForType_(NSPasteboardTypeString)
            finally:
                _restore_clipboard(board, copied_count, saved)
        time.sleep(0.015)
    return None


def _on_main_thread() -> bool:
    from Foundation import NSThread
    return bool(NSThread.isMainThread())


def paste_text(text: str, restore: bool = True, trailing_space: bool = False) -> dict:
    """Paste text into the focused application and report whether it took the text."""
    if not text:
        return {"result": "empty"}
    text += " " if trailing_space else ""
    if not can_post_events():
        set_clipboard(text)
        raise PasteError("Нет разрешения «Универсальный доступ», поэтому Spoke не может вставить текст. "
                         "Текст в буфере обмена: вставьте его ⌘V.")
    released = wait_for_modifiers_release()
    if restore and not _on_main_thread():
        result, skipped = _paste_claimed(text)
    else:
        set_clipboard(text)
        press_cmd_v()
        result, skipped = "unverified", 0
    return {"result": result, "modifiers_released": released, "clipboard_skipped": skipped}
