"""Errors whose messages are safe to show to an AI assistant."""


class MusicAssistantError(RuntimeError):
    """Base class. The message is shown to the user as is, so keep it free of secrets."""


class AuthRequiredError(MusicAssistantError):
    """The operation needs a signed-in account and there is none."""


class AuthExpiredError(AuthRequiredError):
    """There is a saved login, but YouTube Music no longer accepts it."""


class PlayerError(MusicAssistantError):
    """Local playback failed."""
