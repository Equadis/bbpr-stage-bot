"""Keeps the station playing, once, for every server at the same time.

One ffmpeg reads the MP3 stream and re-encodes it to Opus in Ogg; a reader
thread splits that into 20 ms Opus packets and hands each one to every
listener. Each voice connection plays its own RadioListener, so all servers
hear the same live audio and AzuraCast counts one listener, however many
servers there are. If the stream ends, it is reopened after a backoff,
forever, and listeners hear silence in between instead of being stopped."""

from __future__ import annotations

import collections
import logging
import subprocess
import threading
import time
from typing import Deque, List, Optional, Set

import discord
from discord.oggparse import OggStream

from .backoff import Backoff
from .stream_refresh import StreamRefresh
from .stream_stall import StreamStall
from .volume import Volume

log = logging.getLogger('stagebot')

SILENCE = b'\xf8\xff\xfe'          # one Opus frame of silence
HEADERS = (b'OpusHead', b'OpusTags')
MAX_QUEUE = 150                    # 3 s; older packets are dropped to stay live


class RadioListener(discord.AudioSource):
    """What one voice connection plays: the station's packets as they come,
    or silence while the stream is reopening. It never ends by itself."""

    def __init__(self, stream: 'RadioStream'):
        self.stream = stream
        self.queue: Deque[bytes] = collections.deque(maxlen=MAX_QUEUE)
        self.packets = 0
        self.silent = 0
        self.last_read = time.monotonic()

    def is_opus(self) -> bool:
        return True

    def feed(self, packet: bytes) -> None:
        self.queue.append(packet)

    def read(self) -> bytes:
        self.last_read = time.monotonic()
        try:
            packet = self.queue.popleft()
            self.packets += 1
            return packet
        except IndexError:
            self.silent += 1
            return SILENCE

    def cleanup(self) -> None:
        self.stream.forget(self)


class FfmpegCommand:
    """The ffmpeg arguments that turn the station's stream into Ogg Opus at
    the bot's volume. Its reconnect flags ride out short network blips
    without a gap, and its read timeout turns a stalled connection into a
    reconnect instead of an endless wait."""

    READ_TIMEOUT_S = 15

    @staticmethod
    def args(ffmpeg: str, url: str, bitrate: int, volume: Optional[Volume] = None) -> List[str]:
        volume = volume or Volume()
        return [
            ffmpeg, '-hide_banner', '-loglevel', 'error',
            '-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_on_network_error', '1',
            '-reconnect_delay_max', '5',
            '-rw_timeout', str(FfmpegCommand.READ_TIMEOUT_S * 1_000_000),   # microseconds
            '-i', url,
            '-vn', '-af', volume.ffmpeg_filter(),
            '-c:a', 'libopus', '-b:a', f'{bitrate}k', '-ar', '48000', '-ac', '2',
            '-frame_duration', '20', '-application', 'audio',
            # Small Ogg pages: by default ffmpeg writes about a second at a time.
            '-f', 'ogg', '-page_duration', '20000', '-flush_packets', '1', 'pipe:1',
        ]


class RadioStream:
    def __init__(self, url: str, ffmpeg: str = 'ffmpeg', bitrate: int = 128, backoff: Optional[Backoff] = None,
                 volume: Optional[Volume] = None, stall: Optional[StreamStall] = None,
                 refresh: Optional[StreamRefresh] = None):
        self.url = url
        self.ffmpeg = ffmpeg
        self.bitrate = bitrate
        self.volume = volume or Volume()
        self.stall = stall or StreamStall()
        self.refresh = refresh or StreamRefresh()
        self.refreshing = False            # this ffmpeg was ended on schedule, not by a fault
        self.total_packets = 0
        self.check_s = 1.0                 # how often the watcher looks
        self.backoff = backoff or Backoff()
        self.listeners: Set[RadioListener] = set()
        self.holders: Set[object] = set()  # channels that need the station open
        self.lock = threading.Lock()
        self.proc: Optional[subprocess.Popen] = None
        self.thread: Optional[threading.Thread] = None
        self.stopping = threading.Event()

    def hold(self, owner: object) -> None:
        self.holders.add(owner)
        self.start()

    def release(self, owner: object) -> None:
        """The last channel to let go closes the station and ends ffmpeg."""
        if owner not in self.holders:
            return
        self.holders.discard(owner)
        if not self.holders:
            self.stop()

    def listen(self) -> RadioListener:
        listener = RadioListener(self)
        with self.lock:
            self.listeners.add(listener)
        return listener

    def forget(self, listener: RadioListener) -> None:
        with self.lock:
            self.listeners.discard(listener)

    def broadcast(self, packet: bytes) -> None:
        with self.lock:
            listeners = list(self.listeners)
        for listener in listeners:
            listener.feed(packet)

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stopping.clear()
        self.thread = threading.Thread(target=self.run, name='radio-stream', daemon=True)
        self.thread.start()

    def run(self) -> None:
        while not self.stopping.is_set():
            self.play_once()
            if self.stopping.is_set():
                break
            if self.refreshing:
                self.refreshing = False
                continue                   # on schedule: reopen at once, no backoff
            wait = self.backoff.next()
            log.warning(f'[player] stream ended; reopening in {round(wait)} s')
            self.stopping.wait(wait)

    def play_once(self) -> None:
        log.info(f'[player] opening the stream at {self.volume.percent}% volume')
        self.backoff.started()
        try:
            self.proc = subprocess.Popen(
                FfmpegCommand.args(self.ffmpeg, self.url, self.bitrate, self.volume),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except OSError as err:
            log.error(f'[ffmpeg] could not start {self.ffmpeg}: {err}')
            return
        proc = self.proc
        errors = threading.Thread(target=self.log_errors, args=(proc,), daemon=True)
        errors.start()
        self.stall.reset()
        self.refresh.opened()
        watcher = threading.Thread(target=self.watch, args=(proc,), name='stream-watch', daemon=True)
        watcher.start()
        try:
            if self.stopping.is_set():
                return
            for packet in OggStream(proc.stdout).iter_packets():
                if self.stopping.is_set():
                    break
                if packet.startswith(HEADERS):
                    continue
                self.stall.fed()
                self.total_packets += 1
                if self.total_packets == 1:
                    log.info('[player] first audio packet received from station')
                self.broadcast(packet)
        except Exception as err:
            log.warning(f'[player] {err}')
        finally:
            self.close()
            # Reap and retire the old reader/watcher before resetting the
            # shared stall/refresh clocks for the next ffmpeg.
            proc.wait()
            watcher.join()
            errors.join()
            proc.stdout.close()
            proc.stderr.close()

    def watch(self, proc: subprocess.Popen) -> bool:
        """Ends this ffmpeg if the stream goes quiet, or when its scheduled
        refresh comes round, so the stream is reopened. True if it did."""
        while proc.poll() is None and not self.stopping.wait(self.check_s):
            if self.stall.stalled():
                log.warning(f'[player] no audio from the stream for {round(self.stall.quiet_for())} s; '
                            'every server is silent, so reopening it')
                self.kill(proc)
                return True
            if self.refresh.due():
                log.info(f'[player] reopening the stream, as it does every {self.refresh.hours:g} h')
                self.refreshing = True
                self.kill(proc)
                return True
        return False

    @staticmethod
    def log_errors(proc: subprocess.Popen) -> None:
        for line in proc.stderr:
            text = line.decode(errors='replace').strip()
            if text:
                log.warning(f'[ffmpeg] {text}')

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc:
            self.kill(proc)

    @staticmethod
    def kill(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    def stop(self) -> None:
        self.stopping.set()
        self.close()
        # Wait for the reader, so that a later start() gets a clean one.
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=5)
