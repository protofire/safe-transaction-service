"""
Unit tests (no node or database needed) for how indexing copes with RPC nodes that reject
requests or answer them badly
"""

from unittest import TestCase, mock

from django.conf import settings
from django.test import override_settings

from safe_eth.eth import EthereumClient
from safe_eth.eth.exceptions import EthereumClientConnectionException

from ...utils.ethereum import build_ethereum_client
from ...utils.rpc_errors import is_batch_too_large
from ..indexers import tx_processor
from ..services.index_service import IndexService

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


class TestFetchBatched(TestCase):
    def index_service(
        self, batch_size: int = 4, shrink_on_error: bool = True
    ) -> IndexService:
        index_service = IndexService.__new__(IndexService)
        index_service.eth_txs_rpc_batch_size = batch_size
        index_service.eth_txs_rpc_batch_shrink_on_error = shrink_on_error
        return index_service

    def test_fetch_batched(self):
        fetch = mock.Mock(side_effect=lambda chunk: [item * 10 for item in chunk])
        self.assertEqual(
            self.index_service(batch_size=2)._fetch_batched([1, 2, 3, 4, 5], fetch),
            [10, 20, 30, 40, 50],
        )
        self.assertEqual(
            [call.args[0] for call in fetch.call_args_list], [[1, 2], [3, 4], [5]]
        )
        self.assertEqual(self.index_service()._fetch_batched([], fetch), [])

    def test_fetch_batched_shrinks_on_error(self):
        index_service = self.index_service()
        fetch = mock.Mock(side_effect=[BATCH_TOO_LARGE, [1, 2], [3, 4], [5]])
        self.assertEqual(
            index_service._fetch_batched([1, 2, 3, 4, 5], fetch), [1, 2, 3, 4, 5]
        )
        self.assertEqual(index_service.eth_txs_rpc_batch_size, 2)

        # Batches of 1 failing: nothing left to shrink
        fetch = mock.Mock(side_effect=BATCH_TOO_LARGE)
        with self.assertRaises(ValueError):
            index_service._fetch_batched([1, 2], fetch)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(index_service.eth_txs_rpc_batch_size, 2)

    def test_fetch_batched_invalid_size(self):
        for batch_size in (0, -1):
            with self.subTest(batch_size=batch_size):
                fetch = mock.Mock(return_value=[10, 20])
                self.assertEqual(
                    self.index_service(batch_size=batch_size)._fetch_batched(
                        [1, 2], fetch
                    ),
                    [10, 20],
                )
                fetch.assert_called_once_with([1, 2])

    def test_fetch_batched_shrinks_only_when_too_large(self):
        for error in (
            BAD_GATEWAY,
            RATE_LIMITED,
            EthereumClientConnectionException(
                "Error querying node: ConnectionResetError()"
            ),
        ):
            with self.subTest(error=error):
                index_service = self.index_service()
                fetch = mock.Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    index_service._fetch_batched([1, 2, 3, 4, 5], fetch)
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(index_service.eth_txs_rpc_batch_size, 4)

        index_service = self.index_service()
        fetch = mock.Mock(side_effect=[RESPONSE_TOO_LARGE, [1, 2], [3, 4], [5]])
        self.assertEqual(
            index_service._fetch_batched([1, 2, 3, 4, 5], fetch), [1, 2, 3, 4, 5]
        )
        self.assertEqual(index_service.eth_txs_rpc_batch_size, 2)

    def test_fetch_batched_shrink_disabled(self):
        index_service = self.index_service(shrink_on_error=False)
        fetch = mock.Mock(side_effect=BATCH_TOO_LARGE)
        with self.assertRaises(ValueError):
            index_service._fetch_batched([1, 2, 3, 4, 5], fetch)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(index_service.eth_txs_rpc_batch_size, 4)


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
        for error in (BAD_GATEWAY, RATE_LIMITED, ValueError("Batch request error: {}")):
            with self.subTest(error=error):
                self.assertFalse(is_batch_too_large(error))


class TestBatchSize(TestCase):
    @override_settings(ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE=2)
    def test_batches_are_the_clients(self):
        """
        Batches start at `ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE`, the size the indexers' clients
        get from `build_ethereum_client`, so without shrinking they are the batches the client
        sends on its own
        """
        with mock.patch.object(tx_processor, "SafeTxProcessorProvider"):
            index_service = IndexService(EthereumClient(), 0, False, 0, False)
        self.assertEqual(index_service.eth_txs_rpc_batch_size, 2)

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
            index_service._fetch_batched(tx_hashes, client.get_transactions)
        self.assertEqual(batch_sizes, [2, 2, 1] * 2)
