import asyncio
import unittest
from types import SimpleNamespace

import discord

from stagebot import stage_presence
from stagebot.stage_presence import StagePresence
from stagebot.voice_session_watch import VoiceSessionWatch


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class VoiceSessionWatchTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.watch = VoiceSessionWatch(now=self.clock)
        self.a, self.b, self.c = object(), object(), object()

    def test_the_first_session_is_the_starting_point(self):
        self.assertIsNone(self.watch.seen(self.a, 'x'))
        self.assertIsNone(self.watch.seen(self.a, 'x'))

    def test_no_session_yet_changes_nothing(self):
        self.watch.seen(self.a, 'x')
        self.assertIsNone(self.watch.seen(None, None))
        self.assertIsNone(self.watch.seen(self.a, 'x'))

    def test_a_reconnect_asks_for_a_resync_even_on_the_same_endpoint(self):
        self.watch.seen(self.a, 'x')
        change = self.watch.seen(self.b, 'x')
        self.assertTrue(change.resync)
        self.assertFalse(change.expected)
        self.assertIn('same endpoint x', change.describe())

    def test_the_move_after_stepping_up_is_expected(self):
        self.watch.seen(self.a, 'x')
        self.watch.expect_move()
        self.clock.t += 10
        change = self.watch.seen(self.b, 'y')
        self.assertTrue(change.expected)
        self.assertFalse(change.resync)
        self.assertIn('x -> y', change.describe())

    def test_after_the_grace_a_change_is_a_reconnect(self):
        self.watch.seen(self.a, 'x')
        self.watch.expect_move()
        self.clock.t += VoiceSessionWatch.GRACE_S + 1
        self.assertTrue(self.watch.seen(self.b, 'y').resync)

    def test_resyncs_are_spaced_out(self):
        self.watch.seen(self.a, 'x')
        self.assertTrue(self.watch.seen(self.b, 'x').resync)
        self.clock.t += 60
        self.assertFalse(self.watch.seen(self.c, 'x').resync, 'too soon after the last one')
        self.clock.t += VoiceSessionWatch.COOLDOWN_S
        self.assertTrue(self.watch.seen(self.a, 'x').resync)

    def test_reset_starts_over(self):
        self.watch.seen(self.a, 'x')
        self.watch.reset()
        self.assertIsNone(self.watch.seen(self.b, 'y'))


class FakeMember:
    def __init__(self, channel_id):
        self.voice = SimpleNamespace(channel=SimpleNamespace(id=channel_id), suppress=False)
        self.suppress_edits = []

    async def edit(self, suppress):
        self.suppress_edits.append(suppress)
        self.voice.suppress = suppress


class PresenceResyncTest(unittest.TestCase):
    def setUp(self):
        self.saved = stage_presence.SETTLE_S
        stage_presence.SETTLE_S = 0

    def tearDown(self):
        stage_presence.SETTLE_S = self.saved

    def presence(self, stage=True):
        member = FakeMember(5)
        p = StagePresence(client=None, channel_id=5, stream=None, topic='T')
        kind = discord.StageChannel if stage else discord.VoiceChannel
        channel = kind.__new__(kind)
        channel.guild = SimpleNamespace(me=member, name='G')
        channel.name = 'Stage'
        p.channel = channel
        p.voice = SimpleNamespace(_connection=SimpleNamespace(ws=object(), endpoint='x'),
                                  is_playing=lambda: False, is_paused=lambda: False)
        p.ready = True
        return p, member

    def reconnect(self, p, endpoint='y'):
        p.voice._connection = SimpleNamespace(ws=object(), endpoint=endpoint)

    def test_a_reconnect_on_a_stage_steps_down_and_up(self):
        p, member = self.presence()

        async def run():
            await p.check_session()
            self.reconnect(p)
            await p.check_session()
        with self.assertLogs('stagebot', level='INFO') as logs:
            asyncio.run(run())
        self.assertEqual(member.suppress_edits, [True, False])
        self.assertTrue(any('reconnected (endpoint x -> y)' in line for line in logs.output))

    def test_the_move_after_its_own_step_up_is_left_alone(self):
        p, member = self.presence()

        async def run():
            await p.check_session()
            p.session_watch.expect_move()
            self.reconnect(p)
            await p.check_session()
        asyncio.run(run())
        self.assertEqual(member.suppress_edits, [])

    def test_a_voice_channel_only_logs_it(self):
        p, member = self.presence(stage=False)

        async def run():
            await p.check_session()
            self.reconnect(p)
            await p.check_session()
        with self.assertLogs('stagebot', level='INFO') as logs:
            asyncio.run(run())
        self.assertEqual(member.suppress_edits, [])
        self.assertEqual(len(logs.output), 1)


if __name__ == '__main__':
    unittest.main()
