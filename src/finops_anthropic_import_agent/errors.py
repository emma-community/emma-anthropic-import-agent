"""Exceptions shared by the agent modules."""

from finops_anthropic_import_agent.masking import mask

ANTHROPIC_KEY_REJECTED = "ANTHROPIC_KEY_REJECTED"
ANTHROPIC_PERMISSION_DENIED = "ANTHROPIC_PERMISSION_DENIED"
ANTHROPIC_REQUEST_FAILED = "ANTHROPIC_REQUEST_FAILED"
ANTHROPIC_UNAVAILABLE = "ANTHROPIC_UNAVAILABLE"
ANTHROPIC_RATE_LIMITED = "ANTHROPIC_RATE_LIMITED"
BUCKET_WRITE_FAILED = "BUCKET_WRITE_FAILED"


class ConfigError(Exception):
    """Invalid configuration; the process exits before any request."""

    def __init__(self, message: str) -> None:
        super().__init__(mask(message))


class RunError(Exception):
    """A run failure that is recorded in status/agent.json."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        self.code = code
        self.message = mask(message)
        self.status = status
        super().__init__(self.message)


class BucketError(RunError):
    def __init__(self, message: str) -> None:
        super().__init__(BUCKET_WRITE_FAILED, message)
