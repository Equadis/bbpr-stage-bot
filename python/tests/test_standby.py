"""The bot leaves an empty channel and comes back for a listener."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from stagebot import stage_presence
from stagebot.radio_stream import RadioStream
from stagebot.stage_presence import StagePresence

BOT = 1


def state():
    return SimpleNamespace(deaf=False, self_deaf=False)


class FakeStream:
    def __init__(self):
        self.holders = set()

    def hold(self, owner):
        self.holders.add(owner)

    def release(self, owner):
        self.holders.discard(owner)


class StandbyTest(unittest.IsolatedAsyncioTestCase):
    def presence(self, listeners=(), bots=()):
        members = {i: SimpleNamespace(bot=True) for i in bots}
        channel = SimpleNamespace(name='Stage', voice_states={i: state() for i in (*listeners, *bots)},
                                  guild=SimpleNamespace(name='G', get_member=members.get))
        client = SimpleNamespace(user=SimpleNamespace(id=BOT), get_channel=lambda _: channel)
        p = StagePresence(client, 5, FakeStream(), 'T', idle_s=60)
        p.channel = channel
        p.connects = p.disconnects = 0

        async def connect():
            p.connects += 1
            p.stream.hold(p)

        async def disconnect():
            p.disconnects += 1
        p.connect_and_play, p.disconnect, p.ensure_watchdog = connect, disconnect, lambda: None
        return p, channel

    async def test_startup_with_nobody_there_does_not_connect(self):
        p, _ = self.presence(bots=(9,))
        await p.start()
        self.assertEqual((p.connects, p.standby, p.stream.holders), (0, True, set()))

    async def test_it_says_who_it_counts_once_per_change(self):
        p, _ = self.presence(listeners=(7,), bots=(9,))
        with self.assertLogs('stagebot', level='INFO') as logs:
            await p.nobody_there()
            await p.nobody_there()
        said = [line for line in logs.output if 'listening' in line]
        self.assertEqual(len(said), 1)
        self.assertIn('1 listening: unknown member (7)', said[0])

    async def test_startup_with_a_listener_connects(self):
        p, _ = self.presence(listeners=(7,))
        await p.start()
        self.assertEqual((p.connects, p.standby), (1, False))

    async def test_a_listener_wakes_it_once(self):
        p, channel = self.presence()
        await p.start()
        channel.voice_states[7] = state()
        self.assertTrue(await p.idle())
        channel.voice_states[8] = state()
        self.assertFalse(await p.idle())
        self.assertEqual(p.connects, 1)

    async def test_leaves_only_after_the_grace_period(self):
        p, channel = self.presence(listeners=(7,))
        await p.start()
        channel.voice_states.clear()
        with patch.object(stage_presence.time, 'monotonic', return_value=100.0):
            self.assertFalse(await p.idle())
        with patch.object(stage_presence.time, 'monotonic', return_value=159.0):
            self.assertFalse(await p.idle())
        with patch.object(stage_presence.time, 'monotonic', return_value=161.0):
            self.assertTrue(await p.idle())
        self.assertEqual((p.standby, p.disconnects, p.stream.holders), (True, 1, set()))

    async def test_a_return_within_the_grace_period_resets_it(self):
        p, channel = self.presence(listeners=(7,))
        await p.start()
        channel.voice_states.clear()
        with patch.object(stage_presence.time, 'monotonic', return_value=100.0):
            await p.idle()
        channel.voice_states[7] = state()
        await p.idle()
        self.assertIsNone(p.empty_since)
        self.assertEqual(p.disconnects, 0)


class StreamHoldTest(unittest.TestCase):
    def test_reader_runs_only_while_held_and_restarts_cleanly(self):
        stream = RadioStream('https://radio.example/stream')
        stream.play_once = lambda: stream.stopping.wait(5)
        for _ in range(3):
            stream.hold('a')
            stream.hold('b')
            first = stream.thread
            stream.release('a')
            self.assertTrue(first.is_alive())
            stream.release('b')
            self.assertFalse(first.is_alive())


if __name__ == '__main__':
    unittest.main()
