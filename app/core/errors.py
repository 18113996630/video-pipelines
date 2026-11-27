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
