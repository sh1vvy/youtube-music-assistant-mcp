# Changelog

## 0.2.0

First public release.

### Added
- `setup`, `login`, `accounts`, `switch`, `status`, `logout`, `install` and `doctor` commands.
- Login from an installed browser, copied headers or a cURL command.
- Listing and switching of all Google accounts and brand channels.
- Likes, library saves, following artists, history changes and taste profile.
- Playlists: create, edit, add, remove, reorder, delete and collaborate.
- Podcasts, uploads, discographies, song credits, mood playlists and link reading.
- Playback: albums, radio, seek, shuffle and full queue control.
- Toolsets, read-only mode, paging and an optional HTTP transport.

### Changed
- The project was called `ytmusic-muse` before. `ytmusic-muse-auth` is now
  `youtube-music-assistant-mcp login`.
- Charts default to global, and the country is no longer fixed to India.
- The player reports its real state, skips unavailable tracks and quits when idle.

### Fixed
- Song details no longer contain signed stream links with the user's IP address.
- Logging out removes every copy of the cookies.
- Playlists with more than 200 tracks are no longer cut short.
- No mpv process is left behind when the player stops.
