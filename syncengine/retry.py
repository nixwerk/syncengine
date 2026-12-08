"""Retry policy for transient storage operations."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from .constants import DEFAULT_MAX_RETRIES, DEFAULT_RETRY_DELAY
from .protocols import StorageRateLimitError, StorageTransientError

logger = logging.getLogger(__name__)


class RetryPolicy:
    """Retry transient failures with server-provided or exponential delays."""

    def __init__(
        self,
        max_retries: int = DEFAULT_MAX_RETRIES,
        initial_delay: float = DEFAULT_RETRY_DELAY,
    ) -> None:
        self.max_retries = max_retries
        self.initial_delay = initial_delay

    def run(
        self,
        operation: Callable[[], None],
        *,
        operation_name: str,
        before_attempt: Callable[[], bool],
        on_retry: Callable[[int, int], None],
    ) -> bool:
        retry_delay = self.initial_delay
        for attempt in range(self.max_retries):
            if not before_attempt():
                return False
            try:
                operation()
                return True
            except StorageTransientError as error:
                if attempt == self.max_retries - 1:
                    raise
                retry_after = (
                    error.retry_after
                    if isinstance(error, StorageRateLimitError)
                    else None
                )
                delay = retry_after if retry_after is not None else retry_delay
                logger.debug(
                    "%s failed (attempt %d/%d), retrying in %.1fs: %s",
                    operation_name,
                    attempt + 1,
                    self.max_retries,
                    delay,
                    error,
                )
                on_retry(attempt + 1, self.max_retries)
                time.sleep(delay)
                retry_delay *= 2.0
        return False
