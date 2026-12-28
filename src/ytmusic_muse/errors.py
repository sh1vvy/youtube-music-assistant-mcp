"""Errors whose messages are safe to show to an AI assistant."""


class YtMusicMuseError(RuntimeError):
    """Base class. The message is shown to the user as is, so keep it free of secrets."""


class AuthRequiredError(YtMusicMuseError):
    """The operation needs a signed-in account and there is none."""


class AuthExpiredError(AuthRequiredError):
    """There is a saved login, but YouTube Music no longer accepts it."""


class PlayerError(YtMusicMuseError):
    """Local playback failed."""
