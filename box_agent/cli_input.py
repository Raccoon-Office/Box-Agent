"""Use the interactive CLI's single prompt_toolkit input for a whole turn."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from prompt_toolkit import PromptSession
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys

_cancel_turn: ContextVar[Callable[[], None] | None] = ContextVar("cli_cancel_turn", default=None)


@contextmanager
def watch_escape(terminal: Input | None, cancel: Callable[[], None]) -> Iterator[None]:
    """Attaching a prompt temporarily replaces this reader on both POSIX and Windows."""
    token = _cancel_turn.set(cancel)
    try:
        if terminal is None:
            yield
            return

        def on_input() -> None:
            keys = terminal.read_keys() + terminal.flush_keys()
            if any(key.key in (Keys.Escape, Keys.ControlC) for key in keys):
                cancel()

        with terminal.raw_mode(), terminal.attach(on_input):
            yield
    finally:
        _cancel_turn.reset(token)


async def read_choice(prompt_text: str) -> str:
    """Use a separate buffer without the command history or its completion bindings."""
    bindings = KeyBindings()

    @bindings.add(Keys.Escape, eager=True)
    def escape(event):
        event.app.exit(exception=KeyboardInterrupt())

    try:
        return (await PromptSession(key_bindings=bindings).prompt_async(prompt_text)).strip()
    except KeyboardInterrupt:
        cancel = _cancel_turn.get()
        if cancel is not None:
            cancel()
        return ""
    except EOFError:
        return ""
