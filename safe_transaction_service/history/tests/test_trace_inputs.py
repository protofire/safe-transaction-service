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
        A Safe called by the tx is decoded as usual, the input of the call it makes is
        decoded from `execTransaction`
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
        _, exec_arguments = self.tx_decoder.decode_transaction(raw_inputs[()])
        self.assertEqual(inputs[(0, 0)], HexBytes(exec_arguments["data"]))
        self.assertNotEqual(inputs[(0, 0)], raw_inputs[(0, 0)])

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

    def test_unexpected_call_to_safe(self):
        """
        A Safe called by a Safe, but not as the call of its `execTransaction`: with RSKj
        its delegatecall would be decoded with the `execTransaction` calldata of the tx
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

    def test_rskj_self_call(self):
        """
        Safe configuration changes are an `execTransaction` to the Safe itself: the input
        of the self call is decoded from the `execTransaction` input
        """
        traces = format_traces(mocks_rskj_traces.self_call_trace_transaction_result)
        safe_address = mocks_rskj_traces.self_call_safe_address
        raw_inputs = inputs_by_trace_address(traces)
        self.assertEqual(raw_inputs[(0, 0, 0)], raw_inputs[()])  # The node bug

        fixed_traces = fix_internal_call_inputs(traces, {safe_address})
        inputs = inputs_by_trace_address(fixed_traces)
        _, exec_arguments = self.tx_decoder.decode_transaction(raw_inputs[()])
        self.assertEqual(exec_arguments["to"], safe_address)
        self.assertEqual(inputs[(0, 0)], HexBytes(exec_arguments["data"]))
        self.assertEqual(inputs[(0, 0, 0)], HexBytes(exec_arguments["data"]))
        function_name, arguments = self.tx_decoder.decode_transaction(inputs[(0, 0, 0)])
        self.assertEqual(function_name, "changeMasterCopy")
        self.assertEqual(
            arguments["_masterCopy"], "0xd9Db270c1B5E3Bd161E8c8503c55cEABeE709552"
        )

    def test_multi_send_and_nested_safe(self):
        """
        Safe A delegatecalls MultiSend, which calls a token and executes Safe B
        """
        safe_a = fast_to_checksum_address("0x" + "aa" * 20)
        safe_b = fast_to_checksum_address("0x" + "bb" * 20)
        singleton = fast_to_checksum_address("0x" + "5a" * 20)
        multi_send = fast_to_checksum_address("0x" + "45" * 20)
        token = fast_to_checksum_address("0x" + "70" * 20)
        precompile = fast_to_checksum_address("0x" + "00" * 19 + "01")
        exec_types = [
            "address",
            "uint256",
            "bytes",
            "uint8",
            "uint256",
            "uint256",
            "uint256",
            "address",
            "address",
            "bytes",
        ]
        null = "0x" + "00" * 20

        def exec_transaction(to: str, value: int, data: bytes, operation: int):
            return bytes.fromhex("6a761202") + encode_abi(
                exec_types,
                [to, value, data, operation, 0, 0, 0, null, null, b"\x01" * 65],
            )

        token_data = bytes.fromhex("a9059cbb") + b"\x02" * 64
        safe_b_exec = exec_transaction(token, 0, token_data, 0)
        multi_send_txs = b"".join(
            operation.to_bytes(1, "big")
            + bytes.fromhex(to[2:])
            + value.to_bytes(32, "big")
            + len(data).to_bytes(32, "big")
            + data
            for operation, to, value, data in (
                (0, token, 0, token_data),
                (0, safe_b, 5, safe_b_exec),
            )
        )
        multi_send_data = bytes.fromhex("8d80ff0a") + encode_abi(
            ["bytes"], [multi_send_txs]
        )
        top_level_input = exec_transaction(multi_send, 0, multi_send_data, 1)

        def trace(trace_address, call_type, _from, to, value=0):
            return {
                "action": {
                    "callType": call_type,
                    "from": _from,
                    "to": to,
                    "value": value,
                    "input": "0x" + top_level_input.hex(),  # The node bug
                    "gas": "0x0",
                },
                "result": {"gasUsed": "0x0", "output": "0x"},
                "subtraces": 0,
                "traceAddress": trace_address,
                "type": "call",
            }

        traces = format_traces(
            [
                trace([], "call", "0x" + "ee" * 20, safe_a),
                trace([0], "delegatecall", safe_a, singleton),
                # Signature check
                trace([0, 0], "staticcall", safe_a, precompile),
                trace([0, 1], "delegatecall", safe_a, multi_send),
                trace([0, 1, 0], "call", safe_a, token),
                trace([0, 1, 1], "call", safe_a, safe_b, 5),
                trace([0, 1, 1, 0], "delegatecall", safe_b, singleton, 5),
                trace([0, 1, 1, 0, 0], "call", safe_b, token),
            ]
        )
        inputs = inputs_by_trace_address(fix_internal_call_inputs(traces))
        self.assertEqual(inputs[(0,)], HexBytes(top_level_input))
        self.assertEqual(inputs[(0, 0)], HexBytes(b""))
        self.assertEqual(inputs[(0, 1)], HexBytes(multi_send_data))
        self.assertEqual(inputs[(0, 1, 0)], HexBytes(token_data))
        self.assertEqual(inputs[(0, 1, 1)], HexBytes(safe_b_exec))
        self.assertEqual(inputs[(0, 1, 1, 0)], HexBytes(safe_b_exec))
        self.assertEqual(inputs[(0, 1, 1, 0, 0)], HexBytes(token_data))

    def test_exec_transaction_guard_and_unordered_traces(self):
        """
        The guard `checkTransaction` runs before the call of `execTransaction`: when the
        tx calls the guard itself, the input goes to the last matching call. Traces are
        fixed in execution order, whatever order they are provided in
        """
        traces = format_traces(mocks_rskj_traces.exec_trace_transaction_result)
        _, exec_arguments = self.tx_decoder.decode_transaction(
            traces[0]["action"]["input"]
        )
        target = traces[2]["action"]["to"]
        # Guard call to the same target before the real call
        guard_call = {**traces[2], "traceAddress": [0, 0]}
        real_call = {**traces[2], "traceAddress": [0, 1]}
        traces = [real_call, traces[1], guard_call, traces[0]]

        fixed_traces = fix_internal_call_inputs(traces)
        self.assertEqual(
            [trace["traceAddress"] for trace in fixed_traces],
            [[0, 1], [0], [0, 0], []],
        )
        inputs = inputs_by_trace_address(fixed_traces)
        self.assertEqual(real_call["action"]["to"], target)
        self.assertEqual(inputs[(0, 1)], HexBytes(exec_arguments["data"]))
        self.assertEqual(inputs[(0, 0)], HexBytes(b""))

    def test_multi_send_repeated_calls(self):
        """
        `multiSend` transactions with the same target are matched in order
        """
        safe = fast_to_checksum_address("0x" + "aa" * 20)
        multi_send = fast_to_checksum_address("0x" + "45" * 20)
        token = fast_to_checksum_address("0x" + "70" * 20)
        datas = [bytes.fromhex("a9059cbb") + bytes([i]) * 64 for i in (1, 2)]
        multi_send_data = bytes.fromhex("8d80ff0a") + encode_abi(
            ["bytes"],
            [
                b"".join(
                    b"\x00"
                    + bytes.fromhex(token[2:])
                    + (0).to_bytes(32, "big")
                    + len(data).to_bytes(32, "big")
                    + data
                    for data in datas
                )
            ],
        )

        def trace(trace_address, call_type, to):
            return {
                "action": {
                    "callType": call_type,
                    "from": safe,
                    "to": to,
                    "value": 0,
                    "input": "0x" + multi_send_data.hex(),
                    "gas": "0x0",
                },
                "result": {"gasUsed": "0x0", "output": "0x"},
                "subtraces": 0,
                "traceAddress": trace_address,
                "type": "call",
            }

        traces = format_traces(
            [
                trace([], "delegatecall", multi_send),
                trace([0], "call", token),
                trace([1], "call", token),
            ]
        )
        inputs = inputs_by_trace_address(fix_internal_call_inputs(traces))
        self.assertEqual(inputs[(0,)], HexBytes(datas[0]))
        self.assertEqual(inputs[(1,)], HexBytes(datas[1]))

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
