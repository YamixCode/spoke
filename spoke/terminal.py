"""Format the current terminal draft through its registered editor."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import tempfile
import socket
import subprocess
import time
from pathlib import Path

from spoke.terminal_editor import ROOT, receive, send, socket_path, surface_id

CMUX = "/Applications/cmux.app/Contents/Resources/bin/cmux"


def _cmux(*arguments):
    result = subprocess.run([CMUX, *arguments], capture_output=True, timeout=3)
    error = result.stderr.decode("utf-8", errors="replace")
    if result.returncode and ("Access denied" in error or "Доступ запрещён" in error):
        raise RuntimeError("cmux разрешает доступ только своим процессам. Запустите Spoke из cmux.")
    if result.returncode:
        raise RuntimeError(f"cmux не выполнил {arguments[0]} (код {result.returncode}).")
    if arguments[0] == "send-key":
        return ""
    return _decode_cmux(result.stdout, arguments[0])


def _decode_cmux(data: bytes, operation: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RuntimeError(f"cmux вернул повреждённый UTF-8 ({operation}, байт {error.start}).") from error


def focused_surface():
    focused = json.loads(_cmux("--json", "--id-format", "both", "identify", "--no-caller"))["focused"]
    return (focused["workspace_id"], surface_id(focused["surface_id"])) if focused and focused.get("surface_type") == "terminal" else None


def _editor_kind(surface):
    try:
        registered, tty, phase = (ROOT / (surface + ".tty")).read_text().split()
        if not registered.isdecimal() or not re.fullmatch(r"ttys\d+", tty):
            raise ValueError()
        if surface.startswith("local-") and surface != f"local-{tty}":
            raise ValueError()
        records = subprocess.run(["/bin/ps", "-t", tty, "-o", "pid=,ppid=,pgid=,tpgid=,comm="],
                                 capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
                                 check=True, timeout=2).stdout
        rows = [line.split(None, 4) for line in records.splitlines()]
        parents = {row[0]: row[1] for row in rows}
        for pid, _, group, foreground, command in rows:
            if pid != foreground or group != foreground:
                continue
            ancestor = pid
            while ancestor in parents and ancestor != registered:
                ancestor = parents[ancestor]
            name = Path(command).name.lstrip("-")
            if ancestor == registered and (pid == registered and name == "zsh" and phase == "prompt" or name in ("codex", "claude")):
                if name != "zsh" and not _uses_spoke_editor(pid):
                    break
                return "zsh" if name == "zsh" else "editor"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    raise RuntimeError("Для этой вкладки не подключён редактор Spoke. Откройте новую вкладку zsh с интеграцией Spoke.")


def _uses_spoke_editor(pid):
    variables = subprocess.run(
        ["/bin/ps", "eww", "-p", str(pid), "-o", "command="],
        capture_output=True, timeout=2, check=True).stdout.split()
    editor = os.fsencode(ROOT / "editor")
    return b"VISUAL=" + editor in variables and b"EDITOR=" + editor in variables


def _apple_terminal_target():
    script = 'tell application id "com.apple.Terminal" to return tty of selected tab of front window'
    try:
        result = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, timeout=8)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("Terminal не ответил. Проверьте запрос на доступ в разделе «Автоматизация».") from error
    if result.returncode and b"-1743" in result.stderr:
        raise RuntimeError("Разрешите Spoke доступ к Terminal в «Конфиденциальность и безопасность → Автоматизация».")
    tty = Path(os.fsdecode(result.stdout.strip())).name
    if result.returncode or not re.fullmatch(r"ttys\d+", tty):
        raise RuntimeError("Terminal не сообщил активную вкладку.")
    return "Terminal", f"local-{tty}"


def capture_apple_terminal(pid, is_focused):
    from Quartz import (CGEventCreateKeyboardEvent, CGEventPostToPid, CGEventSetFlags,
                        CGEventSetIntegerValueField, kCGEventFlagMaskControl, kCGEventSourceUserData)
    from spoke.keys import REPLAY_MARKER

    if not any(ROOT.glob("local-ttys*.tty")):
        raise RuntimeError("Для оформления в Terminal.app откройте новую вкладку zsh с интеграцией Spoke.")

    def send_key(target, key):
        if not is_focused() or _apple_terminal_target() != target:
            raise RuntimeError("Вкладка Terminal изменилась. Оформление остановлено.")
        for pressed in (True, False):
            event = CGEventCreateKeyboardEvent(None, {"ctrl+x": 7, "ctrl+g": 5}[key], pressed)
            CGEventSetFlags(event, kCGEventFlagMaskControl)
            CGEventSetIntegerValueField(event, kCGEventSourceUserData, REPLAY_MARKER)
            CGEventPostToPid(pid, event)

    if not is_focused():
        raise RuntimeError("Поставьте курсор в строку ввода Terminal.")
    return TerminalField.capture(is_focused, identify=_apple_terminal_target, send_key=send_key)


def capture_terminal(is_focused):
    if not is_focused():
        raise RuntimeError("Поставьте курсор в строку ввода cmux.")
    return TerminalField.capture(is_focused)


class TerminalField:
    @classmethod
    def capture(cls, is_focused, target=None, *, identify=None, send_key=None):
        identify = identify or focused_surface
        target = target or identify()
        if target is None:
            raise RuntimeError("Поставьте курсор в строку ввода cmux.")
        _, surface = target
        kind = _editor_kind(surface)
        field = cls()
        field._target, field._is_focused, field._kind = target, is_focused, kind
        field._identify = identify
        field._send_key = send_key or _send_cmux_key
        field._stack = contextlib.ExitStack()
        try:
            path = Path(socket_path(surface))
            listener = field._stack.enter_context(socket.socket(socket.AF_UNIX))
            lock = field._stack.enter_context(path.with_suffix(".lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("Эта вкладка уже оформляет черновик.") from error
            path.unlink(missing_ok=True)
            listener.bind(str(path))
            field._stack.callback(path.unlink, missing_ok=True)
            listener.listen(2)
            listener.settimeout(4)
            field._listener = listener
            field._validate()
            if kind == "zsh":
                field._send_key(target, "ctrl+x")
            field._send_key(target, "ctrl+g")
            connection, _ = listener.accept()
            field._connection = field._stack.enter_context(connection)
            connection.settimeout(5)
            field._stream = field._stack.enter_context(connection.makefile("rb"))
            draft = receive(field._stream)
            if draft.get("kind") != kind or not isinstance(draft.get("text"), str):
                raise RuntimeError("Терминал не передал редактируемый черновик.")
            field.text = draft["text"]
            if not field.text.strip():
                raise RuntimeError("В строке ввода нет текста для оформления.")
            field._validate()
            return field
        except BaseException as error:
            field.close()
            if isinstance(error, (OSError, ValueError, subprocess.SubprocessError)):
                raise RuntimeError("Терминал не открыл черновик. Проверьте фокус и привязку внешнего редактора.") from error
            raise

    def _validate(self):
        if not self._is_focused() or self._identify() != self._target:
            raise RuntimeError("Вкладка терминала изменилась. Оформление остановлено.")

    def replace(self, text):
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("Получен пустой ответ. Черновик сохранён.")
        self._validate()
        send(self._connection, {"text": text})
        confirmed = receive(self._stream)
        if confirmed.get("confirmed") != text:
            raise RuntimeError("Редактор терминала не подтвердил замену.")
        if self._kind == "editor" and text != self.text:
            self._stream.read(1)
            time.sleep(0.15)
            self._validate()
            _, surface = self._target
            if _editor_kind(surface) != "editor":
                raise RuntimeError("Программа терминала изменилась во время оформления.")
            self._send_key(self._target, "ctrl+g")
            connection, _ = self._listener.accept()
            with connection, connection.makefile("rb") as stream:
                connection.settimeout(3)
                draft = receive(stream)
                send(connection, {"keep": True})
                confirmed = {"confirmed": draft.get("text") if draft.get("kind") == "editor" else None}
        elif self._kind == "zsh":
            connection, _ = self._listener.accept()
            with connection, connection.makefile("rb") as stream:
                connection.settimeout(3)
                confirmed = receive(stream)
        if confirmed.get("confirmed") != text:
            raise RuntimeError("Редактор терминала не подтвердил замену.")
        self._validate()
        return text != self.text

    def close(self):
        self._stack.close()


def _send_cmux_key(target, key):
    _cmux("send-key", "--workspace", target[0], "--surface", target[1], key)


def install_integration():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    for source, name in (("terminal_editor.py", "editor"), ("terminal.zsh", "init.zsh")):
        asset = Path(__file__).with_name(source)
        if not asset.is_file() and os.environ.get("RESOURCEPATH"):
            asset = Path(os.environ["RESOURCEPATH"]) / "terminal" / source
        destination = ROOT / name
        data = asset.read_bytes()
        if destination.is_file() and destination.read_bytes() == data and os.access(destination, os.X_OK):
            continue
        with tempfile.NamedTemporaryFile(dir=ROOT, delete=False) as output:
            temp = Path(output.name)
            try:
                output.write(data)
                output.close()
                temp.chmod(0o700)
                temp.replace(destination)
            finally:
                temp.unlink(missing_ok=True)


def enable_integration():
    install_integration()
    startup = Path(os.environ.get("ZDOTDIR") or Path.home()) / ".zshrc"
    line = '[[ -r "$HOME/.config/spoke/terminal/init.zsh" ]] && source "$HOME/.config/spoke/terminal/init.zsh"'
    if not startup.exists() or line not in startup.read_text().splitlines():
        with startup.open("a") as output:
            output.write("\n" + line + "\n")


if __name__ == "__main__":
    enable_integration()
