import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from stagebot.config import Config
from stagebot.stage_bot import StageBot


class SpeakerAnnouncementTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bot = StageBot(Config.from_env({'DISCORD_TOKEN': 'test',
                                                'DATA_DIR': self.tmp.name,
                                                'ALLOWED_GUILD_IDS': '44'}), ffmpeg='ffmpeg')
        self.bot._connection.user = SimpleNamespace(id=42)
        self.stage = discord.StageChannel.__new__(discord.StageChannel)
        self.stage.id = 9

    async def asyncTearDown(self):
        await self.bot.close()
        self.tmp.cleanup()

    def message(self, **overrides):
        values = dict(author=SimpleNamespace(id=42), type=discord.MessageType.stage_speaker,
                      guild=SimpleNamespace(id=44), channel=self.stage, delete=AsyncMock())
        values.update(overrides)
        return SimpleNamespace(**values)

    async def test_own_stage_speaker_message_deleted(self):
        msg = self.message()
        await self.bot.on_message(msg)
        msg.delete.assert_awaited_once()
        self.assertTrue(self.bot.intents.guild_messages)
        self.assertFalse(self.bot.intents.message_content)

    async def test_other_people_and_ordinary_chat_never_deleted(self):
        for msg in [self.message(author=SimpleNamespace(id=43)),
                    self.message(type=discord.MessageType.default),
                    self.message(guild=SimpleNamespace(id=55)),
                    self.message(channel=SimpleNamespace(id=9)),
                    self.message(guild=None)]:
            await self.bot.on_message(msg)
            msg.delete.assert_not_awaited()

    async def test_missing_permission_is_handled(self):
        msg = self.message(delete=AsyncMock(side_effect=discord.Forbidden(
            SimpleNamespace(status=403, reason='Forbidden'), 'Missing Permissions')))
        with self.assertLogs('stagebot', level='WARNING') as logs:
            await self.bot.on_message(msg)
        self.assertIn('Manage Messages', ' '.join(logs.output))
