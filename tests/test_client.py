from __future__ import annotations

import pytest
import requests
from ytmusicapi.exceptions import YTMusicServerError

from youtube_music_assistant import ids
from youtube_music_assistant.client import YtMusicClient
from youtube_music_assistant.config import Selection
from youtube_music_assistant.errors import AuthExpiredError, AuthRequiredError, MusicAssistantError
from youtube_music_assistant.shaping import music_url, page, prune

V1, V2, V3 = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"


def track(video_id, entry=None, **extra):
    return {"videoId": video_id, "title": video_id[0].upper(), "setVideoId": entry, **extra}


class FakeApi:
    """Records calls. ``replies`` maps a method to a value, an exception or a function."""

    def __init__(self, **replies):
        self.replies, self.calls = replies, []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            reply = self.replies.get(name, "STATUS_SUCCEEDED")
            if isinstance(reply, list) and reply and isinstance(reply[0], Exception):
                reply = reply.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply(*args, **kwargs) if callable(reply) else reply

        return call

    def named(self, name):
        return [(args, kwargs) for called, args, kwargs in self.calls if called == name]


@pytest.fixture
def make(logged_in):
    return lambda **replies: YtMusicClient(logged_in, api=FakeApi(**replies))


# -- shaping and IDs ------------------------------------------------------------
def test_search_is_compact_and_linked(make):
    hit = {
        "videoId": V1,
        "thumbnails": [{"url": "small"}, {"url": "large"}],
        "feedbackTokens": {"add": "x"},
        "album": None,
    }
    result = make(search=[hit] * 5).search("song", limit=3)
    assert result["items"][0] == {
        "videoId": V1,
        "thumbnail": "large",
        "url": f"https://music.youtube.com/watch?v={V1}",
    }
    assert result["count"] == 3 and result["has_more"] is True


def test_song_details_do_not_leak_stream_links(make):
    song = {
        "videoDetails": {"videoId": V1, "title": "T", "thumbnail": {"thumbnails": [{"url": "u"}]}},
        "streamingData": {"formats": [{"url": "https://x.googlevideo.com/?ip=1.2.3.4"}]},
        "playabilityStatus": {"status": "OK"},
    }
    result = make(get_song=song).get_song(V1)
    assert "googlevideo" not in str(result)
    assert result["result"]["playable"] is True and result["result"]["thumbnail"] == "u"


def test_paging():
    items = [{"n": n} for n in range(7)]
    assert page(items, limit=3, offset=3)["items"] == items[3:6]
    assert page(items, limit=3, offset=3)["has_more"] is True
    assert page(items, limit=3, offset=6)["has_more"] is False
    assert page(None, limit=3)["items"] == []


def test_long_playlists_are_not_cut_short(make):
    client = make(get_playlist={"title": "P", "tracks": [track(V1)] * 600})
    result = client.get_playlist("PL1", limit=500)["result"]
    assert result["track_count_returned"] == 500 and result["has_more"] is True


def test_prune_keeps_false_and_zero():
    assert prune({"a": False, "b": 0, "c": None, "d": [], "e": {}}) == {"a": False, "b": 0}


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        (
            f"https://music.youtube.com/watch?v={V1}&list=PLx",
            {"video_id": V1, "playlist_id": "PLx"},
        ),
        (f"https://youtu.be/{V1}?t=4", {"video_id": V1}),
        (f"https://www.youtube.com/shorts/{V1}", {"video_id": V1}),
        ("https://music.youtube.com/browse/VLPLx", {"playlist_id": "PLx"}),
        ("https://music.youtube.com/browse/MPREb_1", {"browse_id": "MPREb_1"}),
        ("https://music.youtube.com/channel/UC1", {"channel_id": "UC1"}),
    ],
)
def test_links(link, expected):
    assert ids.parse_link(link) == expected


@pytest.mark.parametrize(
    "link", ["https://evil.example/watch?v=" + V1, "https://youtube.com/", "file:///etc/passwd"]
)
def test_foreign_links_are_refused(link):
    with pytest.raises(MusicAssistantError):
        ids.parse_link(link)


def test_ids_are_validated():
    assert ids.playlist_id("VLPL1") == "PL1"
    for bad in ("", "short", "a b", "../../x"):
        with pytest.raises(MusicAssistantError):
            ids.video_id(bad)
    with pytest.raises(MusicAssistantError):
        ids.album_id("PL1")


def test_urls():
    assert music_url({"browseId": "VLPL1"}) == "https://music.youtube.com/playlist?list=PL1"
    assert music_url({"browseId": "UC1"}) == "https://music.youtube.com/channel/UC1"
    assert music_url({}) is None


# -- errors ---------------------------------------------------------------------
def test_login_needed(settings):
    client = YtMusicClient(settings, api=FakeApi())
    for call in (client.library_playlists, client.list_accounts, client.account_info):
        with pytest.raises(AuthRequiredError, match="login"):
            call()
    with pytest.raises(AuthRequiredError):
        client.rate_song(V1, "like")
    assert client.auth_status()["authenticated"] is False


def test_transient_errors_are_retried_for_reads_only(make):
    busy = YTMusicServerError("Server returned HTTP 503: busy")
    client = make(get_explore=[busy, {}], rate_song=busy)
    client._injected.replies["get_explore"] = lambda: {"trending": []}
    client.explore()
    with pytest.raises(MusicAssistantError):
        client.rate_song(V1, "like")
    assert len(client._injected.named("rate_song")) == 1

    flaky = make(get_history=[requests.ConnectionError(), requests.ConnectionError()])
    with pytest.raises(MusicAssistantError, match="internet"):
        flaky.history()
    assert len(flaky._injected.named("get_history")) == 2


@pytest.mark.parametrize(
    ("error", "kind", "message"),
    [
        (YTMusicServerError("Server returned HTTP 401: no"), AuthExpiredError, "login"),
        (YTMusicServerError("Server returned HTTP 429: no"), MusicAssistantError, "rate limiting"),
        (YTMusicServerError("Server returned HTTP 404: no"), MusicAssistantError, "ID"),
        (KeyError("contents"), MusicAssistantError, "may not exist"),
    ],
)
def test_errors_are_explained(make, error, kind, message):
    with pytest.raises(kind, match=message):
        make(get_history=error).history()


def test_expired_login_is_not_mistaken_for_an_empty_library(logged_in, monkeypatch):
    api = FakeApi(get_library_songs=[], get_account_info=KeyError("header"))
    monkeypatch.setattr(YtMusicClient, "build_api", lambda *a: api)
    with pytest.raises(AuthExpiredError):
        YtMusicClient(logged_in).library_songs()
    api.replies["get_account_info"] = {"accountName": "Sam"}
    assert YtMusicClient(logged_in).library_songs()["count"] == 0


def test_damaged_login_file(logged_in):
    logged_in.auth_file.write_text("{broken")
    with pytest.raises(AuthRequiredError, match="could not be read"):
        YtMusicClient(logged_in).library_songs()


# -- library --------------------------------------------------------------------
def test_save_song(make):
    ok = {"feedbackResponses": [{"isProcessed": True}]}
    song = track(V1, inLibrary=False, feedbackTokens={"add": "A", "remove": "R"})
    client = make(get_watch_playlist={"tracks": [song]}, edit_song_library_status=ok)
    assert client.save_song(V1)["changed"] is True
    assert client._injected.named("edit_song_library_status") == [((["A"],), {})]
    assert client.save_song(V1, saved=False)["changed"] is False

    client = make(
        get_watch_playlist={"tracks": [song]},
        edit_song_library_status={"feedbackResponses": [{"isProcessed": False}]},
    )
    with pytest.raises(MusicAssistantError, match="did not apply"):
        client.save_song(V1)
    with pytest.raises(MusicAssistantError, match="Music videos"):
        make(get_watch_playlist={"tracks": [track(V1)]}, search=[]).save_song(V1)


def test_brand_channel_limits(make, monkeypatch, tmp_path):
    client = make()
    monkeypatch.setattr(YtMusicClient, "selection", lambda self: Selection("0", "111"))
    song = tmp_path / "a.mp3"
    song.write_bytes(b"x")
    with pytest.raises(MusicAssistantError, match="personal"):
        client.upload_song(str(song))
    with pytest.raises(MusicAssistantError, match="brand"):
        client.remove_from_history([V1])
    assert client._injected.calls == []


def test_upload_checks_the_file_first(make, tmp_path):
    (tmp_path / "secrets.txt").write_text("x")
    for name in ("secrets.txt", "missing.mp3"):
        with pytest.raises(MusicAssistantError):
            make().upload_song(str(tmp_path / name))


# -- playlists ------------------------------------------------------------------
def test_create_playlist_is_private_and_chunked(make):
    songs = [f"{n:011d}" for n in range(250)]
    client = make(create_playlist="PL1")
    result = client.create_playlist("Mix", video_ids=[*songs, songs[0]])
    assert result["privacy"] == "PRIVATE" and result["songs_added"] == 250
    assert len(client._injected.named("add_playlist_items")) == 2

    client = make(create_playlist="PL1", add_playlist_items={"status": "STATUS_FAILED"})
    result = client.create_playlist("Mix", video_ids=songs)
    assert result["playlist_id"] == "PL1" and "Only 100 of 250" in result["warning"]


def test_add_skips_songs_already_there(make):
    client = make(get_playlist={"tracks": [track(V1, "e1")]})
    result = client.add_to_playlist("PL1", [V1, V2, V2])
    assert result["added"] == [V2] and result["already_present"] == [V1]
    assert client._injected.named("add_playlist_items")[0][0] == ("PL1", [V2])
    assert client.add_to_playlist("PL1", [V1])["added"] == []


def test_remove_by_song_or_entry(make):
    tracks = [track(V1, "e1"), track(V2, "e2"), track(V1, "e3")]
    client = make(get_playlist={"tracks": tracks})
    assert len(client.remove_from_playlist("PL1", video_ids=[V1])["removed"]) == 2
    client.remove_from_playlist("PL1", set_video_ids=["e3"])
    assert client._injected.named("remove_playlist_items")[1][0] == ("PL1", [tracks[2]])
    with pytest.raises(MusicAssistantError, match="None of these"):
        client.remove_from_playlist("PL1", video_ids=[V3])
    with pytest.raises(MusicAssistantError, match="another channel"):
        make(get_playlist={"tracks": [track(V1)]}).remove_from_playlist("PL1", video_ids=[V1])


@pytest.mark.parametrize(
    ("position", "target", "item"),
    [(1, 3, "e1"), (3, 1, ("e3", "e1")), (1, 2, ("e1", "e3")), (3, 2, ("e3", "e2"))],
)
def test_move(make, position, target, item):
    tracks = [track(V1, "e1"), track(V2, "e2"), track(V3, "e3")]
    client = make(get_playlist={"tracks": tracks})
    client.move_in_playlist("PL1", position, target)
    assert client._injected.named("edit_playlist") == [(("PL1",), {"moveItem": item})]


def test_delete_needs_confirmation_and_ownership(make):
    client = make(get_playlist={"title": "Mine", "owned": True, "trackCount": 9})
    assert client.delete_playlist("PL1")["deleted"] is False
    assert client._injected.named("delete_playlist") == []
    assert client.delete_playlist("PL1", confirm=True)["deleted"] is True
    with pytest.raises(MusicAssistantError, match="belongs to"):
        make(get_playlist={"title": "X", "owned": False}).delete_playlist("PL1", confirm=True)


@pytest.mark.parametrize("playlist", ["LM", "RDAMVM1", "OLAK5uy_1", "SE"])
def test_automatic_playlists_cannot_be_edited(make, playlist):
    client = make()
    with pytest.raises(MusicAssistantError):
        client.add_to_playlist(playlist, [V1])
    assert client._injected.calls == []


def test_failure_status_is_an_error(make):
    with pytest.raises(MusicAssistantError, match="refused"):
        make(edit_playlist="STATUS_FAILED").edit_playlist("PL1", title="New")
    with pytest.raises(MusicAssistantError, match="Nothing to change"):
        make().edit_playlist("PL1")


def test_collaboration_link_round_trip(make):
    reply = {"status": "STATUS_SUCCEEDED", "joinCollaborationToken": "tok"}
    url = make(edit_playlist=reply).edit_playlist("PL1", collaboration=True)["invite_url"]
    client = make()
    client.join_playlist(url)
    assert client._injected.named("join_collaborative_playlist") == [(("PL1", "tok"), {})]
