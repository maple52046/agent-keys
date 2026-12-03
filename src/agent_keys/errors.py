class AgentKeysError(Exception):
    """An error reported to the user without a traceback. Messages must never contain secrets."""

    exit_code = 1


class UsageError(AgentKeysError):
    exit_code = 2


class LockedError(AgentKeysError):
    """The identity is passphrase-protected and cannot be unlocked here (no terminal, or not unlocked)."""

    exit_code = 3


class NotAllowedError(AgentKeysError):
    """The credential is outside AGENT_KEYS_ALLOW."""

    exit_code = 4
