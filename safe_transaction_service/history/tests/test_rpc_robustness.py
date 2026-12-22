"""
Tests for how indexing copes with RPC nodes that reject requests or answer them badly
"""

from types import SimpleNamespace
from unittest import TestCase, mock

from django.conf import settings
from django.test import TestCase as DjangoTestCase
from django.test import override_settings

import eth_abi
import requests
from safe_eth.eth import EthereumClient
from safe_eth.eth.exceptions import EthereumClientConnectionException
from safe_eth.util.util import to_0x_hex_str
from web3 import Web3
from web3.exceptions import BadResponseFormat, Web3RPCError
from web3.providers.base import JSONBaseProvider

from ...utils.ethereum import build_ethereum_client
from ...utils.rpc_errors import (
    RpcErrorKind,
    classify_rpc_error,
    is_batch_rejected,
    is_batch_too_large,
    is_retriable_as_is,
)
from ..indexers import tx_processor
from ..indexers.erc20_events_indexer import Erc20EventsIndexer
from ..indexers.ethereum_indexer import NodeBehindException
from ..indexers.proxy_factory_indexer import ProxyFactoryIndexer
from ..indexers.safe_events_indexer import SafeEventsIndexer
from ..services.index_service import IndexService
from .factories import SafeMasterCopyFactory

BATCH_TOO_LARGE = ValueError("Batch request error: too many RPC calls in batch request")
RESPONSE_TOO_LARGE = ValueError(
    "Batch request error: {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32011, "
    "'message': 'The batch response was too large', 'data': 'Exceeded max limit of 104857600'}}"
)
BAD_GATEWAY = ValueError("Batch request error: b'<html>502 Bad Gateway</html>'")
RATE_LIMITED = ValueError(
    'Batch request error: b\'{"jsonrpc":"2.0","error":{"code":-32005,'
    '"message":"rate limit exceeded"},"id":null}\''
)


def http_error(status_code: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(f"{status_code} Error", response=response)


def empty_body_error() -> EthereumClientConnectionException:
    """
    :return: what `EthereumClient` raises for a batch answered with an empty body
    """
    response = requests.Response()
    response.status_code = 200
    response._content = b""
    client = EthereumClient("http://fake-node.invalid")
    with mock.patch.object(client.http_session, "post", return_value=response):
        try:
            client.get_transactions([bytes(32)])
        except EthereumClientConnectionException as e:
            return e
    raise AssertionError("An empty body must raise")


EMPTY_BODY = empty_body_error()

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SAFE = "0x5aFE3855358E112B5647B952709E6165e1c1eEEe"
OTHER_SAFE = Web3.to_checksum_address("0x" + "5afe" * 10)
OTHER = "0x000000000000000000000000000000000000dEaD"


def topic(address: str) -> str:
    return to_0x_hex_str(eth_abi.encode(["address"], [address]))


def transfer_log(
    block_number: int, log_index: int, topics: list[str], data: str
) -> dict:
    return {
        "address": "0x0000000000000000000000000000000000000Abc",
        "topics": topics,
        "data": data,
        "blockNumber": hex(block_number),
        "blockHash": "0x" + f"{block_number:064x}",
        "transactionHash": "0x" + f"{block_number * 100 + log_index:064x}",
        "transactionIndex": "0x0",
        "logIndex": hex(log_index),
        "removed": False,
    }


VALUE = "0x" + f"{10**18:064x}"
# ERC20 transfer between two Safes: matches both the `from` and the `to` query
SAFE_TO_SAFE = transfer_log(
    8, 3, [TRANSFER_TOPIC, topic(SAFE), topic(OTHER_SAFE)], VALUE
)
# ERC20 transfer from the Safe, ERC20 transfer to the Safe, ERC721 transfer to the Safe
LOGS_FROM = [
    transfer_log(10, 0, [TRANSFER_TOPIC, topic(SAFE), topic(OTHER)], VALUE),
    SAFE_TO_SAFE,
]
LOGS_TO = [
    transfer_log(5, 1, [TRANSFER_TOPIC, topic(OTHER), topic(SAFE)], VALUE),
    SAFE_TO_SAFE,
    transfer_log(
        12, 2, [TRANSFER_TOPIC, topic(OTHER), topic(SAFE), "0x" + "0" * 63 + "7"], "0x"
    ),
]


class FakeNode(JSONBaseProvider):
    """Answers `eth_blockNumber` with `head` and `eth_getLogs` by the `from` or `to` topic"""

    def __init__(self, head: int):
        super().__init__()
        self.head = head
        self.calls: list[str] = []

    def _answer(self, request_id: int, method: str, params) -> dict:
        self.calls.append(method)
        if method == "eth_blockNumber":
            return {"jsonrpc": "2.0", "id": request_id, "result": hex(self.head)}
        if method == "eth_chainId":
            return {"jsonrpc": "2.0", "id": request_id, "result": "0x1"}
        if method == "eth_getLogs":
            topics = params[0]["topics"]
            logs = LOGS_FROM if topics[1] is not None else LOGS_TO
            return {"jsonrpc": "2.0", "id": request_id, "result": logs}
        raise NotImplementedError(method)

    def make_request(self, method, params):
        return self._answer(1, method, params)

    def make_batch_request(self, requests):
        return [
            self._answer(i, method, params)
            for i, (method, params) in enumerate(requests)
        ]


class NoBatchNode(FakeNode):
    """A node rejecting JSON-RPC batches"""

    def make_batch_request(self, requests):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "batch not supported"},
        }


class FailingBatchNode(FakeNode):
    """A node failing every JSON-RPC batch with `error`"""

    def __init__(self, head: int, error: Exception):
        super().__init__(head)
        self.error = error

    def make_batch_request(self, requests):
        raise self.error


def safe_events_indexer(node: FakeNode, check: bool) -> SafeEventsIndexer:
    indexer = SafeEventsIndexer.__new__(SafeEventsIndexer)
    indexer.ethereum_client = SimpleNamespace(slow_w3=Web3(node))
    indexer.get_logs_check_node_head = check
    indexer.consecutive_batch_failures = 0
    return indexer


def index_service(
    batch_size: int = 4, shrink_on_error: bool = True, empty_response_retries: int = 0
) -> IndexService:
    index_service = IndexService.__new__(IndexService)
    index_service.eth_txs_rpc_batch_size = batch_size
    index_service.eth_txs_rpc_batch_shrink_on_error = shrink_on_error
    index_service.eth_empty_response_retries = empty_response_retries
    index_service.eth_empty_response_retry_delay = 0
    return index_service


class TestFetchBatched(TestCase):
    def test_fetch_batched(self):
        fetch = mock.Mock(side_effect=lambda chunk: [item * 10 for item in chunk])
        self.assertEqual(
            index_service(batch_size=2)._fetch_batched([1, 2, 3, 4, 5], fetch),
            [10, 20, 30, 40, 50],
        )
        self.assertEqual(
            [call.args[0] for call in fetch.call_args_list], [[1, 2], [3, 4], [5]]
        )
        self.assertEqual(index_service()._fetch_batched([], fetch), [])

    def test_fetch_batched_invalid_size(self):
        for batch_size in (0, -1):
            with self.subTest(batch_size=batch_size):
                fetch = mock.Mock(return_value=[10, 20])
                self.assertEqual(
                    index_service(batch_size=batch_size)._fetch_batched([1, 2], fetch),
                    [10, 20],
                )
                fetch.assert_called_once_with([1, 2])

    def test_fetch_batched_shrinks_on_error(self):
        service = index_service()
        fetch = mock.Mock(side_effect=[BATCH_TOO_LARGE, [1, 2], [3, 4], [5]])
        self.assertEqual(
            service._fetch_batched([1, 2, 3, 4, 5], fetch), [1, 2, 3, 4, 5]
        )
        self.assertEqual(service.eth_txs_rpc_batch_size, 2)

        # Batches of 1 failing: nothing left to shrink
        fetch = mock.Mock(side_effect=BATCH_TOO_LARGE)
        with self.assertRaises(ValueError):
            service._fetch_batched([1, 2], fetch)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(service.eth_txs_rpc_batch_size, 2)

    def test_fetch_batched_shrinks_only_when_too_large(self):
        for error in (
            BAD_GATEWAY,
            RATE_LIMITED,
            EMPTY_BODY,
            EthereumClientConnectionException(
                "Error querying node: ConnectionResetError()"
            ),
        ):
            with self.subTest(error=error):
                service = index_service()
                fetch = mock.Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    service._fetch_batched([1, 2, 3, 4, 5], fetch)
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(service.eth_txs_rpc_batch_size, 4)

        service = index_service()
        fetch = mock.Mock(side_effect=[RESPONSE_TOO_LARGE, [1, 2], [3, 4], [5]])
        self.assertEqual(
            service._fetch_batched([1, 2, 3, 4, 5], fetch), [1, 2, 3, 4, 5]
        )
        self.assertEqual(service.eth_txs_rpc_batch_size, 2)

    def test_fetch_batched_shrink_disabled(self):
        service = index_service(shrink_on_error=False)
        fetch = mock.Mock(side_effect=BATCH_TOO_LARGE)
        with self.assertRaises(ValueError):
            service._fetch_batched([1, 2, 3, 4, 5], fetch)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(service.eth_txs_rpc_batch_size, 4)

    def test_fetch_batched_retries_untrusted_answers_without_shrinking(self):
        for error in (EMPTY_BODY, RATE_LIMITED):
            with self.subTest(error=error):
                service = index_service(empty_response_retries=3)
                fetch = mock.Mock(side_effect=[error, [1, 2, 3, 4], [5]])
                self.assertEqual(
                    service._fetch_batched([1, 2, 3, 4, 5], fetch), [1, 2, 3, 4, 5]
                )
                self.assertEqual(service.eth_txs_rpc_batch_size, 4)

    def test_fetch_batched_raises_after_retries(self):
        service = index_service(batch_size=2, empty_response_retries=3)
        fetch = mock.Mock(side_effect=[EMPTY_BODY] * 4)
        with self.assertRaises(EthereumClientConnectionException):
            service._fetch_batched([1, 2], fetch)
        self.assertEqual(fetch.call_count, 4)
        self.assertEqual(service.eth_txs_rpc_batch_size, 2)

    def test_retry_delay_is_capped(self):
        service = index_service()
        service.eth_empty_response_retry_delay = 10
        with mock.patch("time.sleep") as sleep_mock:
            for attempt in range(5):
                service._sleep_before_retry(attempt)
        self.assertEqual(
            [call.args[0] for call in sleep_mock.call_args_list],
            [10, 20, IndexService.MAX_RETRY_DELAY, IndexService.MAX_RETRY_DELAY],
        )


class TestFetchMissing(TestCase):
    def test_fetch_missing(self):
        fetch_one = mock.Mock(side_effect=[None, None, {"hash": "0x1"}])
        self.assertEqual(
            index_service(empty_response_retries=3)._fetch_missing(fetch_one, b"1"),
            {"hash": "0x1"},
        )
        self.assertEqual(fetch_one.call_count, 3)

        fetch_one = mock.Mock(return_value=None)
        self.assertIsNone(
            index_service(empty_response_retries=3)._fetch_missing(fetch_one, b"1")
        )
        self.assertEqual(fetch_one.call_count, 3)

    def test_fetch_missing_disabled_retries_once(self):
        fetch_one = mock.Mock(return_value=None)
        self.assertIsNone(index_service()._fetch_missing(fetch_one, b"1"))
        fetch_one.assert_called_once_with(b"1")

    @override_settings(ETH_EMPTY_RESPONSE_RETRIES=-1)
    def test_negative_retries_are_disabled(self):
        with mock.patch.object(tx_processor, "SafeTxProcessorProvider"):
            service = IndexService(EthereumClient(), 0, False, 0, False)
        self.assertEqual(service.eth_empty_response_retries, 0)
        fetch_one = mock.Mock(return_value=None)
        self.assertIsNone(service._fetch_missing(fetch_one, b"1"))
        fetch_one.assert_called_once_with(b"1")


class TestClassification(TestCase):
    def test_untrusted_answers_are_transient(self):
        for error in (
            NodeBehindException(10, 20),
            BadResponseFormat("The response was in an unexpected format"),
            EMPTY_BODY,
        ):
            with self.subTest(error=error):
                self.assertEqual(
                    classify_rpc_error(error), (RpcErrorKind.TRANSIENT, None)
                )
                self.assertTrue(is_retriable_as_is(error))

    def test_request_problems_are_not_retried_as_is(self):
        for error in (
            BATCH_TOO_LARGE,
            ValueError("The batch response was too large"),
        ):
            with self.subTest(error=error):
                self.assertFalse(is_retriable_as_is(error))
        self.assertTrue(
            is_retriable_as_is(ValueError("Batch request error: rate limit exceeded"))
        )

    def test_is_batch_rejected(self):
        def rpc_error(request_id: int | None, code: int, message: str) -> Web3RPCError:
            error = {"code": code, "message": message}
            return Web3RPCError(
                repr(error),
                rpc_response={"jsonrpc": "2.0", "id": request_id, "error": error},
            )

        for error in (
            rpc_error(None, -32600, "batch not supported"),
            http_error(400),
            http_error(405),
        ):
            with self.subTest(error=error):
                self.assertTrue(is_batch_rejected(error))
        for error in (
            rpc_error(None, -32005, "rate limit exceeded"),
            rpc_error(2, -32000, "query returned more than 10000 results"),
            http_error(408),
            http_error(429),
            http_error(502),
            requests.Timeout("Read timed out"),
            requests.ConnectionError("Connection reset"),
            BadResponseFormat("The response was in an unexpected format"),
        ):
            with self.subTest(error=error):
                self.assertFalse(is_batch_rejected(error))


class TestIsBatchTooLarge(TestCase):
    def test_is_batch_too_large(self):
        for error in (
            BATCH_TOO_LARGE,
            RESPONSE_TOO_LARGE,
            ValueError(
                "Batch request error: b'<title>413 Request Entity Too Large</title>'"
            ),
            ValueError("Batch request error: batch size limit exceeded"),
        ):
            with self.subTest(error=error):
                self.assertTrue(is_batch_too_large(error))
        for error in (BAD_GATEWAY, RATE_LIMITED, EMPTY_BODY):
            with self.subTest(error=error):
                self.assertFalse(is_batch_too_large(error))


class TestGetLogsNodeHeadCheck(TestCase):
    params = {"fromBlock": 1, "toBlock": 20, "topics": [TRANSFER_TOPIC, None]}

    def test_check_disabled_sends_plain_get_logs(self):
        node = FakeNode(head=5)
        logs = safe_events_indexer(node, False)._get_logs([self.params])
        self.assertEqual(len(logs[0]), 3)
        self.assertEqual(node.calls, ["eth_getLogs"])

    def test_node_behind_is_rejected(self):
        node = FakeNode(head=19)
        with self.assertRaises(NodeBehindException):
            safe_events_indexer(node, True)._get_logs([self.params])
        self.assertEqual(node.calls, ["eth_blockNumber", "eth_getLogs"])  # One batch

    def test_node_at_head_is_accepted(self):
        self.assertEqual(
            safe_events_indexer(FakeNode(head=20), True)._get_logs([self.params]),
            [Web3(FakeNode(head=20)).eth.get_logs(self.params)],
        )

    def test_node_behind_arrives_unwrapped_through_the_pool(self):
        class NoLogsNode(FakeNode):
            def _answer(self, request_id: int, method: str, params) -> dict:
                if method == "eth_getLogs":
                    self.calls.append(method)
                    return {"jsonrpc": "2.0", "id": request_id, "result": []}
                return super()._answer(request_id, method, params)

        node = NoLogsNode(head=15)
        indexer = ProxyFactoryIndexer.__new__(ProxyFactoryIndexer)
        indexer.ethereum_client = SimpleNamespace(slow_w3=Web3(node))
        indexer.get_logs_check_node_head = True
        indexer.consecutive_batch_failures = 0
        indexer.events_to_listen = {TRANSFER_TOPIC: []}
        indexer.query_chunk_size = 1  # A greenlet per address
        indexer.get_logs_concurrency = 20
        indexer.block_auto_process_limit = False
        indexer.classify_rpc_errors = True
        with self.assertRaises(NodeBehindException) as context:
            indexer.find_relevant_elements({SAFE, OTHER_SAFE, OTHER}, 1, 20)
        self.assertIs(type(context.exception), NodeBehindException)
        self.assertEqual(context.exception.node_head, 15)
        self.assertEqual(node.calls.count("eth_blockNumber"), 3)

        node.head = 20
        self.assertEqual(
            indexer.find_relevant_elements({SAFE, OTHER_SAFE, OTHER}, 1, 20), []
        )


class TestErc20CheckedTransferHistory(TestCase):
    def test_same_result_as_safe_eth(self):
        node = FakeNode(head=100)
        client = EthereumClient("http://fake-node.invalid")
        client.w3 = client.slow_w3 = Web3(node)
        client.erc20.w3 = client.erc20.slow_w3 = client.slow_w3
        expected = client.erc20.get_total_transfer_history(
            [SAFE, OTHER_SAFE], from_block=1, to_block=50
        )
        self.assertEqual(len(expected), 4)  # Safe to Safe transfer only once

        indexer = Erc20EventsIndexer.__new__(Erc20EventsIndexer)
        indexer.ethereum_client = client
        indexer.get_logs_check_node_head = True
        indexer.consecutive_batch_failures = 0
        node.calls.clear()
        self.assertEqual(
            indexer._get_total_transfer_history_checked({SAFE, OTHER_SAFE}, 1, 50),
            expected,
        )
        # Both queries and the head in one batch
        self.assertEqual(node.calls, ["eth_blockNumber", "eth_getLogs", "eth_getLogs"])

        node.head = 49
        with self.assertRaises(NodeBehindException):
            indexer._get_total_transfer_history_checked({SAFE}, 1, 50)


class TestSafeguards(TestCase):
    """Nothing added for robustness may stop indexing where the plain code would go on"""

    params = {"fromBlock": 1, "toBlock": 20, "topics": [TRANSFER_TOPIC, None]}

    def test_batch_unsupported_disables_node_head_check(self):
        node = NoBatchNode(head=100)
        indexer = safe_events_indexer(node, True)
        for _ in range(SafeEventsIndexer.MAX_BATCH_FAILURES):
            self.assertEqual(len(indexer._get_logs([self.params])[0]), 3)  # Plain calls
        self.assertFalse(indexer.get_logs_check_node_head)
        node.calls.clear()
        indexer._get_logs([self.params])
        self.assertEqual(node.calls, ["eth_getLogs"])

    def test_batch_failing_for_other_reasons_is_raised(self):
        for error in (
            http_error(429),
            http_error(502),
            requests.Timeout("Read timed out"),
            BadResponseFormat("The response was in an unexpected format"),
        ):
            with self.subTest(error=error):
                node = FailingBatchNode(100, error)
                indexer = safe_events_indexer(node, True)
                with self.assertRaises(type(error)):
                    indexer._get_logs([self.params])
                self.assertEqual(node.calls, [])  # No unchecked plain calls
                self.assertEqual(indexer.consecutive_batch_failures, 0)
                self.assertTrue(indexer.get_logs_check_node_head)

    def test_batch_unsupported_and_plain_calls_failing(self):
        class NoBatchFailingNode(NoBatchNode):
            def make_request(self, method, params):
                raise http_error(503)

        indexer = safe_events_indexer(NoBatchFailingNode(head=100), True)
        with self.assertRaises(requests.HTTPError):
            indexer._get_logs([self.params])
        self.assertEqual(indexer.consecutive_batch_failures, 0)
        self.assertTrue(indexer.get_logs_check_node_head)

    def test_node_behind_indexes_up_to_its_head(self):
        indexer = SafeEventsIndexer.__new__(SafeEventsIndexer)
        indexer.confirmations = 0
        indexer.classify_rpc_errors = True
        indexer.consecutive_kept_window_errors = 0
        indexer.get_block_numbers_for_search = mock.Mock(return_value=(10, 20))
        indexer.get_from_block_number = mock.Mock(return_value=10)
        indexer.find_relevant_elements = mock.Mock(
            side_effect=[NodeBehindException(15, 20), ["log"]]
        )
        indexer.process_elements = mock.Mock(return_value=["processed"])
        indexer.update_monitored_addresses = mock.Mock(return_value=True)

        result = indexer.process_addresses({SAFE}, current_block_number=20)
        self.assertEqual(result, (["processed"], 10, 15, False))
        self.assertEqual(indexer.find_relevant_elements.call_args.args[1:], (10, 15))
        indexer.update_monitored_addresses.assert_called_once_with({SAFE}, 10, 15)

        # Node behind the start of the window: nothing to index from it, the error is raised
        indexer.find_relevant_elements = mock.Mock(
            side_effect=NodeBehindException(5, 20)
        )
        indexer.block_process_limit = indexer.block_process_limit_max = 900
        with self.assertRaises(NodeBehindException):
            indexer.process_addresses({SAFE}, current_block_number=20)
        self.assertEqual(indexer.block_process_limit, 900)

    def test_requery_error_is_not_classified_as_node_behind(self):
        indexer = SafeEventsIndexer.__new__(SafeEventsIndexer)
        indexer.confirmations = 0
        indexer.classify_rpc_errors = True
        indexer.consecutive_kept_window_errors = 0
        indexer.block_process_limit = indexer.block_process_limit_max = 900
        indexer.get_block_numbers_for_search = mock.Mock(return_value=(10, 20))
        indexer.get_from_block_number = mock.Mock(return_value=10)
        timeout = requests.Timeout("Read timed out")
        indexer.find_relevant_elements = mock.Mock(
            side_effect=[NodeBehindException(15, 20), timeout]
        )
        with self.assertRaises(requests.Timeout) as context:
            indexer.process_addresses({SAFE}, current_block_number=20)
        self.assertIsNone(context.exception.__context__)
        self.assertEqual(indexer.block_process_limit, 450)  # Halved, not kept


class TestNodeBehindReindexedBlocks(DjangoTestCase):
    def test_node_behind_position_inside_reindexed_blocks(self):
        """
        Positions hold the next block to index, and the window starts
        `blocks_to_reindex_again` blocks before them when almost synced
        """
        master_copy = SafeMasterCopyFactory(l2=True, tx_block_number=100)
        indexer = SafeEventsIndexer.__new__(SafeEventsIndexer)
        indexer.confirmations = 0
        indexer.block_process_limit = indexer.block_process_limit_max = 6
        indexer.blocks_to_reindex_again = 2
        indexer.classify_rpc_errors = True
        indexer.consecutive_kept_window_errors = 0
        indexer.process_elements = mock.Mock(return_value=[])
        addresses = {master_copy.address}

        # Window 98..103, node at 99: nothing new on that node
        indexer.find_relevant_elements = mock.Mock(
            side_effect=NodeBehindException(99, 103)
        )
        with self.assertRaises(NodeBehindException):
            indexer.process_addresses(addresses, current_block_number=103)
        self.assertEqual(indexer.find_relevant_elements.call_args.args[1:], (98, 103))
        indexer.find_relevant_elements.assert_called_once()
        master_copy.refresh_from_db()
        self.assertEqual(master_copy.tx_block_number, 100)

        # Node at 101: indexed up to it
        indexer.find_relevant_elements = mock.Mock(
            side_effect=[NodeBehindException(101, 103), []]
        )
        self.assertEqual(
            indexer.process_addresses(addresses, current_block_number=103),
            ([], 98, 101, False),
        )
        master_copy.refresh_from_db()
        self.assertEqual(master_copy.tx_block_number, 102)


class TestBatchSize(TestCase):
    @override_settings(ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE=2)
    def test_batches_are_the_clients(self):
        """
        Batches start at `ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE`, the size the indexers' clients
        get from `build_ethereum_client`, so without shrinking they are the batches the client
        sends on its own
        """
        with mock.patch.object(tx_processor, "SafeTxProcessorProvider"):
            service = IndexService(EthereumClient(), 0, False, 0, False)
        self.assertEqual(service.eth_txs_rpc_batch_size, 2)

        client = build_ethereum_client(settings.ETHEREUM_NODE_URL)
        batch_sizes = []

        def post(url, **kwargs):
            batch_sizes.append(len(kwargs["json"]))
            return mock.Mock(
                ok=True,
                json=lambda: [
                    {"jsonrpc": "2.0", "id": request["id"], "result": None}
                    for request in kwargs["json"]
                ],
            )

        tx_hashes = [bytes([i]) * 32 for i in range(5)]
        with mock.patch.object(client.http_session, "post", side_effect=post):
            client.get_transactions(tx_hashes)
            service._fetch_batched(tx_hashes, client.get_transactions)
        self.assertEqual(batch_sizes, [2, 2, 1] * 2)
