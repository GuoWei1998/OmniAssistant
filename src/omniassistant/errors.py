"""Errors crossing component boundaries carry stable, actionable codes."""


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ModelError(Exception):
    def __init__(
        self, code: str, message: str, *, retryable: bool = False, retry_after_s: float = 0
    ):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.retry_after_s = retry_after_s


class ContextLimitError(Exception):
    """The estimated input and output reserve exceed the configured window."""


class ContextSourceError(ValueError):
    """A required context source could not be read; no tool outcome is in doubt."""

    code = "context_source_unavailable"


class EventLogError(Exception):
    """Execution must stop because its audit trail cannot be written."""


class ExecutionError(ToolError):
    """The execution workspace cannot safely continue this Run."""
