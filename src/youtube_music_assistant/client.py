"""YouTube Music operations, on top of the unofficial ytmusicapi library."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import threading
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import requests
from ytmusicapi import YTMusic
from ytmusicapi.constants import YTM_BASE_API
from ytmusicapi.exceptions import YTMusicGatedError, YTMusicServerError, YTMusicUserError
from ytmusicapi.helpers import get_authorization, sapisid_from_cookie
from ytmusicapi.models.content.enums import LikeStatus, PlaylistSortOrder

from youtube_music_assistant import ids
from youtube_music_assistant.accounts import Channel, fetch_channels, find_channel
from youtube_music_assistant.config import Selection, Settings, write_private_json
from youtube_music_assistant.errors import (
    AuthExpiredError,
    AuthRequiredError,
    MusicAssistantError,
    PlayerError,
)
from youtube_music_assistant.launch import command_text
from youtube_music_assistant.session import BOUND_NOTE, SavedLogin
from youtube_music_assistant.shaping import cap_sections, music_url, page, prune, redact_error

SearchFilter = Literal[
    "songs", "videos", "albums", "artists", "playlists", "community_playlists",
    "featured_playlists", "profiles", "podcasts", "episodes",
]  # fmt: skip
SearchScope = Literal["library", "uploads"]
LibraryOrder = Literal["a_to_z", "z_to_a", "recently_added"]
Rating = Literal["like", "dislike", "none"]
Privacy = Literal["PRIVATE", "UNLISTED", "PUBLIC"]
ReleaseKind = Literal["albums", "singles"]
ReleaseOrder = Literal["Recency", "Popularity", "Alphabetical order"]
SortOrder = Literal[
    "MANUAL", "NEWEST_FIRST", "NEWEST_LAST", "TOP_VOTED", "TITLE", "ARTIST", "ALBUM"
]
UploadKind = Literal["songs", "albums", "artists"]

MAX_ITEMS = 5000
MAX_SONGS_PER_EDIT = 100
RATINGS = {
    "like": LikeStatus.LIKE,
    "dislike": LikeStatus.DISLIKE,
    "none": LikeStatus.INDIFFERENT,
}


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


class YtMusicClient:
    def __init__(self, settings: Settings | None = None, api: Any | None = None) -> None:
        self.settings = settings or Settings.from_environment()
        self._injected = api
        self._api: Any | None = None
        self._api_stamp: tuple[Any, ...] | None = None
        self._anonymous: Any | None = None
        self._session_verified = False
        self._lock = threading.RLock()
        self.login = SavedLogin(self.settings)

    # -- session --------------------------------------------------------------
    @property
    def authenticated(self) -> bool:
        return self.settings.auth_file.is_file()

    def _headers(self) -> dict[str, str]:
        try:
            headers = json.loads(self.settings.auth_file.read_text(encoding="utf-8"))
            return {str(key).lower(): str(value) for key, value in headers.items()}
        except (OSError, ValueError, AttributeError) as exc:
            raise AuthRequiredError(
                f"The saved login could not be read. Log in again: {command_text('login')}"
            ) from exc

    def selection(self) -> Selection:
        default = "0"
        if self.authenticated:
            default = self._headers().get("x-goog-authuser") or "0"
        return self.settings.load_selection(default)

    def build_api(self, headers: dict[str, str], selection: Selection) -> Any:
        headers = {str(key).lower(): value for key, value in headers.items()}
        headers["x-goog-authuser"] = selection.authuser
        origin = headers.setdefault("origin", "https://music.youtube.com")
        try:
            secret = sapisid_from_cookie(headers.get("cookie", ""))
        except KeyError:
            raise AuthRequiredError(
                f"The saved login is incomplete. Log in again: {command_text('login')}"
            ) from None
        headers["authorization"] = get_authorization(f"{secret} {origin}")
        return self._construct(auth=headers, user=selection.page_id)

    def _construct(self, **kwargs: Any) -> Any:
        try:
            return YTMusic(
                language=self.settings.language, location=self.settings.location, **kwargs
            )
        except YTMusicUserError as exc:
            raise MusicAssistantError(redact_error(str(exc))) from exc

    def _stamp(self) -> tuple[Any, ...]:
        def mtime(path: Path) -> int | None:
            try:
                return path.stat().st_mtime_ns
            except OSError:
                return None

        s = self.settings
        return (mtime(s.auth_file), mtime(s.selection_file), mtime(s.user_id_file))

    def api(self) -> Any:
        """The current session. A login or channel switch made elsewhere is picked up."""
        if self._injected is not None:
            return self._injected
        with self._lock:
            stamp = self._stamp()
            if self._api is None or stamp != self._api_stamp:
                if self.authenticated:
                    self._api = self.build_api(self._headers(), self.selection())
                    self._keep_new_cookies(self._api)
                else:
                    self._api = self._construct()
                self._api_stamp = stamp
                self._session_verified = False
            return self._api

    def _keep_new_cookies(self, api: Any) -> None:
        """Save the cookies YouTube replaces in its answers, and use them from then on."""

        def store(response: requests.Response, **_: Any) -> None:
            host = urlsplit(response.request.url or "").hostname or ""
            received = {c.name: c.value or "" for c in response.cookies}
            if not received or not host.endswith(".youtube.com"):
                return
            sent = response.request.headers.get("cookie") or ""
            with contextlib.suppress(OSError):  # a full disk must not break the request
                cookie = self.login.merge(str(sent), received)
                if cookie:
                    api.base_headers["cookie"] = cookie
                    with self._lock:
                        if self._api is api:
                            self._api_stamp = self._stamp()

        session = getattr(api, "_session", None)
        if isinstance(session, requests.Session):
            session.hooks["response"].append(store)

    def _require_auth(self) -> None:
        if not self.authenticated:
            raise AuthRequiredError(
                "This needs a YouTube Music login. Ask the user to run this in a terminal: "
                f"{command_text('login')} (never ask for cookies or passwords in chat)."
            )

    def _expired(self) -> AuthExpiredError:
        why = ""
        if self.login.state()["source"] == "shared":
            why = (
                "It was copied from a browser that kept using it, which ends the copy within "
                "hours; the separate sign-in window avoids that. "
            )
        elif self.login.device_bound():
            why = BOUND_NOTE + " "
        return AuthExpiredError(
            f"YouTube Music no longer accepts the saved login. {why}Ask the user to run this in "
            f"a terminal: {command_text('login')}"
        )

    def _probe(self, api: Any) -> dict[str, Any]:
        """Ask YouTube who we are, and report its answer instead of a guess."""
        session = getattr(api, "_session", None)
        if session is None:
            return {}
        try:
            response = session.post(
                f"{YTM_BASE_API}account/account_menu{api.params}",
                json=dict(api.context),
                headers=api.headers,
                cookies=api.cookies,
                timeout=15,
            )
        except requests.RequestException as exc:
            return {"reason": f"YouTube Music could not be reached ({type(exc).__name__})."}
        result: dict[str, Any] = {"http_status": response.status_code}
        try:
            body = response.json()
        except ValueError:
            body = {}
        error = body.get("error") or {}
        if error:
            result["youtube_error"] = redact_error(
                f"{error.get('status') or ''} {error.get('message') or ''}"
            )
        result["signed_in"] = "activeAccountHeaderRenderer" in response.text
        if result["signed_in"]:
            result["reason"] = "YouTube accepts the login, but its answer could not be read."
        elif response.status_code == 200:
            result["reason"] = "YouTube answered, but treats this session as signed out."
        else:
            result["reason"] = f"YouTube refused the login with HTTP {response.status_code}."
        return result

    def _run(self, name: str, action: Callable[[], Any], *, retry: bool = True) -> Any:
        """Run an upstream call and translate everything that can go wrong."""
        try:
            return action()
        except MusicAssistantError:
            raise
        except YTMusicGatedError as exc:
            raise MusicAssistantError(
                "YouTube Music wants a confirmation first. Open https://music.youtube.com with "
                "this channel, try the same action there once, and answer the dialog."
            ) from exc
        except YTMusicServerError as exc:
            text = str(exc)
            if "HTTP 401" in text or (self.authenticated and "HTTP 403" in text and retry):
                raise self._expired() from exc
            if retry and any(f"HTTP {code}" in text for code in (500, 502, 503, 504)):
                return self._run(name, action, retry=False)
            if "HTTP 429" in text:
                raise MusicAssistantError(
                    "YouTube Music is rate limiting requests. Wait a few minutes."
                ) from exc
            if "HTTP 404" in text or "HTTP 400" in text:
                raise MusicAssistantError(
                    f"YouTube Music rejected the request ({name}). The ID may be wrong or gone. "
                    + redact_error(text)
                ) from exc
            raise MusicAssistantError(
                f"YouTube Music failed ({name}): {redact_error(text)}"
            ) from exc
        except YTMusicUserError as exc:
            raise MusicAssistantError(redact_error(str(exc))) from exc
        except requests.RequestException as exc:
            if retry:
                return self._run(name, action, retry=False)
            raise MusicAssistantError(
                "YouTube Music could not be reached. Check the internet connection."
            ) from exc
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
            raise MusicAssistantError(
                f"YouTube Music returned something unexpected ({name}). The item may not exist, "
                "or YouTube changed its website and ytmusicapi needs an update."
            ) from exc

    def _call(self, method: str, *args: Any, auth: bool = False, **kwargs: Any) -> Any:
        if auth:
            self._require_auth()
        api = self.api()
        try:
            result = self._run(method, lambda: getattr(api, method)(*args, **kwargs))
            if auth and not result:
                self._verify_session(api)
        except AuthExpiredError as expired:
            if self._injected is not None:
                raise
            if self.login.refresh(force=True):
                api = self.api()
                return self._run(method, lambda: getattr(api, method)(*args, **kwargs))
            if auth or kwargs.get("scope"):
                raise
            return self._call_signed_out(expired, method, *args, **kwargs)
        return result

    def _call_signed_out(
        self, expired: AuthExpiredError, method: str, *args: Any, **kwargs: Any
    ) -> Any:
        """Public music needs no login, so a dead one should not get in the way."""
        with self._lock:
            if self._anonymous is None:
                self._anonymous = self._construct()
            api = self._anonymous
        try:
            return self._run(method, lambda: getattr(api, method)(*args, **kwargs))
        except MusicAssistantError:
            raise expired from None  # private, or really gone: the login matters here

    def _write(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """Like _call, but never repeated, and a failure status becomes an error."""
        self._require_auth()
        api = self.api()
        result = self._run(method, lambda: getattr(api, method)(*args, **kwargs), retry=False)
        status = result.get("status") if isinstance(result, dict) else result
        if isinstance(status, str) and "FAILED" in status:
            raise MusicAssistantError(
                "YouTube Music refused the change. The playlist may belong to another channel, "
                "or the item is unavailable."
            )
        return result

    def _verify_session(self, api: Any) -> None:
        """An expired login often yields empty lists, not errors. Tell the two apart."""
        if self._session_verified or self._injected is not None:
            return
        try:
            api.get_account_info()
        except requests.RequestException:
            return
        except Exception as exc:
            raise self._expired() from exc
        self._session_verified = True

    # -- account --------------------------------------------------------------
    def auth_status(self, *, validate: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {"authenticated": self.authenticated}
        if not self.authenticated:
            result["message"] = (
                "Not logged in. Search, charts, lyrics and playback work; the library, "
                "playlists and ratings need a login."
            )
            result["next_step"] = f"Run in a terminal: {command_text('login')}"
            return result
        if os.name == "posix":
            mode = stat.S_IMODE(self.settings.auth_file.stat().st_mode)
            result["auth_file_private"] = mode & 0o077 == 0
        selection = self.selection()
        result["channel_type"] = "brand" if selection.page_id else "personal"
        if validate:
            try:
                result["account"] = self.account_info()["result"]
                result["validated"] = True
            except MusicAssistantError as exc:
                result.update(validated=False, message=str(exc))
                with contextlib.suppress(MusicAssistantError):
                    result["check"] = self._probe(self.api())
        result["session"] = self.login.summary()
        return result

    def account_info(self) -> dict[str, Any]:
        self._require_auth()
        try:
            try:
                info = self.api().get_account_info()
            except (requests.RequestException, MusicAssistantError):
                raise
            except Exception:  # signed-out responses lack the account header
                if self._injected is not None or not self.login.refresh(force=True):
                    raise
                info = self.api().get_account_info()
        except MusicAssistantError:
            raise
        except requests.RequestException as exc:
            raise MusicAssistantError("YouTube Music could not be reached.") from exc
        except Exception as exc:
            raise self._expired() from exc
        self._session_verified = True
        return {"result": {k: info[k] for k in ("accountName", "channelHandle") if info.get(k)}}

    def channels(self) -> list[Channel]:
        self._require_auth()
        api, authuser = self.api(), self.selection().authuser
        return self._run("list_accounts", lambda: fetch_channels(api, authuser))

    def list_accounts(self) -> dict[str, Any]:
        active = self.selection()
        channels = self.channels()
        return {
            "accounts": [c.public(number, active) for number, c in enumerate(channels, 1)],
            "count": len(channels),
        }

    def switch_account(self, account: str) -> dict[str, Any]:
        if self.settings.user_id:
            raise MusicAssistantError(
                "The channel is fixed by YTM_ASSISTANT_USER_ID. Remove that setting to switch."
            )
        channel = find_channel(self.channels(), account)
        self.select(channel, self._headers())
        result: dict[str, Any] = {
            "switched_to": channel.name,
            "handle": channel.handle,
            "type": "brand" if channel.is_brand else "personal",
        }
        if not channel.has_channel:
            result["note"] = (
                "This account has no YouTube channel yet. Reading works, but likes and "
                "playlists may fail until one is created on youtube.com."
            )
        return result

    def select(self, channel: Channel, headers: dict[str, str]) -> None:
        """Prove that requests really act as this channel, then make it the active one."""
        api = self.build_api(headers, channel.selection())
        try:
            info = api.get_account_info()
        except requests.RequestException as exc:
            raise MusicAssistantError(
                "YouTube Music could not be reached. Nothing changed."
            ) from exc
        except Exception as exc:
            raise MusicAssistantError(
                f"YouTube Music did not accept {channel.name}. Nothing changed."
            ) from exc
        if channel.handle and info.get("channelHandle"):
            same = info["channelHandle"] == channel.handle
        else:
            same = info.get("accountName") == channel.name
        if not same:
            raise MusicAssistantError("YouTube Music opened a different channel. Nothing changed.")
        write_private_json(self.settings.selection_file, asdict(channel.selection()))

    # -- catalogue ------------------------------------------------------------
    def search(
        self,
        query: str,
        *,
        filter: SearchFilter | None = "songs",
        limit: int = 20,
        scope: SearchScope | None = None,
        exact_spelling: bool = False,
    ) -> dict[str, Any]:
        if not query.strip():
            raise MusicAssistantError("The search query is empty.")
        limit = clamp(limit, 1, 100)
        options: dict[str, Any] = {}
        if scope:
            self._require_auth()
            options["scope"] = scope
            if scope == "uploads":  # upload search does not support filters
                filter = None
            elif filter not in {None, "songs", "albums", "artists", "playlists"}:
                raise MusicAssistantError(
                    "Library search supports the filters songs, albums, artists and playlists."
                )
        if exact_spelling:
            options["ignore_spelling"] = True
        result = self._call("search", query, filter=filter, limit=limit + 1, **options)
        return {"query": query, "filter": filter, **page(result, limit=limit)}

    def search_suggestions(self, query: str) -> dict[str, Any]:
        return {"query": query, "suggestions": prune(self._call("get_search_suggestions", query))}

    def resolve_link(self, url: str) -> dict[str, Any]:
        return ids.parse_link(url)

    def get_song(self, video_id: str) -> dict[str, Any]:
        song = self._call("get_song", ids.video_id(video_id))
        details = dict(song.get("videoDetails") or {})
        playable = song.get("playabilityStatus") or {}
        if not details:
            raise MusicAssistantError(
                "That song is not available"
                + (f": {playable['reason']}" if playable.get("reason") else ".")
            )
        # Never include streamingData: its links are signed and contain the user's IP address.
        keep = ("videoId", "title", "author", "channelId", "lengthSeconds", "viewCount",
                "musicVideoType", "isLiveContent", "thumbnail")  # fmt: skip
        result = {key: details.get(key) for key in keep}
        micro = (song.get("microformat") or {}).get("microformatDataRenderer") or {}
        result.update(
            playable=playable.get("status") == "OK",
            published=micro.get("publishDate"),
            tags=(micro.get("tags") or [])[:20],
        )
        return {"result": prune(result)}

    def _album_browse_id(self, album: str) -> str:
        album = ids.album_id(album)
        if album.startswith("OLAK5uy"):
            found = self._call("get_album_browse_id", album)
            if not found:
                raise MusicAssistantError("That album could not be found.")
            return str(found)
        return album

    def get_album(self, browse_id: str) -> dict[str, Any]:
        album = dict(self._call("get_album", self._album_browse_id(browse_id)))
        for key in ("other_versions", "related_recommendations"):
            album[key] = (album.get(key) or [])[:5]
        return {"result": prune(album)}

    def get_artist(self, channel_id: str) -> dict[str, Any]:
        artist = self._call("get_artist", ids.channel_id(channel_id))
        return {"result": cap_sections(prune(artist), 10)}

    def artist_releases(
        self,
        channel_id: str,
        *,
        kind: ReleaseKind = "albums",
        limit: int = 50,
        order: ReleaseOrder | None = None,
    ) -> dict[str, Any]:
        limit = clamp(limit, 1, 500)
        section = self._call("get_artist", ids.channel_id(channel_id)).get(kind) or {}
        releases = section.get("results") or []
        if section.get("params") and section.get("browseId"):
            releases = self._call(
                "get_artist_albums",
                section["browseId"],
                section["params"],
                limit=limit + 1,
                order=order,
            )
        return page(releases, limit=limit)

    def _tracks_page(self, playlist: Any, limit: int, offset: int) -> dict[str, Any]:
        playlist = dict(playlist)
        tracks = playlist.pop("tracks", None) or []
        for key in ("related", "suggestions"):
            playlist.pop(key, None)
        paged = page(tracks, limit=limit, offset=offset)
        return {
            "result": {
                **prune(playlist),
                "tracks": paged["items"],
                "track_count_returned": paged["count"],
                "offset": offset,
                "has_more": paged["has_more"],
            }
        }

    def get_playlist(
        self, playlist_id: str, *, limit: int = 100, offset: int = 0
    ) -> dict[str, Any]:
        limit, offset = clamp(limit, 1, 500), clamp(offset, 0, MAX_ITEMS)
        playlist_id = ids.playlist_id(playlist_id)
        result = self._call("get_playlist", playlist_id, limit=offset + limit + 1)
        shaped = self._tracks_page(result, limit, offset)
        shaped["result"].setdefault("id", playlist_id)
        shaped["result"]["url"] = music_url({"playlistId": playlist_id})
        return shaped

    def _watch(self, *, limit: int = 25, **kwargs: Any) -> dict[str, Any]:
        result = dict(self._call("get_watch_playlist", limit=limit, **kwargs))
        result["tracks"] = (result.get("tracks") or [])[:limit]
        return result

    def get_watch_playlist(
        self,
        *,
        video_id: str | None = None,
        playlist_id: str | None = None,
        limit: int = 25,
        radio: bool = False,
        shuffle: bool = False,
    ) -> dict[str, Any]:
        if not video_id and not playlist_id:
            raise MusicAssistantError("Provide video_id or playlist_id.")
        result = self._watch(
            videoId=ids.video_id(video_id) if video_id else None,
            playlistId=ids.playlist_id(playlist_id) if playlist_id else None,
            limit=clamp(limit, 1, 100),
            radio=radio,
            shuffle=shuffle,
        )
        return {"result": prune(result)}

    def _song_tab(self, identifier: str, tab: str, prefix: str) -> str:
        """Lyrics and related pages have their own IDs; accept the song ID as well."""
        if identifier.startswith(prefix):
            return identifier
        found = self._watch(videoId=ids.video_id(identifier), limit=1).get(tab)
        if not found:
            raise MusicAssistantError(f"YouTube Music has no {tab} for this song.")
        return str(found)

    def get_lyrics(self, browse_id: str, *, timestamps: bool = False) -> dict[str, Any]:
        lyrics = self._call(
            "get_lyrics", self._song_tab(browse_id, "lyrics", "MPLY"), timestamps=timestamps
        )
        if not lyrics:
            raise MusicAssistantError("YouTube Music has no lyrics for this song.")
        return {"result": prune(lyrics)}

    def get_song_related(self, browse_id: str) -> dict[str, Any]:
        related = self._call("get_song_related", self._song_tab(browse_id, "related", "MPTR"))
        return {"result": cap_sections(prune(related), 10)}

    def get_song_credits(self, video_id: str) -> dict[str, Any]:
        if not video_id.startswith("MPTC"):  # tracks also carry this as creditsBrowseId
            video_id = f"MPTC{ids.video_id(video_id)}"
        try:
            credits = self._call("get_song_credits", video_id)
        except MusicAssistantError:
            # Credits belong to the song; a music video only knows them via its audio version.
            watch = self._watch(videoId=video_id.removeprefix("MPTC"), limit=1)
            other = (next(iter(watch["tracks"]), {}).get("counterpart") or {}).get("videoId")
            if not other:
                raise MusicAssistantError("YouTube Music has no credits for this song.") from None
            credits = self._call("get_song_credits", f"MPTC{other}")
        return {"result": prune(credits)}

    def get_user(self, channel_id: str) -> dict[str, Any]:
        user = self._call("get_user", ids.channel_id(channel_id))
        return {"result": cap_sections(prune(user), 25)}

    def home(self, *, limit: int = 3) -> dict[str, Any]:
        limit = clamp(limit, 1, 20)
        rows = (self._call("get_home", limit=limit) or [])[:limit]
        return {"result": [cap_sections(row, 10) for row in prune(rows)]}

    def explore(self) -> dict[str, Any]:
        result = dict(self._call("get_explore"))
        result.pop("moods_and_genres", None)  # ytm_mood_categories has the full list
        return {"result": cap_sections(prune(result), 10)}

    def charts(self, *, country: str = "ZZ") -> dict[str, Any]:
        country = country.strip().upper()
        if len(country) != 2:
            raise MusicAssistantError("Use a two-letter country code such as US, or ZZ for global.")
        for _ in range(2):  # YouTube sometimes leaves the charts out of a response
            result = dict(self._call("get_charts", country=country))
            result.pop("countries", None)
            if result:
                break
        else:
            raise MusicAssistantError(f"YouTube Music returned no charts for {country}. Try again.")
        return {"country": country, "result": cap_sections(prune(result), 20)}

    def mood_categories(self) -> dict[str, Any]:
        sections = self._call("get_mood_categories") or {}
        return {
            "result": {
                title: [{"title": c.get("title"), "id": c.get("params")} for c in categories]
                for title, categories in sections.items()
            }
        }

    def mood_playlists(self, category: str, *, limit: int = 25) -> dict[str, Any]:
        """Accept a category's ID or simply its title."""
        titles: list[str] = []
        for categories in (self._call("get_mood_categories") or {}).values():
            for entry in categories:
                titles.append(str(entry.get("title")))
                if category.strip().casefold() in {
                    titles[-1].casefold(),
                    str(entry.get("params")).casefold(),
                }:
                    found = self._call("get_mood_playlists", entry["params"])
                    limit = clamp(limit, 1, 100)
                    return {"category": titles[-1], **page(found, limit=limit)}
        raise MusicAssistantError(f"No such mood or genre. Available: {', '.join(titles)}")

    # -- podcasts -------------------------------------------------------------
    def get_podcast(self, podcast_id: str, *, limit: int = 50) -> dict[str, Any]:
        podcast_id = ids.playlist_id(podcast_id)
        limit = clamp(limit, 1, 500)
        podcast = dict(self._call("get_podcast", podcast_id, limit=limit))
        podcast["episodes"] = (podcast.get("episodes") or [])[:limit]
        return {"result": prune(podcast)}

    def get_episode(self, video_id: str) -> dict[str, Any]:
        return {"result": prune(self._call("get_episode", ids.video_id(video_id)))}

    def get_podcast_channel(self, channel_id: str) -> dict[str, Any]:
        channel = self._call("get_channel", ids.channel_id(channel_id))
        return {"result": cap_sections(prune(channel), 25)}

    def library_podcasts(self, *, limit: int = 25, offset: int = 0) -> dict[str, Any]:
        return self._library("get_library_podcasts", limit, offset)

    def saved_episodes(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        limit, offset = clamp(limit, 1, 500), clamp(offset, 0, MAX_ITEMS)
        result = self._call("get_saved_episodes", limit=offset + limit + 1, auth=True)
        return self._tracks_page(result, limit, offset)

    # -- library --------------------------------------------------------------
    def _library(self, method: str, limit: int, offset: int, **options: Any) -> dict[str, Any]:
        limit, offset = clamp(limit, 1, 500), clamp(offset, 0, MAX_ITEMS)
        options = {key: value for key, value in options.items() if value is not None}
        result = self._call(method, limit=offset + limit + 1, auth=True, **options)
        return page(result, limit=limit, offset=offset)

    def library_playlists(self, *, limit: int = 25, offset: int = 0) -> dict[str, Any]:
        return self._library("get_library_playlists", limit, offset)

    def library_songs(
        self, *, limit: int = 25, offset: int = 0, order: LibraryOrder | None = None
    ) -> dict[str, Any]:
        return self._library("get_library_songs", limit, offset, order=order)

    def library_albums(
        self, *, limit: int = 25, offset: int = 0, order: LibraryOrder | None = None
    ) -> dict[str, Any]:
        return self._library("get_library_albums", limit, offset, order=order)

    def library_artists(
        self, *, limit: int = 25, offset: int = 0, order: LibraryOrder | None = None
    ) -> dict[str, Any]:
        return self._library("get_library_artists", limit, offset, order=order)

    def library_subscriptions(
        self, *, limit: int = 25, offset: int = 0, order: LibraryOrder | None = None
    ) -> dict[str, Any]:
        return self._library("get_library_subscriptions", limit, offset, order=order)

    def liked_songs(self, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        limit, offset = clamp(limit, 1, 500), clamp(offset, 0, MAX_ITEMS)
        result = self._call("get_liked_songs", limit=offset + limit + 1, auth=True)
        return self._tracks_page(result, limit, offset)

    def history(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        result = self._call("get_history", auth=True)
        return page(result, limit=clamp(limit, 1, 200), offset=clamp(offset, 0, MAX_ITEMS))

    def rate_song(self, video_id: str, rating: Rating) -> dict[str, Any]:
        video_id = ids.video_id(video_id)
        self._write("rate_song", video_id, RATINGS[rating])
        return {"video_id": video_id, "rating": rating}

    def _library_tokens(self, video_id: str) -> tuple[dict[str, Any], dict[str, str]]:
        """Find the song's add/remove tokens. Only some pages carry them."""
        track = next(iter(self._watch(videoId=video_id, limit=1)["tracks"]), {})
        if track.get("feedbackTokens"):
            return track, track["feedbackTokens"]
        names = " ".join(a.get("name") or "" for a in track.get("artists") or [])
        query = f"{track.get('title') or ''} {names}".strip()
        for hit in self._call("search", query, filter="songs", limit=20) if query else []:
            if hit.get("videoId") == video_id and hit.get("feedbackTokens"):
                return hit, hit["feedbackTokens"]
        raise MusicAssistantError(
            "YouTube Music does not offer to save this one. Music videos cannot be saved to "
            "the library; like it, or search for the song version."
        )

    def save_song(self, video_id: str, *, saved: bool = True) -> dict[str, Any]:
        self._require_auth()
        video_id = ids.video_id(video_id)
        track, tokens = self._library_tokens(video_id)
        result = {"video_id": video_id, "title": track.get("title"), "saved": saved}
        if track.get("inLibrary") is saved:
            return {**result, "changed": False}
        token = tokens.get("add" if saved else "remove")
        if not token:
            raise MusicAssistantError("YouTube Music did not offer this change for the song.")
        self._feedback([token])
        return {**result, "changed": True}

    def _feedback(self, tokens: list[str], method: str = "edit_song_library_status") -> None:
        response = self._write(method, tokens)
        replies = response.get("feedbackResponses") if isinstance(response, dict) else None
        if not replies or not all(reply.get("isProcessed") for reply in replies):
            raise MusicAssistantError("YouTube Music did not apply the change.")

    def save_collection(self, playlist_id: str, *, saved: bool = True) -> dict[str, Any]:
        if playlist_id.strip().startswith("MPREb") or "/browse/MPREb" in playlist_id:
            album = self._call("get_album", self._album_browse_id(playlist_id))
            playlist_id = str(album.get("audioPlaylistId") or "")
        playlist_id = ids.playlist_id(playlist_id)
        self._write("rate_playlist", playlist_id, RATINGS["like" if saved else "none"])
        return {"playlist_id": playlist_id, "saved": saved}

    def follow_artist(self, channel_id: str, *, following: bool = True) -> dict[str, Any]:
        channel_id = ids.channel_id(channel_id).removeprefix("MPLA")
        if following:
            self._write("subscribe_artist", channel_id)
        else:
            self._write("unsubscribe_artists", [channel_id])
        return {"channel_id": channel_id, "following": following}

    def add_to_history(self, video_id: str) -> dict[str, Any]:
        video_id = ids.video_id(video_id)
        song = self._call("get_song", video_id, auth=True)
        response = self._write("add_history_item", song)
        if getattr(response, "status_code", 204) != 204:
            raise MusicAssistantError("YouTube Music did not record the play.")
        return {"video_id": video_id, "added": True}

    def remove_from_history(self, video_ids: list[str]) -> dict[str, Any]:
        self._require_auth()
        if self.selection().page_id:
            raise MusicAssistantError(
                "YouTube Music does not let brand channels remove history through this API."
            )
        wanted = {ids.video_id(value) for value in video_ids}
        history = self._call("get_history", auth=True) or []
        hits = [i for i in history if i.get("videoId") in wanted and i.get("feedbackToken")]
        if not hits:
            raise MusicAssistantError("None of these songs are in the recent history.")
        self._feedback([item["feedbackToken"] for item in hits], "remove_history_items")
        return {"removed": [{"video_id": i["videoId"], "title": i.get("title")} for i in hits]}

    def taste_profile(self, *, query: str = "", limit: int = 200) -> dict[str, Any]:
        names = list(self._call("get_tasteprofile", auth=True) or {})
        hits = [name for name in names if query.strip().casefold() in name.casefold()]
        return {"artists": hits[: clamp(limit, 1, 500)], "total": len(hits)}

    def set_taste_profile(self, artists: list[str]) -> dict[str, Any]:
        profile = self._call("get_tasteprofile", auth=True) or {}
        names = {name.casefold(): name for name in profile}
        missing = [artist for artist in artists if artist.casefold() not in names]
        if missing or not artists:
            raise MusicAssistantError(
                f"Not offered by YouTube Music: {', '.join(missing) or '(empty list)'}. "
                "Use names from ytm_taste_profile."
            )
        selected = [names[artist.casefold()] for artist in artists]
        self._write("set_tasteprofile", selected, profile)
        return {"selected": selected}

    # -- playlists ------------------------------------------------------------
    @staticmethod
    def _editable(playlist_id: str) -> str:
        playlist_id = ids.playlist_id(playlist_id)
        if playlist_id == "LM":
            raise MusicAssistantError("Liked Music is changed by rating songs: use ytm_rate_song.")
        if playlist_id.startswith(("OLAK5uy", "RD", "SE")):
            raise MusicAssistantError("Albums, mixes and automatic playlists cannot be edited.")
        return playlist_id

    @staticmethod
    def _video_ids(values: list[str]) -> list[str]:
        return list(dict.fromkeys(ids.video_id(value) for value in values))

    def create_playlist(
        self,
        title: str,
        *,
        description: str = "",
        privacy: Privacy = "PRIVATE",
        video_ids: list[str] | None = None,
        source_playlist: str | None = None,
    ) -> dict[str, Any]:
        title = title.strip()
        if not title or len(title) > 150 or "<" in title or ">" in title:
            raise MusicAssistantError("Titles need 1 to 150 characters and cannot contain < or >.")
        songs = self._video_ids(video_ids or [])
        first, rest = songs[:MAX_SONGS_PER_EDIT], songs[MAX_SONGS_PER_EDIT:]
        created = self._write(
            "create_playlist",
            title,
            description,
            privacy_status=privacy,
            video_ids=first or None,
            source_playlist=ids.playlist_id(source_playlist) if source_playlist else None,
        )
        if not isinstance(created, str):
            raise MusicAssistantError("YouTube Music did not create the playlist.")
        result = {
            "playlist_id": created,
            "title": title,
            "privacy": privacy,
            "songs_added": len(first),
            "url": music_url({"playlistId": created}),
        }
        try:
            for start in range(0, len(rest), MAX_SONGS_PER_EDIT):
                chunk = rest[start : start + MAX_SONGS_PER_EDIT]
                self._write("add_playlist_items", created, chunk, duplicates=True)
                result["songs_added"] += len(chunk)
        except MusicAssistantError as exc:  # the playlist exists: report it, do not hide it
            result["warning"] = f"Only {result['songs_added']} of {len(songs)} songs added. {exc}"
        return result

    def edit_playlist(
        self,
        playlist_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        privacy: Privacy | None = None,
        sort_order: SortOrder | None = None,
        add_to_top: bool | None = None,
        collaboration: bool | None = None,
    ) -> dict[str, Any]:
        playlist_id = self._editable(playlist_id)
        changes = {
            "title": title,
            "description": description,
            "privacyStatus": privacy,
            "sortOrder": PlaylistSortOrder[sort_order] if sort_order else None,
            "addToTop": add_to_top,
            "collaboration": collaboration,
        }
        changes = {key: value for key, value in changes.items() if value is not None}
        if not changes:
            raise MusicAssistantError("Nothing to change was given.")
        if changes.get("title") == "":
            raise MusicAssistantError("A playlist needs a title.")
        if changes.get("description") == "":
            changes["description"] = " "  # an empty string would be ignored upstream
        response = self._write("edit_playlist", playlist_id, **changes)
        result = {"playlist_id": playlist_id, "changed": sorted(changes)}
        if isinstance(response, dict) and response.get("joinCollaborationToken"):
            token = response["joinCollaborationToken"]
            result["invite_url"] = f"{music_url({'playlistId': playlist_id})}&jct={token}"
        return result

    def add_to_playlist(
        self, playlist_id: str, video_ids: list[str], *, allow_duplicates: bool = False
    ) -> dict[str, Any]:
        self._require_auth()
        playlist_id = self._editable(playlist_id)
        songs = self._video_ids(video_ids)
        if not songs:
            raise MusicAssistantError("No songs were given.")
        skipped: list[str] = []
        if not allow_duplicates:
            tracks = self._call("get_playlist", playlist_id, limit=MAX_ITEMS).get("tracks") or []
            present = {track.get("videoId") for track in tracks}
            skipped = [song for song in songs if song in present]
            songs = [song for song in songs if song not in present]
        added = 0
        try:
            for start in range(0, len(songs), MAX_SONGS_PER_EDIT):
                chunk = songs[start : start + MAX_SONGS_PER_EDIT]
                self._write("add_playlist_items", playlist_id, chunk, duplicates=True)
                added += len(chunk)
        except MusicAssistantError as exc:
            if not added:
                raise
            raise MusicAssistantError(
                f"Only {added} of {len(songs)} songs were added. {exc}"
            ) from exc
        return {"playlist_id": playlist_id, "added": songs, "already_present": skipped}

    def _own_tracks(self, playlist_id: str) -> list[dict[str, Any]]:
        playlist = self._call("get_playlist", playlist_id, limit=MAX_ITEMS, auth=True)
        tracks = [t for t in playlist.get("tracks") or [] if t.get("setVideoId")]
        if not tracks:
            raise MusicAssistantError(
                "This playlist is empty, or it belongs to another channel. "
                "Check the active channel with ytm_list_accounts."
            )
        return tracks

    def remove_from_playlist(
        self,
        playlist_id: str,
        *,
        video_ids: list[str] | None = None,
        set_video_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        self._require_auth()
        playlist_id = self._editable(playlist_id)
        songs, entries = set(self._video_ids(video_ids or [])), set(set_video_ids or [])
        if not songs and not entries:
            raise MusicAssistantError("Give video_ids or set_video_ids to remove.")
        hits = [
            track
            for track in self._own_tracks(playlist_id)
            if track.get("videoId") in songs or track["setVideoId"] in entries
        ]
        if not hits:
            raise MusicAssistantError("None of these songs are in the playlist.")
        removed: list[dict[str, Any]] = []
        for start in range(0, len(hits), MAX_SONGS_PER_EDIT):
            chunk = hits[start : start + MAX_SONGS_PER_EDIT]
            self._write("remove_playlist_items", playlist_id, chunk)
            removed += [{"video_id": t.get("videoId"), "title": t.get("title")} for t in chunk]
        return {"playlist_id": playlist_id, "removed": removed}

    def move_in_playlist(
        self, playlist_id: str, position: int, new_position: int
    ) -> dict[str, Any]:
        self._require_auth()
        playlist_id = self._editable(playlist_id)
        tracks = self._own_tracks(playlist_id)
        if not (1 <= position <= len(tracks) and 1 <= new_position <= len(tracks)):
            raise MusicAssistantError(f"Positions go from 1 to {len(tracks)}.")
        moved = tracks.pop(position - 1)
        result = {"title": moved.get("title"), "from": position, "to": new_position}
        if position == new_position:
            return result
        entry = moved["setVideoId"]
        # The API can only say "before this entry"; without one, the entry goes to the end.
        successor = tracks[new_position - 1]["setVideoId"] if new_position <= len(tracks) else None
        self._write(
            "edit_playlist", playlist_id, moveItem=(entry, successor) if successor else entry
        )
        return result

    def delete_playlist(self, playlist_id: str, *, confirm: bool = False) -> dict[str, Any]:
        self._require_auth()
        playlist_id = self._editable(playlist_id)
        playlist = self._call("get_playlist", playlist_id, limit=1, auth=True)
        summary = {
            "playlist_id": playlist_id,
            "title": playlist.get("title"),
            "songs": playlist.get("trackCount"),
        }
        if playlist.get("owned") is False:
            raise MusicAssistantError(
                f"'{summary['title']}' belongs to someone else or to another of your channels. "
                "To remove it from the library use ytm_save_collection with saved=false."
            )
        if not confirm:
            return {
                **summary,
                "deleted": False,
                "next_step": "This cannot be undone. Ask the user, then call again with "
                "confirm=true.",
            }
        self._write("delete_playlist", playlist_id)
        return {**summary, "deleted": True}

    def join_playlist(self, invite_url: str) -> dict[str, Any]:
        from urllib.parse import parse_qs, urlparse

        playlist_id = ids.playlist_id(invite_url)
        token = parse_qs(urlparse(invite_url.strip()).query).get("jct", [""])[0]
        if not token:
            raise MusicAssistantError(
                "That is not a collaboration invite link (it has no jct part)."
            )
        self._write("join_collaborative_playlist", playlist_id, token)
        return {"playlist_id": playlist_id, "joined": True}

    # -- uploads --------------------------------------------------------------
    def library_uploads(
        self,
        *,
        kind: UploadKind = "songs",
        limit: int = 25,
        offset: int = 0,
        order: LibraryOrder | None = None,
    ) -> dict[str, Any]:
        return self._library(f"get_library_upload_{kind}", limit, offset, order=order)

    def upload_song(self, file_path: str) -> dict[str, Any]:
        self._require_auth()
        if self.selection().page_id:
            raise MusicAssistantError(
                "YouTube Music uploads belong to personal accounts, not brand channels. "
                "Switch to the personal account first."
            )
        path = Path(file_path).expanduser()
        if path.suffix.lower() not in {".mp3", ".m4a", ".wma", ".flac", ".ogg"}:
            raise MusicAssistantError("Only mp3, m4a, wma, flac and ogg files can be uploaded.")
        if not path.is_file():
            raise MusicAssistantError("That file does not exist.")
        response = self._write("upload_song", str(path))
        if "SUCCEEDED" not in str(getattr(response, "value", response)):
            code = getattr(response, "status_code", None)
            raise MusicAssistantError(
                "This file was uploaded before."
                if code == 409
                else f"YouTube Music refused the upload (HTTP {code})."
            )
        return {"uploaded": path.name, "note": "It can take a few minutes to show up."}

    def delete_upload(self, entity_id: str, *, confirm: bool = False) -> dict[str, Any]:
        self._require_auth()
        if not confirm:
            return {
                "entity_id": entity_id,
                "deleted": False,
                "next_step": "This cannot be undone. Ask the user, then call again with "
                "confirm=true.",
            }
        self._write("delete_upload_entity", entity_id)
        return {"entity_id": entity_id, "deleted": True}

    # -- local playback -------------------------------------------------------
    def _player(self, action: str, **args: Any) -> dict[str, Any]:
        from youtube_music_assistant.player import player_command

        result = player_command(self.settings, action, **args)
        queue, position = result.pop("queue", None) or [], result.get("queue_position") or 0
        result["queue_length"] = len(queue)
        result["up_next"] = [
            {"position": number, **track}
            for number, track in enumerate(queue[position : position + 5], position + 1)
        ]
        return {"result": result}

    @staticmethod
    def _queue_tracks(tracks: Any) -> list[dict[str, Any]]:
        queue = []
        for track in tracks or []:
            if not track.get("videoId") or track.get("isAvailable") is False:
                continue
            album = track.get("album")
            entry = {
                "videoId": track["videoId"],
                "title": track.get("title"),
                "artists": [{"name": a.get("name")} for a in track.get("artists") or []],
                "album": album.get("name") if isinstance(album, dict) else album,
                "duration": track.get("duration") or track.get("length"),
            }
            queue.append({key: value for key, value in entry.items() if value})
        return queue

    def _playable(self) -> None:
        """Fail before doing any network work when this computer cannot play."""
        from youtube_music_assistant.player import supported

        if problem := supported():
            raise PlayerError(problem)

    def play_song(self, video_id: str, *, queue_limit: int = 25) -> dict[str, Any]:
        self._playable()
        video_id = ids.video_id(video_id)
        queue_limit = clamp(queue_limit, 1, 100)
        try:
            tracks = self._queue_tracks(self._watch(videoId=video_id, limit=queue_limit)["tracks"])
        except MusicAssistantError:
            tracks = []  # the song itself may still play
        if not tracks or tracks[0]["videoId"] != video_id:
            tracks = [{"videoId": video_id}, *(t for t in tracks if t["videoId"] != video_id)]
        return self._player("play_queue", tracks=tracks[:queue_limit], start=True)

    def play_query(self, query: str, *, queue_limit: int = 25) -> dict[str, Any]:
        self._playable()
        hits = self._call("search", query, filter="songs", limit=5) or []
        hit = next((h for h in hits if h.get("videoId")), None)
        if not hit:
            raise MusicAssistantError(f"No song found for: {query}")
        return self.play_song(str(hit["videoId"]), queue_limit=queue_limit)

    def _collection_tracks(self, identifier: str, limit: int) -> list[dict[str, Any]]:
        if "MPREb" in identifier or "OLAK5uy" in identifier:
            tracks = self._call("get_album", self._album_browse_id(identifier)).get("tracks")
        else:
            playlist_id = ids.playlist_id(identifier)
            if playlist_id.startswith("RD"):  # mixes and radios only exist as a watch queue
                tracks = self._watch(playlistId=playlist_id, limit=min(limit, 100))["tracks"]
            else:
                tracks = self._call("get_playlist", playlist_id, limit=limit).get("tracks")
        queue = self._queue_tracks(tracks)[:limit]
        if not queue:
            raise MusicAssistantError("There are no playable tracks in it.")
        return queue

    def play_playlist(
        self, playlist_id: str, *, limit: int = 100, shuffle: bool = False
    ) -> dict[str, Any]:
        self._playable()
        tracks = self._collection_tracks(playlist_id, clamp(limit, 1, 500))
        return self._player(
            "play_queue", tracks=tracks, shuffle=shuffle, skip_failures=True, start=True
        )

    def play_radio(self, video_id: str, *, limit: int = 50) -> dict[str, Any]:
        self._playable()
        limit = clamp(limit, 1, 100)
        watch = self._watch(videoId=ids.video_id(video_id), radio=True, limit=limit)
        tracks = self._queue_tracks(watch["tracks"])
        return self._player("play_queue", tracks=tracks, skip_failures=True, start=True)

    def queue_add(
        self,
        *,
        video_ids: list[str] | None = None,
        playlist_id: str | None = None,
        play_next: bool = False,
    ) -> dict[str, Any]:
        self._playable()
        tracks: list[dict[str, Any]] = []
        for video_id in self._video_ids(video_ids or [])[:50]:
            found = self._queue_tracks(self._watch(videoId=video_id, limit=1)["tracks"])
            same = [track for track in found if track["videoId"] == video_id]
            tracks += same or [{"videoId": video_id}]
        if playlist_id:
            tracks += self._collection_tracks(playlist_id, 500)
        if not tracks:
            raise MusicAssistantError("Give video_ids, a playlist_id or an album ID.")
        where = "next" if play_next else "end"
        return self._player("add", tracks=tracks, position=where, start=True)

    def queue(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        from youtube_music_assistant.player import player_command

        status = player_command(self.settings, "now_playing")
        current = status.get("queue_position") or 0
        items = [
            {"position": number, "current": number == current, **track}
            for number, track in enumerate(status.get("queue") or [], 1)
        ]
        limit, offset = clamp(limit, 1, 200), clamp(offset, 0, MAX_ITEMS)
        return {
            "state": status["state"],
            "items": items[offset : offset + limit],
            "total": len(items),
            "has_more": len(items) > offset + limit,
        }

    def player(self, action: str, **args: Any) -> dict[str, Any]:
        return self._player(action, **args)


def client_for_headers(settings: Settings, headers: dict[str, str]) -> tuple[YtMusicClient, Any]:
    """A session for headers that are not saved yet, used to check a login first."""
    client = YtMusicClient(replace(settings, user_id=None))
    authuser = headers.get("x-goog-authuser") or "0"
    return client, client.build_api(headers, Selection(authuser=authuser))
