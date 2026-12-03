from io import StringIO
from unittest import mock
from unittest.mock import MagicMock, PropertyMock

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from hexbytes import HexBytes
from safe_eth.eth.ethereum_client import EthereumClient, TracingManager
from web3.exceptions import Web3RPCError

SAFE_ADDRESS = "0x5aFE3855358E112B5647B952709E6165e1c1eEEe"
COMMAND_MODULE = (
    "safe_transaction_service.history.management.commands.check_tracing_support"
)


@override_settings(
    ETH_L2_NETWORK=False,
    WHITELISTED_SAFES=frozenset({SAFE_ADDRESS}),
    ETH_INTERNAL_NO_FILTER=False,
    ETH_INTERNAL_TXS_NUMBER_TRACE_BLOCKS=0,
)
@mock.patch(f"{COMMAND_MODULE}.get_client_version", return_value="Geth/v1.16.0")
@mock.patch(f"{COMMAND_MODULE}.get_chain_id", return_value=1)
@mock.patch.object(EthereumClient, "get_chain_id", autospec=True, return_value=1)
@mock.patch.object(
    EthereumClient, "current_block_number", new_callable=PropertyMock, return_value=101
)
@mock.patch.object(TracingManager, "trace_blocks", autospec=True, return_value=[[]])
@mock.patch.object(TracingManager, "trace_filter", autospec=True, return_value=[])
class TestCheckTracingSupport(TestCase):
    def call_command(self) -> str:
        buf = StringIO()
        call_command("check_tracing_support", stdout=buf)
        return buf.getvalue()

    def test_not_needed(
        self,
        trace_filter_mock: MagicMock,
        trace_blocks_mock: MagicMock,
        *args,
    ):
        for settings in (
            {"ETH_L2_NETWORK": True},
            # Stock L1
            {"WHITELISTED_SAFES": frozenset()},
        ):
            with self.subTest(**settings), override_settings(**settings):
                self.assertIn("not needed", self.call_command())
        trace_filter_mock.assert_not_called()
        trace_blocks_mock.assert_not_called()

    def test_trace_filter(
        self,
        trace_filter_mock: MagicMock,
        trace_blocks_mock: MagicMock,
        *args,
    ):
        self.assertIn("supports tracing", self.call_command())
        trace_filter_mock.assert_called_once_with(
            mock.ANY, from_block=100, to_block=100, from_address=[SAFE_ADDRESS]
        )
        trace_blocks_mock.assert_not_called()

    def test_trace_block(
        self,
        trace_filter_mock: MagicMock,
        trace_blocks_mock: MagicMock,
        *args,
    ):
        with override_settings(ETH_INTERNAL_TXS_NUMBER_TRACE_BLOCKS=10):
            self.assertIn("supports tracing", self.call_command())
        trace_filter_mock.assert_called_once()
        trace_blocks_mock.assert_called_once_with(mock.ANY, [100])

        # Nodes without `trace_filter`
        trace_filter_mock.reset_mock()
        trace_blocks_mock.reset_mock()
        with override_settings(ETH_INTERNAL_NO_FILTER=True):
            self.assertIn("supports tracing", self.call_command())
        trace_filter_mock.assert_not_called()
        trace_blocks_mock.assert_called_once_with(mock.ANY, [100])

    def test_errors(
        self,
        trace_filter_mock: MagicMock,
        trace_blocks_mock: MagicMock,
        current_block_number_mock: MagicMock,
        tracing_get_chain_id_mock: MagicMock,
        get_chain_id_mock: MagicMock,
        get_client_version_mock: MagicMock,
    ):
        trace_filter_mock.side_effect = Web3RPCError(
            "the method trace_filter does not exist/is not available"
        )
        with self.assertRaisesMessage(CommandError, "trace_filter does not exist"):
            self.call_command()
        trace_filter_mock.side_effect = None

        trace_blocks_mock.side_effect = ValueError("Batch request error")
        with (
            override_settings(ETH_INTERNAL_TXS_NUMBER_TRACE_BLOCKS=10),
            self.assertRaisesMessage(CommandError, "Batch request error"),
        ):
            self.call_command()

        get_chain_id_mock.return_value = 11155111
        with self.assertRaisesMessage(
            CommandError,
            "Tracing node chainId 1 does not match EthereumRPC chainId 11155111",
        ):
            self.call_command()

    def test_find_using_logs(
        self,
        trace_filter_mock: MagicMock,
        trace_blocks_mock: MagicMock,
        current_block_number_mock: MagicMock,
        tracing_get_chain_id_mock: MagicMock,
        get_chain_id_mock: MagicMock,
        get_client_version_mock: MagicMock,
    ):
        get_client_version_mock.return_value = "RskJ/9.0.1/Linux/Java17/VETIVER-be44914"
        tx_hash = HexBytes("0x" + "ab" * 32)
        blocks = {
            100: {"transactions": []},
            99: {"transactions": [HexBytes("0x" + "01" * 32), tx_hash]},
        }
        with (
            override_settings(
                ETH_INTERNAL_TXS_FIND_USING_LOGS=True,
                ETH_INTERNAL_TRACES_FIX_INPUTS=True,
            ),
            mock.patch(
                "web3.eth.Eth.get_block",
                autospec=True,
                side_effect=lambda eth, number: blocks[number],
            ),
            mock.patch.object(
                TracingManager, "trace_transactions", autospec=True, return_value=[[]]
            ) as trace_transactions_mock,
        ):
            with mock.patch(
                "web3.eth.Eth.get_logs", autospec=True, return_value=[]
            ) as get_logs_mock:
                self.assertIn("supports tracing", self.call_command())
            get_logs_mock.assert_called_once_with(
                mock.ANY,
                {"fromBlock": 100, "toBlock": 100, "address": [SAFE_ADDRESS]},
            )
            # `eth_getLogs` works without tracing: `trace_transaction` is checked too
            trace_transactions_mock.assert_called_once_with(mock.ANY, [tx_hash])
            trace_filter_mock.assert_not_called()

            trace_transactions_mock.side_effect = ValueError(
                "the method trace_transaction does not exist/is not available"
            )
            with (
                mock.patch("web3.eth.Eth.get_logs", autospec=True, return_value=[]),
                self.assertRaisesMessage(CommandError, "trace_transaction does not"),
            ):
                self.call_command()
            trace_transactions_mock.side_effect = None

            with (
                mock.patch(
                    "web3.eth.Eth.get_logs",
                    autospec=True,
                    side_effect=ValueError("eth_getLogs not available"),
                ),
                self.assertRaisesMessage(CommandError, "eth_getLogs not available"),
            ):
                self.call_command()

    def test_rskj_trace_filter_rejected(
        self,
        trace_filter_mock: MagicMock,
        trace_blocks_mock: MagicMock,
        current_block_number_mock: MagicMock,
        tracing_get_chain_id_mock: MagicMock,
        get_chain_id_mock: MagicMock,
        get_client_version_mock: MagicMock,
    ):
        """
        RSKj `trace_filter` only matches the tx sender and receiver: searching the
        traces `from` the Safes finds nothing, without errors
        """
        get_client_version_mock.return_value = "RskJ/9.0.1/Linux/Java17/VETIVER-be44914"
        with (
            override_settings(ETH_INTERNAL_TRACES_FIX_INPUTS=True),
            self.assertRaisesMessage(
                CommandError, "Set ETH_INTERNAL_TXS_FIND_USING_LOGS=True"
            ),
        ):
            self.call_command()
        trace_filter_mock.assert_not_called()

        # `trace_block` matches internal calls
        with override_settings(
            ETH_INTERNAL_NO_FILTER=True, ETH_INTERNAL_TRACES_FIX_INPUTS=True
        ):
            self.assertIn("supports tracing", self.call_command())

    def test_rskj_requires_fix_inputs(
        self,
        trace_filter_mock: MagicMock,
        trace_blocks_mock: MagicMock,
        current_block_number_mock: MagicMock,
        tracing_get_chain_id_mock: MagicMock,
        get_chain_id_mock: MagicMock,
        get_client_version_mock: MagicMock,
    ):
        """
        RSKj returns the tx input as the input of every internal call
        """
        get_client_version_mock.return_value = "RskJ/9.0.1/Linux/Java17/VETIVER-be44914"
        for settings in (
            {"ETH_INTERNAL_TXS_FIND_USING_LOGS": True},
            {"ETH_INTERNAL_NO_FILTER": True},
        ):
            with (
                self.subTest(**settings),
                override_settings(**settings),
                self.assertRaisesMessage(
                    CommandError, "Set ETH_INTERNAL_TRACES_FIX_INPUTS=True"
                ),
            ):
                self.call_command()
