"""Audible local playback through mpv.

A small background daemon owns one mpv process and the queue, so music keeps
playing when the assistant disconnects and every connected assistant controls
the same player. It listens on an owner-only Unix socket and exits on its own
after sitting idle.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from youtube_music_assistant import __version__
from youtube_music_assistant.config import Settings, ensure_private_directory
from youtube_music_assistant.errors import PlayerError
from youtube_music_assistant.session import keep_alive
from youtube_music_assistant.streams import StreamResolver, which

IDLE_EXIT_SECONDS = 30 * 60
PAUSED_EXIT_SECONDS = 12 * 60 * 60
LOAD_TIMEOUT = 25
MAX_SKIPS = 5
MAX_QUEUE = 1000
ACTIONS = {
    "ping", "play_queue", "add", "remove", "move", "jump", "clear_upcoming", "shuffle",
    "pause", "resume", "next_track", "previous_track", "stop", "seek", "set_repeat",
    "set_volume", "now_playing", "shutdown",
}  # fmt: skip


def runtime_dir(settings: Settings) -> Path:
    path = settings.data_dir / "run"
    # Unix socket paths are limited to about 104 bytes on macOS.
    if len(os.fsencode(str(path / "player.sock"))) > 100:
        digest = hashlib.sha256(os.fsencode(str(path))).hexdigest()[:12]
        path = Path(tempfile.gettempdir()) / f"ytmm-{os.getuid()}-{digest}"
        if len(os.fsencode(str(path / "player.sock"))) > 100:
            path = Path("/tmp") / path.name
    ensure_private_directory(path)
    info = path.lstat()
    if not path.is_dir() or path.is_symlink() or info.st_uid != os.getuid():
        raise PlayerError(f"{path} is not a private directory owned by you.")
    path.chmod(0o700)
    return path


def supported() -> str | None:
    """Why playback cannot work here, or None."""
    if not hasattr(socket, "AF_UNIX") or sys.platform == "win32":
        return "Local playback works on macOS and Linux only. Open the track's link instead."
    if not which("mpv"):
        how = "brew install mpv" if sys.platform == "darwin" else "your package manager"
        return f"Local playback needs mpv, which is not installed. Install it with: {how}"
    return None


class Mpv:
    """One mpv process and its JSON IPC connection."""

    def __init__(self, socket_path: Path, on_event: Callable[[dict[str, Any]], None]) -> None:
        self.socket_path = socket_path
        self.on_event = on_event
        self.process: subprocess.Popen[bytes] | None = None
        self._socket: socket.socket | None = None
        self._start_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._condition = threading.Condition()
        self._replies: dict[int, dict[str, Any]] = {}
        self._request_id = 0

    @property
    def running(self) -> bool:
        return bool(self.process and self.process.poll() is None and self._socket)

    def _quit_orphan(self) -> None:
        """Stop an mpv left behind by a daemon that was killed."""
        with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX) as old:
            old.settimeout(1)
            old.connect(str(self.socket_path))
            old.sendall(b'{"command":["quit"]}\n')
            time.sleep(0.2)
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()

    def start(self) -> None:
        with self._start_lock:
            if self.running:
                return
            self.close()
            binary = which("mpv")
            if not binary:
                raise PlayerError(supported() or "mpv is not installed.")
            self._quit_orphan()
            self.process = subprocess.Popen(
                [
                    binary,
                    "--no-config",
                    "--no-video",
                    "--audio-display=no",
                    "--ytdl=no",
                    "--idle=yes",
                    "--no-terminal",
                    "--volume-max=100",
                    f"--input-ipc-server={self.socket_path}",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            for _ in range(100):
                try:
                    connection.connect(str(self.socket_path))
                    break
                except OSError:
                    if self.process.poll() is not None:
                        break
                    time.sleep(0.1)
            else:
                connection.close()
                self.close()
                raise PlayerError("mpv did not start.")
            if self.process.poll() is not None:
                connection.close()
                raise PlayerError("mpv exited right after starting.")
            self._socket = connection
            threading.Thread(target=self._read, args=(connection,), daemon=True).start()

    def _read(self, connection: socket.socket) -> None:
        with contextlib.suppress(OSError, ValueError), connection.makefile("rb") as stream:
            for line in stream:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if "event" in message:
                    self.on_event(message)
                elif "request_id" in message:
                    with self._condition:
                        self._replies[message["request_id"]] = message
                        self._condition.notify_all()
        gone = self._socket is connection
        if gone:
            self._socket = None
        with self._condition:  # wake waiting commands before the event handler needs a lock
            self._condition.notify_all()
        if gone:
            self.on_event({"event": "mpv-gone"})

    def command(self, *args: Any, timeout: float = 5) -> Any:
        connection = self._socket
        if not self.running or connection is None:
            raise PlayerError("Nothing is playing.")
        with self._send_lock:
            self._request_id += 1
            request_id = self._request_id
            payload = json.dumps({"command": list(args), "request_id": request_id}) + "\n"
            try:
                connection.sendall(payload.encode())
            except OSError as exc:
                raise PlayerError("mpv stopped unexpectedly.") from exc
        with self._condition:
            self._condition.wait_for(
                lambda: request_id in self._replies or self._socket is not connection, timeout
            )
            reply = self._replies.pop(request_id, None)
        if reply is None:
            raise PlayerError("mpv did not respond.")
        if reply.get("error") not in (None, "success"):
            raise PlayerError(f"mpv refused the command: {reply['error']}")
        return reply.get("data")

    def get(self, name: str) -> Any:
        try:
            return self.command("get_property", name)
        except PlayerError:
            return None

    def close(self) -> None:
        connection, self._socket = self._socket, None
        if connection:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            connection.close()
        if self.process:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process = None


class Player:
    """Queue and playback state.

    ``_load_lock`` serialises loading, which can take seconds. ``_lock`` guards
    the queue and is only held briefly, so pause and status always answer.
    ``_generation`` changes with every new intent; a slow load that finds a
    newer generation gives up instead of playing the wrong track.
    """

    def __init__(
        self, settings: Settings, mpv: Any | None = None, resolver: Any | None = None
    ) -> None:
        self.settings = settings
        self.mpv = mpv or Mpv(runtime_dir(settings) / "mpv.sock", self._on_event)
        self.resolver = resolver or StreamResolver(settings)
        self.queue: list[dict[str, Any]] = []
        self.index = -1
        self.state = "stopped"  # stopped, loading, playing, paused, ended, error
        self.repeat_mode = "off"
        self.volume = 100
        self.error: str | None = None
        self.skipped: list[dict[str, Any]] = []
        self.last_active = time.monotonic()
        self._lock = threading.RLock()
        self._load_lock = threading.Lock()
        self._generation = 0
        self._loaded_generation = -1
        self._load_result: str | None = None
        self._load_event = threading.Event()
        self._retried: str | None = None
        self._paused_at: float | None = None

    # -- mpv events ---------------------------------------------------------
    def _on_event(self, message: dict[str, Any]) -> None:
        event, reason = message.get("event"), message.get("reason")
        if event == "file-loaded":
            self._load_result = "ok"
            self._load_event.set()
        elif event == "end-file" and reason in {"eof", "error"}:
            if not self._load_event.is_set():
                if reason == "error":  # an eof here still belongs to the replaced track
                    self._load_result = "error"
                    self._load_event.set()
            else:
                generation = self._loaded_generation
                threading.Thread(
                    target=self._finished, args=(generation, reason == "error"), daemon=True
                ).start()
        elif event == "mpv-gone":
            self._load_result = "error"
            self._load_event.set()
            with self._lock:
                if self.state in {"playing", "paused"}:
                    self.state, self.error = "error", "mpv stopped unexpectedly."

    def _finished(self, generation: int, failed: bool) -> None:
        """The current track ended by itself: continue with the queue."""
        with self._lock:
            if generation != self._generation or self.index < 0:
                return  # the user already did something else
            track = self.queue[self.index]
            if failed and self._retried != track["videoId"]:
                # Usually a stream link that expired during a long pause.
                self._retried = track["videoId"]
                self.resolver.forget(track["videoId"])
                position = self._paused_at
            elif self.repeat_mode == "one" and not failed:
                position = None
            else:
                position = None
                following = self._following(1)
                if following is None:
                    self.state = "ended"
                    self._generation += 1
                    return
                self.index = following
            self._generation += 1
            generation = self._generation
        with contextlib.suppress(PlayerError):
            self._load(generation, skip_failures=True, position=position)

    def _following(self, step: int) -> int | None:
        target = self.index + step
        if 0 <= target < len(self.queue):
            return target
        if self.repeat_mode == "all" and self.queue:
            return target % len(self.queue)
        return None

    # -- loading ------------------------------------------------------------
    def _load(
        self, generation: int, *, skip_failures: bool, position: float | None = None
    ) -> dict[str, Any]:
        with self._load_lock:
            for _ in range(MAX_SKIPS):
                with self._lock:
                    if generation != self._generation:
                        return self.now_playing()
                    track = self.queue[self.index]
                    self.state, self.error = "loading", None
                try:
                    if not self._start(track, generation, position):
                        return self.now_playing()
                    self._prefetch()
                    return self.now_playing()
                except PlayerError as exc:
                    with self._lock:
                        if generation != self._generation:
                            return self.now_playing()
                        self.error = str(exc)
                        following = self._following(1) if skip_failures else None
                        if following is None or following == self.index:
                            self.state = "error"
                            self._silence()
                            raise
                        self.skipped = [*self.skipped, {**track, "reason": str(exc)}][-10:]
                        self.index = following
                position = None
            with self._lock:
                self.state = "error"
                self.error = f"Stopped after {MAX_SKIPS} tracks in a row failed. {self.error}"
                self._silence()
                raise PlayerError(self.error)

    def _silence(self) -> None:
        with contextlib.suppress(PlayerError):
            self.mpv.command("stop")

    def _start(self, track: dict[str, Any], generation: int, position: float | None) -> bool:
        url = self.resolver.resolve(track["videoId"])
        self.mpv.start()
        artists = ", ".join(a.get("name") or "" for a in track.get("artists") or [])
        title = " - ".join(x for x in (artists, track.get("title")) if x) or "YouTube Music"
        with self._lock:
            if generation != self._generation:
                return False
            self._load_event.clear()
            self._load_result = None
            self._loaded_generation = generation
            self.mpv.command("set_property", "force-media-title", title)
            self.mpv.command("set_property", "volume", self.volume)
            self.mpv.command("set_property", "pause", False)
            self.mpv.command("loadfile", url, "replace")
        if not self._load_event.wait(LOAD_TIMEOUT) or self._load_result != "ok":
            self.resolver.forget(track["videoId"])
            raise PlayerError(
                f"The audio for {track.get('title') or track['videoId']} did not load."
            )
        with self._lock:
            if generation != self._generation:
                return False
            self.state = "playing"
            self.last_active = time.monotonic()
        if position:
            with contextlib.suppress(PlayerError):
                self.mpv.command("seek", position, "absolute")
        return True

    def _prefetch(self) -> None:
        with self._lock:
            following = self._following(1)
            if following is not None:
                self.resolver.prefetch(self.queue[following]["videoId"])

    def _go(self, index: int, *, skip_failures: bool = False) -> dict[str, Any]:
        with self._lock:
            self.index = index
            self._generation += 1
            generation = self._generation
            self._retried = self._paused_at = None
        return self._load(generation, skip_failures=skip_failures)

    # -- actions ------------------------------------------------------------
    @staticmethod
    def _clean(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cleaned = [dict(track) for track in tracks if track.get("videoId")]
        if not cleaned:
            raise PlayerError("None of these tracks can be played.")
        return cleaned[:MAX_QUEUE]

    def _require_queue(self) -> None:
        if not self.queue or self.state == "stopped":
            raise PlayerError("Nothing is playing. Start a song, album or playlist first.")

    def ping(self) -> dict[str, Any]:
        return {"version": __version__, "pid": os.getpid()}

    def play_queue(
        self, tracks: list[dict[str, Any]], shuffle: bool = False, skip_failures: bool = False
    ) -> dict[str, Any]:
        cleaned = self._clean(tracks)
        if shuffle:
            random.shuffle(cleaned)
        with self._lock:
            self.queue, self.skipped = cleaned, []
        return self._go(0, skip_failures=skip_failures)

    def add(self, tracks: list[dict[str, Any]], position: str = "end") -> dict[str, Any]:
        cleaned = self._clean(tracks)
        with self._lock:
            idle = not self.queue or self.state in {"stopped", "ended", "error"}
            if len(self.queue) + len(cleaned) > MAX_QUEUE:
                raise PlayerError(f"The queue is limited to {MAX_QUEUE} tracks.")
            at = self.index + 1 if position == "next" or self.state == "error" else len(self.queue)
            self.queue[at:at] = cleaned
        if idle:
            return self._go(at, skip_failures=len(cleaned) > 1)
        self._prefetch()
        return self.now_playing()

    def _check_position(self, position: int) -> int:
        if not 1 <= position <= len(self.queue):
            raise PlayerError(f"Queue positions go from 1 to {len(self.queue)}.")
        return position - 1

    def remove(self, position: int) -> dict[str, Any]:
        with self._lock:
            self._require_queue()
            index = self._check_position(position)
            if index == self.index:
                raise PlayerError("That track is playing. Skip to the next one instead.")
            del self.queue[index]
            self.index -= index < self.index
        return self.now_playing()

    def move(self, position: int, new_position: int) -> dict[str, Any]:
        with self._lock:
            self._require_queue()
            source, target = self._check_position(position), self._check_position(new_position)
            current = self.queue[self.index]
            self.queue.insert(target, self.queue.pop(source))
            self.index = next(i for i, track in enumerate(self.queue) if track is current)
        self._prefetch()
        return self.now_playing()

    def jump(self, position: int) -> dict[str, Any]:
        with self._lock:
            self._require_queue()
            index = self._check_position(position)
        return self._go(index)

    def clear_upcoming(self) -> dict[str, Any]:
        with self._lock:
            del self.queue[self.index + 1 :]
        return self.now_playing()

    def shuffle(self) -> dict[str, Any]:
        with self._lock:
            self._require_queue()
            upcoming = self.queue[self.index + 1 :]
            random.shuffle(upcoming)
            self.queue[self.index + 1 :] = upcoming
        self._prefetch()
        return self.now_playing()

    def pause(self) -> dict[str, Any]:
        with self._lock:
            self._require_queue()
            if self.state == "loading":
                raise PlayerError("The track is still loading. Try again in a moment.")
            if self.state not in {"playing", "paused"}:
                raise PlayerError("Nothing is playing.")
            self.mpv.command("set_property", "pause", True)
            self._paused_at = self.mpv.get("time-pos")
            self.state = "paused"
            self.last_active = time.monotonic()
        return self.now_playing()

    def resume(self) -> dict[str, Any]:
        with self._lock:
            self._require_queue()
            if self.state in {"playing", "loading"}:
                return self.now_playing()
            if self.state == "paused" and self.mpv.running:
                self.mpv.command("set_property", "pause", False)
                self.state = "playing"
                return self.now_playing()
            index = self.index
        return self._go(index)  # the queue ended or mpv died: play the track again

    def next_track(self) -> dict[str, Any]:
        with self._lock:
            self._require_queue()
            following = self._following(1)
            if following is None:
                raise PlayerError("This is the last track in the queue.")
        return self._go(following, skip_failures=True)

    def previous_track(self) -> dict[str, Any]:
        with self._lock:
            self._require_queue()
            previous = self._following(-1)
            restart = (self.mpv.get("time-pos") or 0) > 5 or previous is None
            if restart and self.state in {"playing", "paused"}:
                self.mpv.command("seek", 0, "absolute")
                return self.now_playing()
        return self._go(self.index if restart else previous)

    def seek(self, seconds: float, relative: bool = False) -> dict[str, Any]:
        with self._lock:
            if self.state not in {"playing", "paused"}:
                raise PlayerError("Nothing is playing.")
            duration = self.mpv.get("duration")
            target = seconds + ((self.mpv.get("time-pos") or 0) if relative else 0)
            if not relative and duration and target > duration:
                raise PlayerError(f"The track is only {int(duration)} seconds long.")
            self.mpv.command("seek", max(0, target), "absolute")
        return self.now_playing()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._generation += 1
            self.queue, self.index, self.skipped = [], -1, []
            self.state, self.error = "stopped", None
            self._load_event.set()
            if self.mpv.running:
                self._silence()
        return self.now_playing()

    def set_repeat(self, mode: str) -> dict[str, Any]:
        if mode not in {"off", "one", "all"}:
            raise PlayerError("Repeat mode must be off, one or all.")
        self.repeat_mode = mode
        return self.now_playing()

    def set_volume(self, volume: int) -> dict[str, Any]:
        if not 0 <= volume <= 100:
            raise PlayerError("Volume must be between 0 and 100.")
        self.volume = volume
        if self.mpv.running:
            self.mpv.command("set_property", "volume", volume)
        return self.now_playing()

    def now_playing(self) -> dict[str, Any]:
        with self._lock:
            active = self.state in {"playing", "paused"}
            result: dict[str, Any] = {
                "state": self.state,
                "playing": self.state == "playing",
                "track": self.queue[self.index] if 0 <= self.index < len(self.queue) else None,
                "position_seconds": self.mpv.get("time-pos") if active else None,
                "duration_seconds": self.mpv.get("duration") if active else None,
                "volume": self.volume,
                "repeat_mode": self.repeat_mode,
                "queue_position": self.index + 1,
                "queue": list(self.queue),
            }
            if self.error:
                result["error"] = self.error
            if self.skipped:
                result["skipped"] = list(self.skipped)
            return result

    def shutdown(self) -> dict[str, Any]:
        self.stop()
        # Answer first, then leave through the daemon's normal cleanup.
        threading.Timer(0.2, os.kill, args=(os.getpid(), signal.SIGTERM)).start()
        return {"state": "stopped"}


class PlayerDaemon:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.directory = runtime_dir(settings)
        self.player = Player(settings)

    def serve(self) -> None:
        import fcntl

        lock = open(self.directory / "player.lock", "w")  # noqa: SIM115 - held until exit
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # another daemon won the race
        path = self.directory / "player.sock"
        with contextlib.suppress(FileNotFoundError):
            path.unlink()

        def leave(*_: Any) -> None:
            raise SystemExit

        signal.signal(signal.SIGTERM, leave)
        signal.signal(signal.SIGINT, leave)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(path))
                path.chmod(0o600)
                server.listen(8)
                server.settimeout(30)
                keep_alive(self.settings)
                while True:
                    try:
                        connection, _ = server.accept()
                    except TimeoutError:
                        if self._idle():
                            return
                        continue
                    self.player.last_active = time.monotonic()
                    connection.settimeout(30)
                    threading.Thread(target=self._handle, args=(connection,), daemon=True).start()
        finally:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            self.player.mpv.close()

    def _idle(self) -> bool:
        if self.player.state in {"playing", "loading"}:
            self.player.last_active = time.monotonic()
        limit = PAUSED_EXIT_SECONDS if self.player.state == "paused" else IDLE_EXIT_SECONDS
        return time.monotonic() - self.player.last_active > limit

    def _handle(self, connection: socket.socket) -> None:
        with connection:
            try:
                request = _receive(connection)
                action = request.get("action")
                if action not in ACTIONS:
                    raise PlayerError(f"Unknown player action: {action}")
                result = getattr(self.player, action)(**(request.get("args") or {}))
                response = {"ok": True, "result": result}
            except PlayerError as exc:
                response = {"ok": False, "error": str(exc)}
            except Exception as exc:  # one bad request must not take the player down
                response = {"ok": False, "error": f"Player error ({type(exc).__name__})."}
            with contextlib.suppress(OSError):
                connection.settimeout(30)
                connection.sendall((json.dumps(response) + "\n").encode())


def _receive(connection: socket.socket) -> dict[str, Any]:
    data = bytearray()
    while not data.endswith(b"\n"):
        chunk = connection.recv(65536)
        if not chunk:
            break
        data += chunk
    return json.loads(data or b"{}")


def _send(path: Path, action: str, args: dict[str, Any]) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(path))
        # Loading may skip over several unavailable tracks.
        client.settimeout(180 if action != "ping" else 5)
        client.sendall((json.dumps({"action": action, "args": args}) + "\n").encode())
        response = _receive(client)
    if not response:
        raise PlayerError("The player stopped unexpectedly. Try again.")
    if not response.get("ok"):
        raise PlayerError(str(response.get("error") or "The player command failed."))
    return response["result"]


OFFLINE = (FileNotFoundError, ConnectionRefusedError, ConnectionResetError)
STOPPED: dict[str, Any] = {"state": "stopped", "playing": False, "track": None, "queue": []}


def player_command(
    settings: Settings, action: str, *, start: bool = False, **args: Any
) -> dict[str, Any]:
    """Send one command to the daemon. Only actions that play something start it."""
    if problem := supported():
        raise PlayerError(problem)
    path = runtime_dir(settings) / "player.sock"
    try:
        try:
            if start and _send(path, "ping", {}).get("version") != __version__:
                _send(path, "shutdown", {})  # left over from before an upgrade
                time.sleep(0.5)
        except OFFLINE:
            pass
        try:
            return _send(path, action, args)
        except OFFLINE:
            if action in {"now_playing", "stop", "shutdown"}:
                return dict(STOPPED)
            if not start:
                raise PlayerError(
                    "Nothing is playing. Start a song, album or playlist first."
                ) from None
        _spawn(settings, path)
        return _send(path, action, args)
    except TimeoutError:
        raise PlayerError("The player did not answer in time.") from None
    except OSError as exc:
        raise PlayerError("The player could not be reached. Try again.") from exc


def _spawn(settings: Settings, path: Path) -> None:
    with open(path.parent / "player.log", "wb") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "youtube_music_assistant.player"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            env={**os.environ, "YTM_ASSISTANT_DATA_DIR": str(settings.data_dir)},
        )
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with contextlib.suppress(PlayerError, OSError):
            _send(path, "ping", {})
            return
        if process.poll() not in (None, 0):
            break
        time.sleep(0.1)
    raise PlayerError(f"The player could not be started. See {path.parent / 'player.log'}.")


def main() -> None:
    PlayerDaemon(Settings.from_environment()).serve()


if __name__ == "__main__":
    main()
