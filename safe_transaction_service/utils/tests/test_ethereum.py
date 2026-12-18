import os
import subprocess
import sys
from unittest import mock

from django.conf import settings
from django.test import TestCase, override_settings

from safe_eth.eth import EthereumClient

from safe_transaction_service.history.indexers import (
    Erc20EventsIndexerProvider,
    InternalTxIndexerProvider,
    ProxyFactoryIndexerProvider,
    SafeEventsIndexerProvider,
)
from safe_transaction_service.history.indexers.tx_processor import (
    SafeTxProcessorProvider,
)
from safe_transaction_service.history.services import IndexServiceProvider
from safe_transaction_service.history.services.safe_service import (
    SafeServiceProvider,
)

from ..ethereum import build_ethereum_client


class TestBuildEthereumClient(TestCase):
    def test_default_batch_request_max_size(self):
        # Without the env variable the value must be the `safe-eth-py` default,
        # so nothing changes for deployments that don't set it
        self.assertEqual(settings.ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE, 500)
        self.assertEqual(
            build_ethereum_client(settings.ETHEREUM_NODE_URL).batch_request_max_size,
            EthereumClient().batch_request_max_size,
        )

    @override_settings(ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE=7)
    def test_build_ethereum_client(self):
        ethereum_client = build_ethereum_client("http://localhost:1234")
        self.assertIsInstance(ethereum_client, EthereumClient)
        self.assertEqual(ethereum_client.ethereum_node_url, "http://localhost:1234")
        self.assertEqual(ethereum_client.batch_request_max_size, 7)
        # Rest of parameters keep `EthereumClient` defaults, as before
        default_client = EthereumClient("http://localhost:1234")
        self.assertEqual(ethereum_client.timeout, default_client.timeout)
        self.assertEqual(ethereum_client.slow_timeout, default_client.slow_timeout)
        self.assertEqual(
            ethereum_client.ccip_read_enabled, default_client.ccip_read_enabled
        )

    @override_settings(ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE=2)
    def test_batch_requests_are_split(self):
        ethereum_client = build_ethereum_client("http://localhost:1234")
        sent_batch_sizes = []

        def post(url, json, timeout):
            sent_batch_sizes.append(len(json))
            response = mock.MagicMock(ok=True)
            response.json.return_value = [
                {"jsonrpc": "2.0", "id": request["id"], "result": None}
                for request in json
            ]
            return response

        with mock.patch.object(ethereum_client.http_session, "post", side_effect=post):
            tx_hashes = [bytes([i]) * 32 for i in range(5)]
            self.assertEqual(
                ethereum_client.get_transaction_receipts(tx_hashes), [None] * 5
            )
        self.assertEqual(sent_batch_sizes, [2, 2, 1])


class TestProvidersUseBatchRequestMaxSize(TestCase):
    """
    Every `EthereumClient` built by the service must honor
    `ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE`, not only `get_auto_ethereum_client()`
    """

    def setUp(self):
        # Indexers replace the `IndexService` client with their own one, restore it
        index_service = IndexServiceProvider()
        self.addCleanup(
            setattr, index_service, "ethereum_client", index_service.ethereum_client
        )

    @override_settings(ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE=7)
    def test_indexers(self):
        for provider in (
            SafeEventsIndexerProvider,
            Erc20EventsIndexerProvider,
            ProxyFactoryIndexerProvider,
            InternalTxIndexerProvider,
        ):
            with self.subTest(provider=provider.__name__):
                indexer = provider.get_new_instance()
                self.assertEqual(indexer.ethereum_client.batch_request_max_size, 7)
                # Txs and receipts are fetched through `IndexService` using the
                # indexer client. This is the path that broke the indexing
                self.assertIs(
                    indexer.index_service.ethereum_client, indexer.ethereum_client
                )

    @override_settings(ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE=7)
    def test_tracing_clients(self):
        for provider in (SafeTxProcessorProvider, SafeServiceProvider):
            with self.subTest(provider=provider.__name__):
                provider.del_singleton()
                self.addCleanup(provider.del_singleton)
                self.assertEqual(
                    provider().ethereum_tracing_client.batch_request_max_size, 7
                )


class TestBatchRequestMaxSizeSetting(TestCase):
    """
    Load the real settings module in a new process with different values, as the
    setting is read on import
    """

    def load_settings(self, value: str | None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.pop("ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE", None)
        if value is not None:
            env["ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE"] = value
        return subprocess.run(
            [
                sys.executable,
                "-c",
                "from django.conf import settings; "
                "print(settings.ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE)",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_valid_values(self):
        for value, expected in ((None, "500"), ("100", "100"), (" 10 ", "10")):
            with self.subTest(value=value):
                result = self.load_settings(value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

    def test_invalid_values(self):
        for value in ("0", "-1", "abc", "", "1.5"):
            with self.subTest(value=value):
                result = self.load_settings(value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ImproperlyConfigured", result.stderr)
                self.assertIn(
                    "ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE must be a positive integer",
                    result.stderr,
                )
