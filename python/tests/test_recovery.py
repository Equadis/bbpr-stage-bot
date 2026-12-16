"""Regression cases for the join-loop and silent-player fixes."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from stagebot.allowed_servers import AllowedServers
from stagebot.channel_store import ChannelStore
from stagebot.config import Config
from stagebot.radio_commands import RadioCommands
from stagebot.radio_stream import RadioStream
from stagebot.stage_fleet import StageFleet
from stagebot.stage_presence import DAVE_STALL_S, PLAYER_STALL_S, StagePresence


class FakeVoice:
    def __init__(self):
        self.connected = True
        self.playing = False
        self.paused = False
        self.starts = 0
        self.stops = 0
        self.source = None
        self._connection = SimpleNamespace(ws=object(), endpoint='voice', dave_protocol_version=0)

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.playing

    def is_paused(self):
        return self.paused

    def play(self, source, after):
        self.source = source
        self.playing = True
        self.starts += 1

    def stop(self):
        self.stops += 1
        self.playing = self.paused = False
        if self.source:
            self.source.cleanup()
            self.source = None

    async def disconnect(self, force):
        self.connected = False
        self.stop()


class PlaybackRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def presence(self, stage=False):
        stream = RadioStream('https://radio.example/stream')
        p = StagePresence(None, 42, stream, 'Radio')
        channel = (discord.StageChannel if stage else discord.VoiceChannel).__new__(
            discord.StageChannel if stage else discord.VoiceChannel)
        channel.id = 42
        channel.name = 'Radio'
        member = SimpleNamespace(voice=SimpleNamespace(channel=channel, suppress=False,
                                                       mute=False, self_mute=False))
        p.voice = FakeVoice()
        channel.guild = SimpleNamespace(name='Guild', me=member, voice_client=p.voice)
        p.channel, p.ready = channel, True
        return p, member.voice

    async def test_repeated_join_reuses_connected_player_and_watchdog(self):
        p, _ = self.presence()
        p.connect_and_play = AsyncMock()
        try:
            await p.join()
            watchdog = p.watchdog
            await asyncio.gather(p.join(), p.join(), p.join())
            self.assertIs(p.watchdog, watchdog)
            self.assertEqual(p.voice.starts, 1)
            p.connect_and_play.assert_not_awaited()
        finally:
            await p.leave()

    async def test_same_channel_play_does_not_interrupt_discord_reconnect(self):
        p, _ = self.presence()
        p.voice.connected = False
        p.connect_and_play = AsyncMock()
        try:
            await p.join()
            p.connect_and_play.assert_not_awaited()
            self.assertEqual(p.voice.starts, 0)
        finally:
            await p.leave()

    async def test_frozen_player_replaced_without_connecting_or_leaking_listener(self):
        p, _ = self.presence()
        try:
            voice = p.voice
            p.play()
            old = p.listener
            old.last_read = time.monotonic() - PLAYER_STALL_S - 1
            p.play()
            self.assertIs(p.voice, voice)
            self.assertIsNot(p.listener, old)
            self.assertEqual(voice.starts, 2)
            self.assertEqual(voice.stops, 1)
            self.assertEqual(p.stream.listeners, {p.listener})
        finally:
            await p.leave()

    async def test_restarts_only_after_prior_audio_thread_has_exited(self):
        p, _ = self.presence()
        try:
            voice = p.voice
            p.play()
            thread = SimpleNamespace(alive=True)
            thread.is_alive = lambda: thread.alive
            voice._player = thread
            original_stop = voice.stop

            def stop():
                original_stop()
                voice._player = None

            voice.stop = stop
            p.listener.last_read = time.monotonic() - PLAYER_STALL_S - 1
            p.play()
            self.assertEqual(voice.starts, 1)
            self.assertIsNone(p.listener)
            thread.alive = False
            p.play()
            self.assertEqual(voice.starts, 2)
        finally:
            await p.leave()

    async def test_reconnected_transport_restarts_audio_without_leaving(self):
        p, _ = self.presence()
        try:
            voice = p.voice
            p.play()
            await p.check_session()
            voice._connection.ws = object()
            await p.check_session()
            p.play()
            self.assertIs(p.voice, voice)
            self.assertEqual(voice.starts, 2)
            self.assertEqual(len(p.stream.listeners), 1)
        finally:
            await p.leave()

    async def test_suppressed_or_server_muted_waits_until_audible(self):
        p, state = self.presence(stage=True)
        try:
            state.suppress = True
            p.play()
            self.assertEqual(p.voice.starts, 0)
            state.suppress = False
            state.mute = True
            p.play()
            self.assertEqual(p.voice.starts, 0)
            state.mute = False
            p.play()
            self.assertEqual(p.voice.starts, 1)
        finally:
            await p.leave()

    async def test_unready_dave_waits_then_requires_bounded_recovery(self):
        p, _ = self.presence()
        try:
            session = SimpleNamespace(ready=False)
            p.voice._connection.dave_protocol_version = 1
            p.voice._connection.dave_session = session
            p.play()
            self.assertEqual(p.voice.starts, 0)
            with patch('stagebot.stage_presence.time.monotonic', return_value=1000):
                self.assertFalse(p.encryption_stalled())
            with patch('stagebot.stage_presence.time.monotonic', return_value=1000 + DAVE_STALL_S):
                self.assertTrue(p.encryption_stalled())
                p.dave_rejoined_at = 1000 + DAVE_STALL_S
                self.assertFalse(p.encryption_stalled())
            session.ready = True
            self.assertFalse(p.encryption_stalled())
            p.play()
            self.assertEqual(p.voice.starts, 1)
        finally:
            await p.leave()

    async def test_startup_failure_creates_one_watchdog_and_leave_cancels_it(self):
        p = StagePresence(None, 42, RadioStream('http://x'), 'Radio')
        p.connect_and_play = AsyncMock(side_effect=RuntimeError('temporary connection failure'))
        await p.start()
        task = p.watchdog
        self.assertIsNotNone(task)
        self.assertGreater(p.next_join_at, time.monotonic())
        await p.leave()
        self.assertTrue(task.done())
        self.assertTrue(p.leaving)
        with self.assertRaises(RuntimeError):
            await p.join()
        self.assertEqual(p.connect_and_play.await_count, 1)


class FleetJoinTest(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_commands_create_one_presence_then_move_once(self):
        created = []

        class Presence:
            def __init__(self, client, channel, stream, topic, **kwargs):
                self.channel_id = channel
                self.left = 0
                created.append(self)

            async def join(self):
                await asyncio.sleep(0)

            async def leave(self):
                self.left += 1
                await asyncio.sleep(0)

        with tempfile.TemporaryDirectory() as d:
            store = ChannelStore(Path(d) / 'channels.json')
            fleet = StageFleet(None, None, 'Radio', store, make_presence=Presence)
            a, b = await asyncio.gather(fleet.join(1, 10), fleet.join(1, 10))
            self.assertIs(a, b)
            self.assertEqual(len(created), 1)
            self.assertEqual(a.left, 0)
            c = await fleet.join(1, 20)
            self.assertEqual(a.left, 1)
            self.assertIs(fleet.get(1), c)
            await fleet.leave(1)
            self.assertEqual(c.left, 1)
            self.assertIsNone(store.get('1'))

    async def test_play_has_no_url_and_defaults_to_configured_station(self):
        config = Config.from_env({'DISCORD_TOKEN': 'test'})
        self.assertTrue(config.stream_url.endswith('/radio.mp3'))
        radio = RadioCommands(None, AllowedServers(['1']), config.topic)
        play = radio.play_command()
        self.assertEqual(play.name, 'play')
        self.assertEqual([p.name for p in play.parameters], ['channel'])
        self.assertFalse(play.parameters[0].required)
        self.assertTrue(play.default_permissions.manage_channels)
        self.assertTrue(play.guild_only)

    async def test_play_calls_same_allowlist_and_join_handler(self):
        radio = RadioCommands(None, AllowedServers(['1']))
        radio.interaction_check = AsyncMock(side_effect=[False, True])
        radio.join_station = AsyncMock()
        play = radio.play_command()
        interaction = SimpleNamespace(guild_id=1)
        await play.callback(interaction)
        radio.join_station.assert_not_awaited()
        await play.callback(interaction)
        radio.join_station.assert_awaited_once_with(interaction, None)
