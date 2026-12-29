"""Every server the bot plays in, at once. All of them hear the same radio
stream, so the station is streamed (and counted by AzuraCast) once however
many servers listen. The fleet keeps one StagePresence per server, in step
with the ChannelStore."""

from __future__ import annotations

import asyncio
from typing import Callable, Dict, List, Optional

import discord

from .channel_store import ChannelStore
from .radio_stream import RadioStream
from .stage_presence import StagePresence


class StageFleet:
    def __init__(self, client: discord.Client, stream: RadioStream, topic: str, store: ChannelStore,
                 voice_debug: bool = False, make_presence: Callable[..., StagePresence] = StagePresence,
                 idle_s: float = 0):
        self.client = client
        self.stream = stream
        self.topic = topic
        self.store = store
        self.voice_debug = voice_debug
        self.idle_s = idle_s
        self.make_presence = make_presence
        self.by_guild: Dict[str, StagePresence] = {}
        self.locks: Dict[str, asyncio.Lock] = {}
        self.closing = False

    def lock(self, guild_id: str) -> asyncio.Lock:
        return self.locks.setdefault(guild_id, asyncio.Lock())

    def open(self, guild_id: str, channel_id: str) -> StagePresence:
        guild_id = str(guild_id)
        presence: Optional[StagePresence] = None

        def gone(p: StagePresence) -> None:
            self.forget(guild_id, p)

        presence = self.make_presence(self.client, int(channel_id), self.stream, self.topic,
                                      on_gone=gone, voice_debug=self.voice_debug,
                                      **({'idle_s': self.idle_s} if self.idle_s else {}))
        self.by_guild[guild_id] = presence
        return presence

    def start_all(self) -> None:
        """Rejoin every saved channel, as on startup."""
        for guild_id, channel_id in self.store.all():
            if guild_id not in self.by_guild and not self.closing:
                asyncio.create_task(self.open(guild_id, channel_id).start())

    async def join(self, guild_id, channel_id) -> StagePresence:
        """Move to a channel on a server, replacing any channel there. Returns
        once the bot is in it; raises (and keeps nothing) if it can't get in."""
        guild_id = str(guild_id)
        async with self.lock(guild_id):
            if self.closing:
                raise RuntimeError('Bot is shutting down')
            presence = self.get(guild_id)
            if presence and presence.channel_id == int(channel_id):
                # A repeated /play must not disconnect or reset a healthy voice session.
                await presence.join()
                self.store.set(guild_id, str(channel_id))
                return presence
            await self._leave(guild_id, keep_saved=True)
            presence = self.open(guild_id, channel_id)
            try:
                await presence.join()
            except (Exception, asyncio.CancelledError):
                await presence.leave()
                self.by_guild.pop(guild_id, None)
                raise
            self.store.set(guild_id, str(channel_id))
            return presence

    async def leave(self, guild_id, keep_saved: bool = False) -> bool:
        guild_id = str(guild_id)
        async with self.lock(guild_id):
            return await self._leave(guild_id, keep_saved)

    async def _leave(self, guild_id: str, keep_saved: bool) -> bool:
        presence = self.by_guild.pop(guild_id, None)
        if presence:
            await presence.leave()
        if not keep_saved:
            self.store.remove(guild_id)
        return presence is not None

    def forget(self, guild_id: str, presence: StagePresence) -> None:
        if self.by_guild.get(guild_id) is not presence:
            return
        self.by_guild.pop(guild_id, None)
        self.store.remove(guild_id)

    def get(self, guild_id) -> Optional[StagePresence]:
        return self.by_guild.get(str(guild_id))

    def presences(self) -> List[StagePresence]:
        return list(self.by_guild.values())

    async def on_own_voice_state(self, guild_id, after: discord.VoiceState) -> None:
        presence = self.get(guild_id)
        if presence:
            await presence.on_own_voice_state(after)

    def on_voice_change(self, guild_id, *channel_ids) -> None:
        presence = self.get(guild_id)
        if presence and presence.channel_id in channel_ids:
            presence.poke()

    async def leave_all(self) -> None:
        """Leave every channel but keep them saved, for the next start."""
        self.closing = True
        await asyncio.gather(*(self.leave(g, keep_saved=True) for g in list(self.by_guild)))
