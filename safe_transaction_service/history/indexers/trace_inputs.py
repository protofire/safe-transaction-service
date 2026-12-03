"""
Workaround for tracing nodes reporting wrong `input` for internal calls.

RSKj (checked on 9.0.1) returns the input of the transaction as the `input` of every
internal call of `trace_transaction`, `trace_block` and `trace_filter`. Decoding it would
store the calldata of the transaction as the calldata of a Safe called internally (nested
Safe, relayer, module), corrupting its history. Only the inputs that can be proven are
kept, the others are emptied, so those traces are not decoded (ether transfers and
creations are not affected, they don't use the input).
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from logging import getLogger

from eth_abi import decode as decode_abi
from eth_abi.exceptions import DecodingError
from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from safe_eth.safe.multi_send import MultiSend, MultiSendOperation
from web3.types import FilterTrace

logger = getLogger(__name__)

# execTransaction(address,uint256,bytes,uint8,uint256,uint256,uint256,address,address,bytes)
EXEC_TRANSACTION_SELECTOR = bytes.fromhex("6a761202")
EXEC_TRANSACTION_TYPES = [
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
# multiSend(bytes)
MULTI_SEND_SELECTOR = bytes.fromhex("8d80ff0a")


@dataclass
class ExpectedCall:
    """
    Call a trace is known to make, used to recover the input of its child trace
    """

    call_type: str  # `call` or `delegatecall`
    to: str  # Lowercase
    value: int | None  # `None` for `delegatecall`
    data: bytes


# ProxyFactory functions whose second argument is the initializer (`setup` call) the
# factory calls the new proxy with
PROXY_FACTORY_FUNCTIONS: dict[bytes, list[str]] = {
    # createProxy(address,bytes)
    bytes.fromhex("61b69abd"): ["address", "bytes"],
    # createProxyWithNonce(address,bytes,uint256)
    bytes.fromhex("1688f0b9"): ["address", "bytes", "uint256"],
    # createProxyWithCallback(address,bytes,uint256,address)
    bytes.fromhex("d18af54d"): ["address", "bytes", "uint256", "address"],
    # createChainSpecificProxyWithNonce(address,bytes,uint256)
    bytes.fromhex("ec9e80bb"): ["address", "bytes", "uint256"],
}


def get_proxy_factory_initializer(data: bytes) -> bytes | None:
    """
    :param data: Calldata of a ProxyFactory call
    :return: Initializer the proxy is called with, `None` if `data` is not a supported
        ProxyFactory call
    """
    data = bytes(data or b"")
    types = PROXY_FACTORY_FUNCTIONS.get(data[:4])
    if not types:
        return None
    try:
        return decode_abi(types, data[4:])[1]
    except (DecodingError, ValueError, OverflowError):
        return None


def get_expected_calls(data: bytes) -> list[ExpectedCall]:
    """
    :param data: Known input of a `delegatecall` from a Safe
    :return: Calls the Safe makes with that input, in order: the call of an
        `execTransaction` or the transactions of a `multiSend`
    """
    data = bytes(data or b"")
    try:
        if data[:4] == EXEC_TRANSACTION_SELECTOR:
            to, value, call_data, operation, *_ = decode_abi(
                EXEC_TRANSACTION_TYPES, data[4:]
            )
            transactions = [(operation, to, value, call_data)]
        elif data[:4] == MULTI_SEND_SELECTOR:
            transactions = [
                (tx.operation.value, tx.to, tx.value, tx.data)
                for tx in MultiSend.from_transaction_data(data)
            ]
        else:
            return []
    except (DecodingError, ValueError, OverflowError, IndexError):
        return []
    expected_calls = []
    for operation, to, value, call_data in transactions:
        if operation == MultiSendOperation.CALL.value:
            expected_calls.append(ExpectedCall("call", to.lower(), value, call_data))
        elif operation == MultiSendOperation.DELEGATE_CALL.value:
            expected_calls.append(
                ExpectedCall("delegatecall", to.lower(), None, call_data)
            )
    return expected_calls


def assign_expected_calls(
    data: bytes, children: Sequence[FilterTrace]
) -> dict[tuple[int, ...], bytes]:
    """
    :param data: Known input of a `delegatecall` from a Safe
    :param children: Direct child traces of that `delegatecall`, in execution order
    :return: Input of the children that are the calls made with `data`, by trace
        address. Children not expected (signature checks, guards, refunds) don't match.
        The call of an `execTransaction` is the last match, as the guard
        `checkTransaction` runs before it. The transactions of a `multiSend` are
        matched in order
    """
    expected_calls = get_expected_calls(data)
    if not expected_calls:
        return {}

    def matches(expected_call: ExpectedCall, action: dict) -> bool:
        return (
            action.get("callType") == expected_call.call_type
            and (action.get("to") or "").lower() == expected_call.to
            and (
                expected_call.value is None
                or (action.get("value") or 0) == expected_call.value
            )
        )

    assigned: dict[tuple[int, ...], bytes] = {}
    if bytes(data[:4]) == EXEC_TRANSACTION_SELECTOR:
        (expected_call,) = expected_calls
        for child in reversed(children):
            if matches(expected_call, child.get("action") or {}):
                assigned[tuple(child["traceAddress"])] = expected_call.data
                break
        return assigned

    for child in children:
        if expected_calls and matches(expected_calls[0], child.get("action") or {}):
            assigned[tuple(child["traceAddress"])] = expected_calls.pop(0).data
    return assigned


def fix_internal_call_inputs(
    traces: Sequence[FilterTrace],
    safe_addresses: Collection[ChecksumAddress] = (),
) -> list[FilterTrace]:
    """
    Keep the `input` of the internal calls only if it's known to be right, empty it
    otherwise:

    - The top level call: it's the transaction input.
    - A `delegatecall` from a proxy (the Safe) whose parent call to that proxy has a known
      input: Safe proxies forward the calldata verbatim. So a Safe called by the
      transaction is decoded as usual.
    - The call from a ProxyFactory, called by the transaction, to the proxy it created:
      the initializer (`setup`), decoded from the transaction input.
    - The call (or delegatecall) made by a Safe `execTransaction` with a known input, and
      the transactions of a `multiSend` with a known input, decoded from that input. So
      Safe self calls (owners, threshold, modules, upgrades), MultiSend and Safes
      executed by a Safe are decoded too.

    :param traces: Traces of a single transaction
    :param safe_addresses: Safes whose emptied `delegatecall` inputs are logged
    :return: Copy of the traces, in the same order, with the unknown internal call
        inputs emptied
    """
    traces_by_address = {
        tuple(trace.get("traceAddress") or []): trace for trace in traces
    }
    # Execution order: parents before children, siblings in order
    sorted_addresses = sorted(traces_by_address)
    children_by_parent: dict[tuple[int, ...], list[FilterTrace]] = {}
    for trace_address in sorted_addresses:
        if trace_address:
            children_by_parent.setdefault(trace_address[:-1], []).append(
                traces_by_address[trace_address]
            )
    top_level = traces_by_address.get(())
    top_level_action = (top_level or {}).get("action") or {}
    initializer = get_proxy_factory_initializer(top_level_action.get("input"))
    created_addresses = {
        (trace.get("result") or {}).get("address")
        for trace in traces
        if trace.get("type") == "create"
    } - {None}

    known_inputs: dict[tuple[int, ...], HexBytes] = {}
    # Inputs of the calls made by an `execTransaction` or `multiSend` with known input
    expected_inputs: dict[tuple[int, ...], bytes] = {}
    fixed_by_address: dict[tuple[int, ...], FilterTrace] = {}
    for trace_address in sorted_addresses:
        trace = traces_by_address[trace_address]
        action = trace.get("action") or {}
        if action.get("input") is None:
            # Not a call (create, suicide, reward)
            fixed_by_address[trace_address] = trace
            continue

        input_: HexBytes | None = None
        if not trace_address:
            input_ = HexBytes(action["input"])
        else:
            parent_address = trace_address[:-1]
            parent_action = (traces_by_address.get(parent_address) or {}).get(
                "action"
            ) or {}
            if trace_address in expected_inputs:
                input_ = HexBytes(expected_inputs[trace_address])
            elif (
                action.get("callType") == "delegatecall"
                and parent_address in known_inputs
                and action.get("from") == parent_action.get("to")
            ):
                input_ = known_inputs[parent_address]
            elif (
                initializer is not None
                and not parent_address
                and action.get("callType") == "call"
                and action.get("from") == top_level_action.get("to")
                and action.get("to") in created_addresses
            ):
                input_ = HexBytes(initializer)
                initializer = None  # Only the first call to the proxy

        if input_ is not None:
            known_inputs[trace_address] = input_
            if action.get("callType") == "delegatecall":
                expected_inputs.update(
                    assign_expected_calls(
                        input_, children_by_parent.get(trace_address, [])
                    )
                )
        else:
            input_ = HexBytes(b"")
            if (
                action.get("callType") == "delegatecall"
                and action.get("from") in safe_addresses
                and action.get("input")
            ):
                logger.warning(
                    "Unknown input of delegatecall from Safe %s in tx %s trace-address=%s, "
                    "it won't be decoded",
                    action.get("from"),
                    trace.get("transactionHash")
                    and HexBytes(trace["transactionHash"]).to_0x_hex(),
                    list(trace_address),
                )
        fixed_by_address[trace_address] = {
            **trace,
            "action": {**action, "input": input_},
        }
    return [
        fixed_by_address[tuple(trace.get("traceAddress") or [])] for trace in traces
    ]
