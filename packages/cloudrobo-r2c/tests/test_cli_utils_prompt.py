"""The CLI secret prompt must stay cancelable with Ctrl+C on Windows.

``getpass`` reads key by key with ``msvcrt.getwch`` on Windows, which does not
return while Ctrl+C is pressed.  ``prompt_secret`` therefore keeps the main
thread out of that call (it waits on an event) and only reads in a helper
thread.  These tests pin the behaviour contract of that wrapper; the real
Ctrl+C path is exercised with a console event, not here.
"""

from __future__ import annotations

import getpass
import sys

import pytest
from cloudrobo_r2c.common import cli_utils


class _TtyStdin:
    def isatty(self) -> bool:
        return True


def _win_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "stdin", _TtyStdin())


def test_prompt_secret_calls_getpass_directly_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    prompts: list[str] = []
    monkeypatch.setattr(getpass, "getpass", lambda prompt: prompts.append(prompt) or "s3cret")

    assert cli_utils.prompt_secret("pw: ") == "s3cret"
    assert prompts == ["pw: "]


def test_prompt_secret_reads_through_helper_thread_on_windows_tty(monkeypatch):
    _win_tty(monkeypatch)
    import threading

    seen: list[str] = []

    def fake_getpass(prompt: str) -> str:
        seen.append(threading.current_thread().name)
        return "s3cret"

    monkeypatch.setattr(getpass, "getpass", fake_getpass)

    assert cli_utils.prompt_secret("pw: ") == "s3cret"
    # The blocking read happened off the main thread, so Ctrl+C can still
    # interrupt the main thread's event wait.
    assert seen == ["secret-prompt"]


def test_prompt_secret_reraises_reader_errors(monkeypatch):
    _win_tty(monkeypatch)

    def boom(prompt: str) -> str:
        raise RuntimeError("console unavailable")

    monkeypatch.setattr(getpass, "getpass", boom)

    with pytest.raises(RuntimeError, match="console unavailable"):
        cli_utils.prompt_secret("pw: ")


def test_resolve_password_prompts_through_the_wrapper(monkeypatch):
    prompts: list[str] = []
    monkeypatch.setattr(cli_utils, "prompt_secret", lambda prompt: prompts.append(prompt) or "pw")

    value = cli_utils.resolve_password(direct_password=None, password_env=None, should_prompt=True)

    assert value == "pw"
    assert prompts == ["Encrypted private key password: "]
