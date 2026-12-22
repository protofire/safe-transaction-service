import json
from unittest import TestCase, mock

from requests import HTTPError, Response, Timeout
from web3.exceptions import BadResponseFormat

from ...utils.rpc_errors import RpcErrorKind, UntrustedResponseError, classify_rpc_error
from ..indexers.ethereum_indexer import FindRelevantElementsException
from ..indexers.safe_events_indexer import SafeEventsIndexer

SAFE = "0x5aFE3855358E112B5647B952709E6165e1c1eEEe"


def wrapped(error: Exception) -> FindRelevantElementsException:
    """
    :return: `error` wrapped the way `EventsIndexer._find_elements_using_topics` does
    """
    try:
        try:
            raise error
        except Exception as e:
            raise FindRelevantElementsException(
                "Request error retrieving events"
            ) from e
    except FindRelevantElementsException as e:
        return e


def http_error(status_code: int) -> HTTPError:
    response = Response()
    response.status_code = status_code
    return HTTPError(f"{status_code} Client Error", response=response)


def indexer(
    block_process_limit: int, block_process_limit_max: int, classify: bool = True
) -> SafeEventsIndexer:
    # Only the block limit state is needed, skip connecting to a node
    indexer = SafeEventsIndexer.__new__(SafeEventsIndexer)
    indexer.block_process_limit = block_process_limit
    indexer.block_process_limit_max = block_process_limit_max
    indexer.classify_rpc_errors = classify
    indexer.consecutive_kept_window_errors = 0
    return indexer


class TestClassifyRpcError(TestCase):
    def test_range_too_large(self):
        for message, max_range in (
            (
                "{'code': -32000, 'message': 'requested block range too large: 500000 blocks, limit is 250000'}",
                250_000,
            ),
            (
                "{'code': -32012, 'message': 'query exceeds maxAllowedRange: 30000'}",
                30_000,
            ),
            ("{'code': -32000, 'message': 'maximum blocks distance: 10000'}", 10_000),
            ("{'code': -32000, 'message': 'exceed maximum block range: 5000'}", 5_000),
            (
                "{'code': -32005, 'message': 'eth_getLogs block range too large, range: 138001, max: 100000'}",
                100_000,
            ),
        ):
            with self.subTest(message=message):
                self.assertEqual(
                    classify_rpc_error(wrapped(ValueError(message))),
                    (RpcErrorKind.RANGE_TOO_LARGE, max_range),
                )

    def test_rate_limited(self):
        for error in (
            http_error(429),
            ValueError("{'code': -32016, 'message': 'over rate limit'}"),
            ValueError("{'code': -32005, 'message': 'rate limit exceeded'}"),
            ValueError("429 Client Error: Too Many Requests for url: https://node"),
        ):
            with self.subTest(error=error):
                self.assertEqual(
                    classify_rpc_error(wrapped(error)),
                    (RpcErrorKind.RATE_LIMITED, None),
                )

    def test_transient(self):
        for error in (
            UntrustedResponseError(),
            BadResponseFormat("The response was in an unexpected format"),
            json.JSONDecodeError("Expecting value", "", 0),
        ):
            with self.subTest(error=error):
                self.assertEqual(
                    classify_rpc_error(wrapped(error)), (RpcErrorKind.TRANSIENT, None)
                )

    def test_other(self):
        for error in (
            Timeout("Read timed out"),
            http_error(500),
            ValueError(
                "{'code': -32005, 'message': 'query returned more than 10000 results'}"
            ),
            ValueError(
                "{'code': -32014, 'message': 'too many RPC calls in batch request'}"
            ),
        ):
            with self.subTest(error=error):
                self.assertEqual(
                    classify_rpc_error(wrapped(error)), (RpcErrorKind.OTHER, None)
                )


class TestAdjustBlockLimitAfterError(TestCase):
    def test_range_too_large_uses_node_cap(self):
        error = wrapped(
            ValueError(
                "requested block range too large: 400000 blocks, limit is 250000"
            )
        )
        safe_events_indexer = indexer(400_000, 0)
        safe_events_indexer.adjust_block_limit_after_error(error)
        self.assertEqual(safe_events_indexer.block_process_limit, 250_000)
        self.assertEqual(safe_events_indexer.block_process_limit_max, 250_000)

        # A configured max lower than the node cap is kept
        safe_events_indexer = indexer(400_000, 100_000)
        safe_events_indexer.adjust_block_limit_after_error(error)
        self.assertEqual(safe_events_indexer.block_process_limit, 250_000)
        self.assertEqual(safe_events_indexer.block_process_limit_max, 100_000)

        # Already within the stated cap: halve
        safe_events_indexer = indexer(200_000, 0)
        safe_events_indexer.adjust_block_limit_after_error(error)
        self.assertEqual(safe_events_indexer.block_process_limit, 100_000)

    def test_rate_limited_keeps_limit(self):
        safe_events_indexer = indexer(900, 900)
        safe_events_indexer.adjust_block_limit_after_error(wrapped(http_error(429)))
        self.assertEqual(safe_events_indexer.block_process_limit, 900)
        self.assertEqual(safe_events_indexer.block_process_limit_max, 900)

    def test_untrusted_answer_keeps_limit(self):
        safe_events_indexer = indexer(900, 900)
        safe_events_indexer.adjust_block_limit_after_error(
            wrapped(BadResponseFormat("The response was in an unexpected format"))
        )
        self.assertEqual(safe_events_indexer.block_process_limit, 900)

    def test_kept_window_is_halved_after_too_many_errors(self):
        safe_events_indexer = indexer(1_000, 1_000)
        rate_limited = ValueError("429 Client Error: Too Many Requests")
        for _ in range(SafeEventsIndexer.MAX_KEPT_WINDOW_ERRORS - 1):
            safe_events_indexer.adjust_block_limit_after_error(rate_limited)
        self.assertEqual(safe_events_indexer.block_process_limit, 1_000)
        safe_events_indexer.adjust_block_limit_after_error(rate_limited)
        self.assertEqual(safe_events_indexer.block_process_limit, 500)
        self.assertEqual(safe_events_indexer.consecutive_kept_window_errors, 0)

    def test_other_halves_limit(self):
        safe_events_indexer = indexer(1_000, 0)
        safe_events_indexer.adjust_block_limit_after_error(
            wrapped(Timeout("Read timed out"))
        )
        self.assertEqual(safe_events_indexer.block_process_limit, 500)
        safe_events_indexer = indexer(1, 0)
        safe_events_indexer.adjust_block_limit_after_error(
            wrapped(Timeout("Read timed out"))
        )
        self.assertEqual(safe_events_indexer.block_process_limit, 1)


class TestProcessAddressesErrors(TestCase):
    def indexer_failing_with(
        self, error: Exception, classify: bool
    ) -> SafeEventsIndexer:
        safe_events_indexer = indexer(900, 900, classify=classify)
        safe_events_indexer.confirmations = 0
        safe_events_indexer.get_block_numbers_for_search = mock.Mock(
            return_value=(10, 20)
        )
        safe_events_indexer.find_relevant_elements = mock.Mock(side_effect=error)
        return safe_events_indexer

    def test_classification_disabled_resets_limit(self):
        safe_events_indexer = self.indexer_failing_with(
            wrapped(http_error(429)), classify=False
        )
        with self.assertRaises(FindRelevantElementsException):
            safe_events_indexer.process_addresses({SAFE}, current_block_number=20)
        self.assertEqual(safe_events_indexer.block_process_limit, 1)

    def test_classification_enabled_adjusts_limit(self):
        safe_events_indexer = self.indexer_failing_with(
            wrapped(http_error(429)), classify=True
        )
        with self.assertRaises(FindRelevantElementsException):
            safe_events_indexer.process_addresses({SAFE}, current_block_number=20)
        self.assertEqual(safe_events_indexer.block_process_limit, 900)
        self.assertEqual(safe_events_indexer.consecutive_kept_window_errors, 1)

    def test_bad_response_is_wrapped_only_when_classifying(self):
        bad_response = BadResponseFormat("The response was in an unexpected format")
        for classify, expected_exception in (
            (False, BadResponseFormat),
            (True, FindRelevantElementsException),
        ):
            with self.subTest(classify=classify):
                safe_events_indexer = indexer(900, 900, classify=classify)
                safe_events_indexer._do_node_query = mock.Mock(side_effect=bad_response)
                with self.assertRaises(expected_exception):
                    safe_events_indexer._find_elements_using_topics({SAFE}, 10, 20)
