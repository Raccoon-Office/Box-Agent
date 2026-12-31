"""Use the interactive CLI's single prompt_toolkit input for a whole turn."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from prompt_toolkit import PromptSession
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys


@dataclass
class _TurnInput:
    cancel: Callable[[], None]
    stopped: bool = False

    def stop(self) -> None:
        if not self.stopped:
            self.stopped = True
            self.cancel()


_turn: ContextVar[_TurnInput | None] = ContextVar("cli_turn_input", default=None)


def turn_stopped() -> bool:
    turn = _turn.get()
    return turn is not None and turn.stopped


@contextmanager
def watch_escape(terminal: Input | None, cancel: Callable[[], None]) -> Iterator[None]:
    """Attaching a prompt temporarily replaces this reader on both POSIX and Windows."""
    turn = _TurnInput(cancel)
    token = _turn.set(turn)
    try:
        if terminal is None:
            yield
            return

        def on_input() -> None:
            keys = terminal.read_keys() + terminal.flush_keys()
            if any(key.key in (Keys.Escape, Keys.ControlC) for key in keys):
                turn.stop()

        with terminal.raw_mode(), terminal.attach(on_input):
            yield
    finally:
        # Outstanding questions inherit this object, even after the next
        # command starts in a separate context.
        turn.stopped = True
        _turn.reset(token)


async def read_choice(prompt_text: str) -> str | None:
    """Enter returns an empty choice. An interrupted or closed prompt returns None."""
    if turn_stopped():
        return None
    bindings = KeyBindings()

    @bindings.add(Keys.Escape, eager=True)
    def escape(event):
        event.app.exit(exception=KeyboardInterrupt())

    try:
        return (await PromptSession(key_bindings=bindings).prompt_async(prompt_text)).strip()
    except KeyboardInterrupt:
        turn = _turn.get()
        if turn is not None:
            turn.stop()
        return None
    except EOFError:
        return None
