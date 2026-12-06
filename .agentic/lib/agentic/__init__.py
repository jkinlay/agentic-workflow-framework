"""Agentic Workflow: native coordination, evidence and enrolled PR automation."""
VERSION = "1.9.6"
SCHEMA_REVISION = 3


class ValidationError(ValueError):
    """Input cannot satisfy the workflow contract."""

    def __init__(self, *args):
        # Lazy import avoids imposing child-process initialization on importers.
        from .child_process import sanitize_validation_message
        super().__init__(*(sanitize_validation_message(value) for value in args))


class CapabilityUnavailable(ValidationError):
    """The reference distribution does not supply this privileged capability."""
