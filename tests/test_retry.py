from unittest.mock import Mock, patch

from syncengine.protocols import StorageRateLimitError
from syncengine.retry import RetryPolicy


def test_retry_policy_uses_rate_limit_delay_and_retries() -> None:
    operation = Mock(
        side_effect=[StorageRateLimitError("limited", retry_after=2.5), None]
    )
    before_attempt = Mock(return_value=True)
    on_retry = Mock()
    policy = RetryPolicy(max_retries=3, initial_delay=1.0)

    with patch("syncengine.retry.time.sleep") as sleep:
        succeeded = policy.run(
            operation,
            operation_name="Download",
            before_attempt=before_attempt,
            on_retry=on_retry,
        )

    assert succeeded
    assert operation.call_count == 2
    assert before_attempt.call_count == 2
    on_retry.assert_called_once_with(1, 3)
    sleep.assert_called_once_with(2.5)


def test_retry_policy_does_not_run_after_cancellation() -> None:
    operation = Mock()
    policy = RetryPolicy(max_retries=3, initial_delay=1.0)

    succeeded = policy.run(
        operation,
        operation_name="Download",
        before_attempt=Mock(return_value=False),
        on_retry=Mock(),
    )

    assert not succeeded
    operation.assert_not_called()
