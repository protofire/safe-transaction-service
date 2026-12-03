import copy

from django.test import TestCase

from eth_abi import encode as encode_abi
from hexbytes import HexBytes
from safe_eth.eth.utils import fast_to_checksum_address
from web3._utils.method_formatters import trace_list_result_formatter

from safe_transaction_service.contracts.tx_decoder import get_safe_tx_decoder

from ..indexers import InternalTxIndexerProvider
from ..indexers.trace_inputs import (
    fix_internal_call_inputs,
    get_proxy_factory_initializer,
)
from ..models import InternalTx, InternalTxDecoded
from .factories import EthereumTxFactory
from .mocks import mocks_rskj_traces


def format_traces(raw_traces: list[dict]) -> list[dict]:
    """
    :return: Traces as returned by `TracingManager.trace_transactions`
    """
    return trace_list_result_formatter(copy.deepcopy(raw_traces))


def inputs_by_trace_address(traces: list[dict]) -> dict[tuple, HexBytes | None]:
    return {
        tuple(trace["traceAddress"]): trace["action"].get("input") for trace in traces
    }


class TestTraceInputs(TestCase):
    def setUp(self) -> None:
        self.tx_decoder = get_safe_tx_decoder()

    def test_get_proxy_factory_initializer(self):
        singleton = fast_to_checksum_address("0x" + "11" * 20)
        initializer = b"\xb6\x3e\x80\x0d" + b"\x01" * 40
        for selector, types, extra in (
            ("61b69abd", ["address", "bytes"], []),
            ("1688f0b9", ["address", "bytes", "uint256"], [7]),
            (
                "d18af54d",
                ["address", "bytes", "uint256", "address"],
                [7, singleton],
            ),
            ("ec9e80bb", ["address", "bytes", "uint256"], [7]),
        ):
            with self.subTest(selector=selector):
                data = bytes.fromhex(selector) + encode_abi(
                    types, [singleton, initializer, *extra]
                )
                self.assertEqual(get_proxy_factory_initializer(data), initializer)

        for data in (None, b"", bytes.fromhex("61b69abd"), bytes.fromhex("deadbeef")):
            with self.subTest(data=data):
                self.assertIsNone(get_proxy_factory_initializer(data))

    def test_rskj_creation(self):
        """
        RSKj reports the `createProxy` calldata for the factory call to the proxy and its
        delegatecall: the `setup` initializer is recovered from the tx input
        """
        traces = format_traces(mocks_rskj_traces.creation_trace_transaction_result)
        raw_inputs = inputs_by_trace_address(traces)
        # The node bug
        self.assertEqual(raw_inputs[(1,)], raw_inputs[()])
        self.assertEqual(raw_inputs[(1, 0)], raw_inputs[()])

        fixed_traces = fix_internal_call_inputs(traces)
        inputs = inputs_by_trace_address(fixed_traces)
        self.assertEqual(inputs[()], raw_inputs[()])
        self.assertIsNone(inputs[(0,)])  # Create trace untouched
        self.assertEqual(fixed_traces[1], traces[1])
        self.assertEqual(inputs[(1,)], get_proxy_factory_initializer(raw_inputs[()]))
        self.assertEqual(inputs[(1, 0)], inputs[(1,)])
        function_name, arguments = self.tx_decoder.decode_transaction(inputs[(1, 0)])
        self.assertEqual(function_name, "setup")
        self.assertEqual(len(arguments["_owners"]), 6)
        # Input traces not modified
        self.assertEqual(inputs_by_trace_address(traces), raw_inputs)

    def test_rskj_exec(self):
        """
        A Safe called by the tx is decoded as usual, the calls it makes have unknown input
        """
        traces = format_traces(mocks_rskj_traces.exec_trace_transaction_result)
        raw_inputs = inputs_by_trace_address(traces)
        self.assertEqual(raw_inputs[(0, 0)], raw_inputs[()])  # The node bug

        inputs = inputs_by_trace_address(fix_internal_call_inputs(traces))
        self.assertEqual(inputs[()], raw_inputs[()])
        self.assertEqual(inputs[(0,)], raw_inputs[()])
        self.assertEqual(
            self.tx_decoder.decode_transaction(inputs[(0,)])[0], "execTransaction"
        )
        self.assertEqual(inputs[(0, 0)], HexBytes(b""))

    def test_rskj_incoming_ether_from_contract(self):
        """
        A Safe called by a contract: its input is unknown, the value is kept
        """
        traces = format_traces(
            mocks_rskj_traces.incoming_ether_trace_transaction_result
        )
        safe_address = mocks_rskj_traces.incoming_ether_safe_address
        with self.assertLogs(
            "safe_transaction_service.history.indexers.trace_inputs", "WARNING"
        ) as logs:
            fixed_traces = fix_internal_call_inputs(traces, {safe_address})
        self.assertIn(safe_address, logs.output[0])
        inputs = inputs_by_trace_address(fixed_traces)
        self.assertEqual(inputs[()], traces[0]["action"]["input"])
        for trace_address in ((0,), (0, 0), (0, 1), (0, 1, 0)):
            self.assertEqual(inputs[trace_address], HexBytes(b""), trace_address)
        call_to_safe = next(
            trace for trace in fixed_traces if trace["traceAddress"] == [0, 1]
        )
        self.assertEqual(call_to_safe["action"]["to"], safe_address)
        self.assertEqual(call_to_safe["action"]["value"], 10**16)

    def test_nested_safe(self):
        """
        Safe A executes a tx calling Safe B: with RSKj Safe B delegatecall would be
        decoded with Safe A `execTransaction` calldata
        """
        traces = format_traces(mocks_rskj_traces.exec_trace_transaction_result)
        safe_a = traces[0]["action"]["to"]
        safe_b = fast_to_checksum_address("0x" + "bb" * 20)
        singleton = traces[1]["action"]["to"]
        # Safe A calls Safe B, which delegatecalls the singleton
        traces[2]["action"]["to"] = safe_b
        traces[2]["subtraces"] = 1
        traces.append(
            {
                **traces[1],
                "action": {**traces[1]["action"], "from": safe_b, "to": singleton},
                "traceAddress": [0, 0, 0],
                "subtraces": 0,
            }
        )

        inputs = inputs_by_trace_address(
            fix_internal_call_inputs(traces, {safe_a, safe_b})
        )
        self.assertEqual(inputs[(0,)], traces[0]["action"]["input"])
        self.assertEqual(inputs[(0, 0)], HexBytes(b""))
        self.assertEqual(inputs[(0, 0, 0)], HexBytes(b""))

    def test_process_elements_rskj_creation(self):
        """
        With `fix_trace_inputs`, the `setup` of a Safe created on RSKj is decoded
        """
        InternalTxIndexerProvider.del_singleton()
        self.addCleanup(InternalTxIndexerProvider.del_singleton)
        internal_tx_indexer = InternalTxIndexerProvider()
        safe_address = mocks_rskj_traces.creation_safe_address
        tx_hash = HexBytes(mocks_rskj_traces.creation_tx_hash)
        EthereumTxFactory(tx_hash=tx_hash, status=1)
        internal_tx_indexer.whitelisted_safes = frozenset({safe_address})

        for fix_trace_inputs, expected_function_name in (
            (False, None),
            (True, "setup"),
        ):
            with self.subTest(fix_trace_inputs=fix_trace_inputs):
                InternalTx.objects.all().delete()
                internal_tx_indexer.element_already_processed_checker.clear()
                internal_tx_indexer.fix_trace_inputs = fix_trace_inputs
                internal_tx_indexer.process_elements(
                    {
                        tx_hash: format_traces(
                            mocks_rskj_traces.creation_trace_transaction_result
                        )
                    }
                )
                self.assertTrue(
                    InternalTx.objects.filter(contract_address=safe_address).exists()
                )
                self.assertEqual(
                    InternalTxDecoded.objects.filter(internal_tx___from=safe_address)
                    .values_list("function_name", flat=True)
                    .first(),
                    expected_function_name,
                )
