from __future__ import annotations

import sys
import threading
import time

import pytest

from youtube_music_assistant.errors import PlayerError
from youtube_music_assistant.streams import StreamResolver

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="playback needs Unix sockets")
if sys.platform != "win32":
    from youtube_music_assistant import player as module
    from youtube_music_assistant.player import Player, player_command


class FakeMpv:
    def __init__(self):
        self.running, self.on_event, self.loaded = False, None, []
        self.props = {"time-pos": 1.0, "duration": 200.0}
        self.broken: set[str] = set()

    def start(self):
        self.running = True

    def close(self):
        self.running = False

    def get(self, name):
        return self.props.get(name)

    def command(self, *args):
        if args[0] == "loadfile":
            self.loaded.append(args[1])
            event = (
                {"event": "end-file", "reason": "error"}
                if args[1] in self.broken
                else {"event": "file-loaded"}
            )
            threading.Thread(target=self.on_event, args=(event,)).start()


class FakeResolver:
    def __init__(self):
        self.bad: set[str] = set()
        self.forgotten: list[str] = []
        self.gate = threading.Event()
        self.gate.set()

    def resolve(self, video_id):
        self.gate.wait(5)
        if video_id in self.bad:
            raise PlayerError(f"no audio for {video_id}")
        return f"url:{video_id}"

    def prefetch(self, video_id): ...

    def forget(self, video_id):
        self.forgotten.append(video_id)


@pytest.fixture
def player(settings):
    mpv = FakeMpv()
    player = Player(settings, mpv=mpv, resolver=FakeResolver())
    mpv.on_event = player._on_event
    return player


def tracks(names):
    return [{"videoId": name, "title": name.upper()} for name in names]


def until(condition):
    deadline = time.monotonic() + 3
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def end(player, reason="eof"):
    player._on_event({"event": "end-file", "reason": reason})


def test_queue_advances_and_ends(player):
    assert player.play_queue(tracks("ab"))["playing"] is True
    end(player)
    until(lambda: player.index == 1 and player.state == "playing")
    end(player)
    until(lambda: player.state == "ended")
    assert player.now_playing()["playing"] is False
    assert player.resume()["track"]["videoId"] == "b"


def test_dead_tracks_are_skipped_and_reported(player):
    player.resolver.bad = {"b"}
    player.mpv.broken = {"url:c"}
    player.play_queue(tracks("abcd"))
    end(player)
    until(lambda: player.index == 3 and player.state == "playing")
    assert [t["videoId"] for t in player.now_playing()["skipped"]] == ["b", "c"]


def test_requested_track_is_not_silently_replaced(player):
    player.resolver.bad = {"a"}
    with pytest.raises(PlayerError, match="no audio for a"):
        player.play_queue(tracks("ab"))
    status = player.now_playing()
    assert status["state"] == "error" and status["playing"] is False and status["error"]


def test_gives_up_when_everything_fails(player):
    player.resolver.bad = set("abcdefgh")
    with pytest.raises(PlayerError, match="in a row"):
        player.play_queue(tracks("abcdefgh"), skip_failures=True)
    assert player.state == "error"


def test_repeat(player):
    player.play_queue(tracks("ab"))
    player.set_repeat("one")
    end(player)
    until(lambda: player.mpv.loaded == ["url:a", "url:a"] and player.state == "playing")
    player.set_repeat("all")
    player.next_track()
    assert player.next_track()["track"]["videoId"] == "a"
    with pytest.raises(PlayerError):
        player.set_repeat("sometimes")


def test_expired_stream_is_fetched_again_once(player):
    player.play_queue(tracks("ab"))
    end(player, "error")
    until(lambda: player.mpv.loaded == ["url:a", "url:a"] and player.state == "playing")
    assert player.resolver.forgotten == ["a"]
    end(player, "error")
    until(lambda: player.index == 1 and player.state == "playing")


def test_stop_cancels_a_slow_load(player):
    player.resolver.gate.clear()
    worker = threading.Thread(target=player.play_queue, args=(tracks("a"),))
    worker.start()
    until(lambda: player.state == "loading")
    assert player.now_playing()["state"] == "loading"  # answers while loading
    player.stop()
    player.resolver.gate.set()
    worker.join(3)
    assert player.state == "stopped" and player.mpv.loaded == []


def test_newest_request_wins(player):
    player.resolver.gate.clear()
    first = threading.Thread(target=player.play_queue, args=(tracks("a"),))
    first.start()
    until(lambda: player.state == "loading")
    second = threading.Thread(target=player.play_queue, args=(tracks("b"),))
    second.start()
    until(lambda: player.queue[0]["videoId"] == "b" and player._generation == 2)
    player.resolver.gate.set()
    first.join(3)
    second.join(3)
    assert player.mpv.loaded == ["url:b"] and player.state == "playing"


def test_queue_editing_keeps_the_current_track(player):
    player.play_queue(tracks("abcd"))
    player.jump(2)
    player.add(tracks("x"), position="next")
    assert "".join(t["videoId"] for t in player.queue) == "abxcd"
    player.remove(1)
    player.move(4, 1)
    assert "".join(t["videoId"] for t in player.queue) == "dbxc"
    assert player.now_playing()["track"]["videoId"] == "b"
    player.shuffle()
    assert "".join(t["videoId"] for t in player.queue[:2]) == "db"
    player.clear_upcoming()
    assert len(player.queue) == 2
    with pytest.raises(PlayerError, match="is playing"):
        player.remove(2)
    with pytest.raises(PlayerError, match="from 1 to 2"):
        player.jump(9)


def test_adding_to_an_idle_player_starts_it(player):
    assert player.add(tracks("ab"))["track"]["videoId"] == "a"
    end(player)
    until(lambda: player.index == 1 and player.state == "playing")
    end(player)
    until(lambda: player.state == "ended")
    assert player.add(tracks("c"))["track"]["videoId"] == "c"


def test_limits_when_nothing_plays(player):
    for action in (player.pause, player.resume, player.next_track, player.previous_track):
        with pytest.raises(PlayerError):
            action()
    with pytest.raises(PlayerError):
        player.seek(5)
    with pytest.raises(PlayerError):
        player.set_volume(150)
    assert player.stop()["state"] == "stopped"


def test_mpv_crash_is_noticed(player):
    player.play_queue(tracks("a"))
    player.mpv.running = False
    player._on_event({"event": "mpv-gone"})
    assert player.now_playing()["state"] == "error"
    assert player.resume()["playing"] is True


def test_status_does_not_start_anything(settings, monkeypatch):
    monkeypatch.setattr(module, "supported", lambda: None)
    monkeypatch.setattr(module, "_spawn", lambda *a: pytest.fail("started the player"))
    assert player_command(settings, "now_playing")["state"] == "stopped"
    with pytest.raises(PlayerError, match="Nothing is playing"):
        player_command(settings, "pause")


def test_stream_fallbacks(logged_in, monkeypatch):
    resolver = StreamResolver(logged_in)
    seen = []

    def extract(video_id, *, use_login, clients):
        seen.append(use_login)
        return f"https://x/{len(seen)}?expire=99999999999"

    def check(url):
        if "/3" not in url:
            raise PlayerError("stream refused with HTTP 403")

    monkeypatch.setattr(resolver, "_extract", extract)
    monkeypatch.setattr(resolver, "_check", check)
    assert "/3" in resolver.resolve("a") and seen == [True, False, False]
    resolver.resolve("a")
    assert len(seen) == 3  # cached
    monkeypatch.setenv("YTM_ASSISTANT_PLAYBACK_LOGIN", "off")
    assert all(not use_login for use_login, _ in resolver._strategies())
