class PipelineError(Exception):
    """Base class for all pipeline errors."""


class ConfigError(PipelineError):
    """Configuration is missing or invalid."""


class StorageError(PipelineError):
    """A storage operation failed."""


class NotFoundError(StorageError):
    """A requested entity does not exist."""


class AssetValidationError(PipelineError):
    """The source-of-truth asset library is invalid."""


class PromptError(PipelineError):
    """A prompt template is missing or cannot be rendered."""


class ProviderError(PipelineError):
    """An external capability call failed (retryable by default)."""


class ProviderConfigError(ProviderError):
    """A provider is misconfigured; retrying will not help."""


class ProviderTimeoutError(ProviderError):
    """A provider call exceeded its timeout."""


class ProviderOutputError(ProviderError):
    """A provider returned output that cannot be parsed into the expected shape."""


class IllegalTransitionError(PipelineError):
    """An illegal stage status transition was attempted or a guard condition failed."""

    def __init__(
        self,
        message: str,
        *,
        current: str | None = None,
        target: str | None = None,
        trigger: str | None = None,
    ) -> None:
        super().__init__(message)
        self.current = current
        self.target = target
        self.trigger = trigger

