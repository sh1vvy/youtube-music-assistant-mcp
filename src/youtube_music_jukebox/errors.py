"""Errors whose messages are safe to show to an AI assistant."""


class JukeboxError(RuntimeError):
    """Base class. The message is shown to the user as is, so keep it free of secrets."""


class AuthRequiredError(JukeboxError):
    """The operation needs a signed-in account and there is none."""


class AuthExpiredError(AuthRequiredError):
    """There is a saved login, but YouTube Music no longer accepts it."""


class PlayerError(JukeboxError):
    """Local playback failed."""
