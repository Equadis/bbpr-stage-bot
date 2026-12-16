"""Notices when discord.py has quietly reconnected a voice connection.

discord.py reconnects by itself after a voice server crash, a network drop or
Discord moving the bot to another voice server, and each time it opens a new
voice websocket. On a Stage, a reconnect while the bot is already a speaker
can leave it sending audio that nobody hears, the same as stepping up while
the connection is still being set up. Nothing else looks wrong: the bot is
connected, playing and still a speaker. So the bot compares the websocket it
sees on each check with the one before, and steps down and back up after a
change.

Stepping up makes Discord move the bot to a speaker server, which is itself a
reconnect. A change soon after the bot stepped up (GRACE_S) is that expected
move, not a fault. And resyncing at most once per COOLDOWN_S stops a run of
reconnects from turning into a loop of stepping down and up."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional


@dataclass(frozen=True)
class VoiceChange:
    before: Optional[str]     # the endpoints, for the log
    after: Optional[str]
    expected: bool            # the move that follows stepping up
    resync: bool              # step down and up again now

    def describe(self) -> str:
        where = (f'endpoint {self.before} -> {self.after}' if self.before != self.after
                 else f'same endpoint {self.after}')
        why = 'the move after stepping up' if self.expected else 'reconnected'
        return f'{why} ({where})'


class VoiceSessionWatch:
    GRACE_S = 30.0
    COOLDOWN_S = 300.0

    def __init__(self, now: Callable[[], float] = time.monotonic,
                 grace: float = GRACE_S, cooldown: float = COOLDOWN_S):
        self.now = now
        self.grace = grace
        self.cooldown = cooldown
        self.session: Optional[object] = None
        self.endpoint: Optional[str] = None
        self.move_until = float('-inf')
        self.resynced_at = float('-inf')

    def reset(self) -> None:
        """A fresh connection: the next session seen is the starting point."""
        self.session = None
        self.endpoint = None
        self.move_until = float('-inf')
        self.resynced_at = float('-inf')

    def expect_move(self) -> None:
        """The bot just stepped up; the move to a speaker server is coming."""
        self.move_until = self.now() + self.grace

    def seen(self, session: Optional[object], endpoint: Optional[str]) -> Optional[VoiceChange]:
        """The voice websocket and endpoint as they are now. Returns the
        change if they differ from last time, or None."""
        if session is None:
            return None               # mid-reconnect: wait until there is one
        if self.session is None:
            self.session, self.endpoint = session, endpoint
            return None
        if session is self.session:
            return None
        now = self.now()
        expected = now < self.move_until
        resync = not expected and now - self.resynced_at >= self.cooldown
        if resync:
            self.resynced_at = now
        change = VoiceChange(self.endpoint, endpoint, expected, resync)
        self.session, self.endpoint = session, endpoint
        return change
