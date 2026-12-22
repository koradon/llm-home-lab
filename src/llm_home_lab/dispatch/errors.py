"""Why a chat found no node to take it."""

DEFAULT_MODEL_LOADING_RETRY_AFTER_S = 5


class ModelNotAvailableError(Exception):
    """No registered host serves the requested model."""


class ModelCapacityExceededError(Exception):
    """A host could serve the model but loading it now would exceed its memory budget."""


class ModelLoadingError(Exception):
    """The requested model is currently loading on the target router node(s)."""

    def __init__(
        self, message: str, retry_after_s: int = DEFAULT_MODEL_LOADING_RETRY_AFTER_S
    ) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s
