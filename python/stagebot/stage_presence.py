"""The bot's place on one server's Stage: join the channel, open the Stage if
nobody has, step up from the audience to speaker, start playing, and get back
there after a network drop, a Discord restart or being moved to the audience.
A plain voice channel works too; there the bot just joins and plays.

Stage promotion can migrate the voice server. A single watchdog owns recovery:
it allows the transport to reconnect, restarts the audio player on a new
session, and only attempts a bounded speaker resync after an unexpected
migration. A stalled player does not force a full voice reconnection. A
moderator must allow the bot to speak; server mutes are respected.

If the channel is deleted or the bot loses access to it, retrying forever
helps nobody: on_gone is called and the fleet forgets the channel."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

import discord

from .connection_health import ConnectionHealth
from .radio_stream import RadioListener, RadioStream
from .stage_audience import StageAudience
from .voice_session_watch import VoiceSessionWatch

log = logging.getLogger('stagebot')

REJOIN_S = 15
REJOIN_MAX_S = 120
PLAYER_STALL_S = 35
DAVE_STALL_S = 60
DAVE_REJOIN_COOLDOWN_S = 120
CHECK_S = 15
SPEAK_RETRY_S = 30
SETTLE_S = 3        # let a fresh connection, or a speaker move, finish


class ChannelGone(Exception):
    pass


class StagePresence:
    def __init__(self, client: discord.Client, channel_id: int, stream: RadioStream, topic: str,
                 on_gone: Callable[['StagePresence'], None] = lambda p: None, voice_debug: bool = False,
                 idle_s: float = 0):
        self.client = client
        self.channel_id = int(channel_id)
        self.stream = stream
        self.topic = topic
        self.on_gone = on_gone
        self.voice_debug = voice_debug
        self.idle_s = idle_s          # leave after this long with no listeners; 0 stays connected
        self.standby = False          # out of the channel, waiting for a listener
        self.empty_since: Optional[float] = None
        self.counted: Optional[frozenset] = None  # listeners last logged
        self.wake = asyncio.Event()
        self.channel: Optional[discord.abc.GuildChannel] = None
        self.voice: Optional[discord.VoiceClient] = None
        self.listener: Optional[RadioListener] = None
        self.retiring_player = None  # discord.py AudioPlayer thread, if stopping
        self.watchdog: Optional[asyncio.Task] = None
        self.joining = asyncio.Lock()
        self.ready = False            # connected, settled and (on a Stage) stepped up
        self.leaving = False
        self.refused_at = float('-inf')
        self.refusal_logged = False   # said once; repeating it every check buries the log
        self.health = ConnectionHealth()
        self.session_watch = VoiceSessionWatch()
        self.next_join_at = 0.0
        self.rejoin_delay = REJOIN_S
        self.dave_unready_since: Optional[float] = None
        self.dave_rejoined_at = float('-inf')
        self.last_playback_blocker: Optional[str] = None

    @property
    def is_stage(self) -> bool:
        return isinstance(self.channel, discord.StageChannel)

    @property
    def label(self) -> str:
        return f'{self.channel.guild.name} / {self.channel.name}' if self.channel else str(self.channel_id)

    async def fetch_channel(self):
        channel = self.client.get_channel(self.channel_id)
        if channel is None:
            try:
                channel = await self.client.fetch_channel(self.channel_id)
            except (discord.NotFound, discord.Forbidden) as err:
                raise ChannelGone(f'channel {self.channel_id}: {err}')
        if not isinstance(channel, (discord.StageChannel, discord.VoiceChannel)):
            raise ChannelGone(f'channel {self.channel_id} is not a Stage or voice channel')
        return channel

    async def join(self) -> None:
        async with self.joining:
            if self.leaving:
                raise RuntimeError('This channel is no longer requested')
            self.standby, self.empty_since = False, None    # asked for: connect, then idle out if empty
            if not self.ready or not self.voice:
                await self.connect_and_play()
            else:
                self.play()
            # If discord.py is reconnecting, keep the current watchdog/session.
            # Do not force a fresh connection just because /play was repeated.
        if self.leaving:
            raise RuntimeError('This channel is no longer requested')
        self.ensure_watchdog()

    def ensure_watchdog(self) -> None:
        if not self.leaving and (not self.watchdog or self.watchdog.done()):
            self.watchdog = asyncio.create_task(self.keep_alive())

    async def connect_and_play(self) -> None:
        if self.leaving:
            return
        self.ready = False
        self.channel = await self.fetch_channel()
        if self.stream:
            self.stream.hold(self)
        existing = self.channel.guild.voice_client
        if existing:
            await existing.disconnect(force=True)
        self.voice = await self.channel.connect(
            timeout=30, reconnect=True, self_deaf=not self.is_stage, self_mute=False)
        self.retiring_player = None
        self.session_watch.reset()
        self.health.misses = 0
        self.dave_unready_since = None
        if self.leaving:
            await self.disconnect()
            return
        log.info(f"[stage] joined {self.label}{'' if self.is_stage else ' (a voice channel, not a Stage)'}")
        if self.is_stage:
            await asyncio.sleep(SETTLE_S)
            await self.open_stage()
            # The upstream bot needs one deliberate speaker migration when
            # Discord remembers its speaker state across a fresh connection.
            self.session_watch.expect_move()
            await self.step_down_if_speaker()
            if await self.speak():
                await asyncio.sleep(SETTLE_S)
        if self.leaving:
            await self.disconnect()
            return
        self.session_watch.seen(*self.voice_session())
        self.ready = True
        self.next_join_at = 0.0
        self.rejoin_delay = REJOIN_S
        self.play()

    def playback_blocker(self) -> Optional[str]:
        """Explain why Discord cannot currently accept audio from this player."""
        if self.leaving:
            return 'leaving'
        if not self.voice or not self.voice.is_connected():
            return 'voice transport not connected'
        voice_state = self.my_voice()
        if not voice_state:
            # A voice state can arrive after the initial handshake. Wait for it
            # rather than resetting a connection that is still settling.
            return 'waiting for own voice-state update'
        if getattr(voice_state, 'mute', False):
            return 'server muted'
        if getattr(voice_state, 'self_mute', False):
            return 'self muted'
        if self.is_stage and voice_state.suppress:
            return 'Stage audience (suppressed)'
        if not self.encryption_ready():
            return 'waiting for DAVE encryption'
        return None

    def can_play(self) -> bool:
        return self.playback_blocker() is None

    def log_playback_state(self) -> bool:
        reason = self.playback_blocker()
        if reason != self.last_playback_blocker:
            if reason:
                log.warning('[player] %s: audio waiting: %s', self.label, reason)
            elif self.last_playback_blocker:
                log.info('[player] %s: audio unblocked', self.label)
            self.last_playback_blocker = reason
        return reason is None

    def encryption_ready(self) -> bool:
        state = getattr(self.voice, '_connection', None)
        dave = getattr(state, 'dave_session', None)
        return not getattr(state, 'dave_protocol_version', 0) or bool(dave and dave.ready)

    def encryption_stalled(self) -> bool:
        """A connected but unusable DAVE session needs bounded recovery."""
        if self.encryption_ready():
            self.dave_unready_since = None
            return False
        now = time.monotonic()
        if self.dave_unready_since is None:
            self.dave_unready_since = now
        return (now - self.dave_unready_since >= DAVE_STALL_S
                and now - self.dave_rejoined_at >= DAVE_REJOIN_COOLDOWN_S)

    def stop_player(self) -> None:
        if self.voice:
            player = getattr(self.voice, '_player', None)
            if player or self.voice.is_playing() or self.voice.is_paused():
                self.voice.stop()
                if player:
                    self.retiring_player = player
        if self.listener:
            self.listener.cleanup()
            self.listener = None

    def play(self) -> None:
        if not self.log_playback_state():
            return
        if self.voice.is_playing():
            if self.listener and time.monotonic() - self.listener.last_read < PLAYER_STALL_S:
                return
            log.warning(f'[player] {self.label}: player stalled; restarting audio only')
            self.stop_player()
        elif self.voice.is_paused() or self.listener:
            self.stop_player()
        # discord.py.stop() signals the audio thread but does not join it.
        # Never start two players writing sequence/timestamp/encryption state
        # to one transport. The next watchdog tick starts it when safe.
        if self.retiring_player and self.retiring_player.is_alive():
            return
        self.retiring_player = None
        listener = self.stream.listen()
        try:
            self.voice.play(listener, after=lambda err: err and log.warning(f'[player] {self.label}: {err}'))
        except BaseException:
            listener.cleanup()
            raise
        self.listener = listener
        log.info('[player] %s: started Opus playback', self.label)

    async def start(self) -> None:
        """Try once at startup, then let the single cancellable watchdog retry."""
        async with self.joining:
            if self.leaving:
                return
            try:
                if not self.ready or not self.voice:
                    if self.idle_s and await self.nobody_there():
                        self.standby = True
                        log.info(f'[stage] nobody in {self.label}; standing by')
                    else:
                        await self.connect_and_play()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                if not self.leaving:
                    await self.failed(err)
        self.ensure_watchdog()

    async def nobody_there(self) -> bool:
        # The client's cached channel has the latest voice states. A channel
        # missing from the cache is fetched, which notices a deleted one.
        cached = self.client.get_channel(self.channel_id) if self.client else None
        if cached is None:
            cached = self.channel = await self.fetch_channel()
        user = getattr(self.client, 'user', None)
        listeners = StageAudience.listeners(cached, user.id if user else None)
        if frozenset(listeners) != self.counted:       # say who, once per change
            self.counted = frozenset(listeners)
            names = ', '.join(f'{name} ({user_id})' for user_id, name in listeners.items())
            log.info('[stage] %s: %d listening%s', self.label, len(listeners), f': {names}' if names else '')
        return not listeners

    async def idle(self) -> bool:
        """Leave an empty channel and come back for a listener. True when there
        is nothing else for the watchdog to do this tick."""
        if not self.idle_s:
            return False
        if not await self.nobody_there():
            self.empty_since = None
            if not self.standby:
                return False
            self.standby = False
            log.info(f'[stage] listener in {self.label}; joining')
            await self.connect_and_play()
            return True
        if self.standby:
            return True
        now = time.monotonic()
        if self.empty_since is None:
            self.empty_since = now
        if now - self.empty_since < self.idle_s:
            return False
        log.info(f'[stage] no listeners in {self.label} for {self.idle_s:g} s; standing by')
        self.standby = True
        await self.disconnect()
        self.release_stream()
        return True

    def release_stream(self) -> None:
        if self.stream:
            self.stream.release(self)

    def poke(self) -> None:
        """Someone's voice state changed here: look now if we are standing by."""
        if self.standby:
            self.wake.set()

    async def failed(self, err: Exception) -> None:
        if isinstance(err, ChannelGone):
            log.warning(f'[stage] giving up on {self.label}: {err}')
            self.leaving = True
            await self.disconnect()
            self.release_stream()
            self.on_gone(self)
            return
        log.warning(f'[stage] {self.label}: {err!r}')
        await self.disconnect()
        self.next_join_at = time.monotonic() + self.rejoin_delay
        log.warning(f'[stage] lost {self.label}; retrying in {self.rejoin_delay} s')
        self.rejoin_delay = min(self.rejoin_delay * 2, REJOIN_MAX_S)

    async def keep_alive(self) -> None:
        """Serialize recovery, and wait for discord.py's own reconnect."""
        while not self.leaving:
            try:
                await asyncio.wait_for(self.wake.wait(), CHECK_S)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            if self.leaving:
                break
            if self.joining.locked():
                continue
            async with self.joining:
                if self.leaving:
                    break
                try:
                    if await self.idle():
                        continue
                    connected = bool(self.voice and self.voice.is_connected())
                    guild_voice = self.channel.guild.voice_client if self.channel else None
                    given_up = self.voice is None or guild_voice is None
                    if self.health.needs_rejoin(connected, given_up):
                        if time.monotonic() < self.next_join_at:
                            continue
                        log.warning(f'[stage] not connected to {self.label}; rejoining')
                        await self.disconnect()
                        await self.connect_and_play()
                        continue
                    if not connected:
                        continue
                    if self.encryption_stalled():
                        self.dave_rejoined_at = time.monotonic()
                        log.warning(f'[voice] {self.label}: DAVE stayed unready; rebuilding voice connection')
                        await self.disconnect()
                        await self.connect_and_play()
                        continue
                    await self.check_session()
                    if self.is_stage and self.ready:
                        voice_state = self.my_voice()
                        if voice_state and voice_state.suppress:
                            self.stop_player()
                            if await self.speak():
                                await asyncio.sleep(SETTLE_S)
                    if self.log_playback_state():
                        self.play()
                    else:
                        self.stop_player()
                    if self.voice_debug:
                        self.report()
                except asyncio.CancelledError:
                    raise
                except ChannelGone as err:
                    await self.failed(err)
                    return
                except Exception as err:
                    log.warning(f'[stage] {self.label}: {err!r}')
                    # Audio/Stage permission errors must not cause a full voice
                    # reconnect. Only back off if the connection itself failed.
                    if not self.voice or not self.voice.is_connected():
                        await self.failed(err)

    def voice_session(self):
        """The voice websocket discord.py is using now, and its endpoint.
        A new websocket means discord.py reconnected."""
        state = getattr(self.voice, '_connection', None)
        ws = getattr(state, 'ws', None)
        return (None if ws is discord.utils.MISSING else ws), getattr(state, 'endpoint', None)

    async def check_session(self) -> None:
        """Log a reconnect, and on a Stage step down and up again after one,
        so the audience hears the bot on the new connection."""
        change = self.session_watch.seen(*self.voice_session())
        if not change:
            return
        log.info(f'[voice] {self.label}: {change.describe()}')
        self.stop_player()
        if self.ready and change.resync and self.is_stage:
            # A real unexpected migration may leave a silent speaker. Resync
            # at most once per cooldown; expected speaker moves never recurse.
            log.warning(f'[stage] {self.label}: unexpected reconnect; resyncing speaker')
            await self.resync()
        # The watchdog starts a fresh player when the transport is ready.

    async def resync(self) -> None:
        await asyncio.sleep(SETTLE_S)
        self.session_watch.expect_move()
        await self.step_down_if_speaker()
        if await self.speak():
            await asyncio.sleep(SETTLE_S)

    def report(self) -> None:
        state = self.voice._connection
        dave = state.dave_session
        listener = self.listener
        log.info(
            f'[voice] {self.label}: playing {self.voice.is_playing()}, '
            f'{listener.packets if listener else 0} source audio packets, {listener.silent if listener else 0} empty-queue frames, '
            f"blocker {self.playback_blocker() or 'none'}, "
            f'endpoint {state.endpoint}, DAVE v{state.dave_protocol_version}, ready {bool(dave and dave.ready)}'
        )

    async def open_stage(self) -> None:
        """Start the Stage with the station's topic if it isn't live already."""
        if self.channel.instance:
            return
        try:
            await self.channel.create_instance(topic=self.topic)
            log.info(f'[stage] started the Stage in {self.label}')
        except discord.HTTPException as err:
            log.warning(f'[stage] could not start the Stage in {self.label} (make the bot a Stage moderator): {err}')

    def my_voice(self) -> Optional[discord.VoiceState]:
        me = self.channel.guild.me
        voice = me.voice if me else None
        return voice if voice and voice.channel and voice.channel.id == self.channel_id else None

    async def step_down_if_speaker(self) -> None:
        """Arrived already on stage (Discord remembered it): go to the audience
        first, so stepping up moves the bot to a speaker server like normal."""
        voice = self.my_voice()
        if not voice or voice.suppress:
            return
        try:
            await self.channel.guild.me.edit(suppress=True)
            log.info(f'[stage] already a speaker in {self.label}; stepping down first')
            await asyncio.sleep(SETTLE_S)
        except discord.HTTPException as err:
            log.warning(f'[stage] could not step down in {self.label}: {err}')

    async def speak(self) -> bool:
        """Step up to speaker. True if the bot just became one."""
        voice = self.my_voice()
        if not voice or not voice.suppress:
            return False
        # Asking to speak changes the bot's voice state; after a refusal, wait
        # before trying again.
        now = time.monotonic()
        if now - self.refused_at < SPEAK_RETRY_S:
            return False
        me = self.channel.guild.me
        try:
            await me.edit(suppress=False)
            self.refused_at = now
            self.refusal_logged = False
            self.session_watch.expect_move()
            log.info(f'[stage] speaking in {self.label}')
            return True
        except discord.HTTPException as err:
            self.refused_at = now
            if not self.refusal_logged:
                self.refusal_logged = True
                log.warning(f'[stage] could not become a speaker in {self.label}, so nobody there hears it; '
                            f'asking to speak instead, and trying again every {SPEAK_RETRY_S} s '
                            f'(make the bot a Stage moderator): {err}')
            try:
                await me.request_to_speak()
            except discord.HTTPException:
                pass
            return False

    async def on_own_voice_state(self, after: discord.VoiceState) -> None:
        """Let Discord cache the new state; recover from the watchdog."""
        # Discord updates its cached voice state before this event. The single
        # watchdog handles suppression, so event bursts cannot race it or
        # create competing speaker edits.
        return

    async def disconnect(self) -> None:
        self.ready = False
        self.stop_player()
        voice = self.voice
        if voice:
            try:
                await voice.disconnect(force=True)
            except Exception:
                log.exception(f'[stage] {self.label}: disconnect failed')
            self.voice = None
            self.retiring_player = None

    async def leave(self) -> None:
        self.leaving = True
        task, self.watchdog = self.watchdog, None
        if task and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        async with self.joining:
            await self.disconnect()
            self.release_stream()
