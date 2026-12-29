"""Private local configuration and storage."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from platformdirs import user_data_path


@dataclass(frozen=True, slots=True)
class Selection:
    """The Google account and channel requests are made as."""

    authuser: str = "0"
    page_id: str | None = None  # set for brand channels only
    gaia_id: str | None = None  # stable ID, survives account reordering in the browser
    name: str | None = None
    handle: str | None = None


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path
    language: str = "en"
    location: str = ""
    user_id: str | None = None  # explicit override from the environment

    @classmethod
    def from_environment(cls) -> Settings:
        value = os.environ.get("YTM_ASSISTANT_DATA_DIR")
        return cls(
            data_dir=Path(value).expanduser().absolute()
            if value
            else Path(user_data_path("youtube-music-assistant-mcp", appauthor=False)),
            language=os.environ.get("YTM_ASSISTANT_LANGUAGE") or "en",
            location=(os.environ.get("YTM_ASSISTANT_LOCATION") or "").upper(),
            user_id=(os.environ.get("YTM_ASSISTANT_USER_ID") or "").strip() or None,
        )

    @property
    def auth_file(self) -> Path:
        return self.data_dir / "browser.json"

    @property
    def session_file(self) -> Path:
        """Where the login came from and when it was last renewed. Holds no secrets."""
        return self.data_dir / "session.json"

    @property
    def selection_file(self) -> Path:
        return self.data_dir / "account.json"

    @property
    def user_id_file(self) -> Path:
        """Brand channel ID written by 0.1; still read, no longer written."""
        return self.data_dir / "user-id.txt"

    def load_selection(self, default_authuser: str = "0") -> Selection:
        if self.user_id:
            return Selection(authuser=default_authuser, page_id=self.user_id)
        try:
            data = json.loads(self.selection_file.read_text(encoding="utf-8"))
            return Selection(
                authuser=str(data.get("authuser") or "0"),
                page_id=data.get("page_id") or None,
                gaia_id=data.get("gaia_id") or None,
                name=data.get("name"),
                handle=data.get("handle"),
            )
        except (OSError, ValueError, AttributeError):
            pass
        legacy = None
        with contextlib.suppress(OSError):
            legacy = self.user_id_file.read_text(encoding="utf-8").strip() or None
        return Selection(authuser=default_authuser, page_id=legacy)


def ensure_private_directory(path: Path) -> Path:
    existed = path.exists()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not existed:
        path.chmod(0o700)
    return path


def write_private_json(path: Path, data: Any) -> None:
    """Write atomically, and never let the content be readable by other users."""
    ensure_private_directory(path.parent)
    # mkstemp creates the file with mode 0600.
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2, sort_keys=True)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
