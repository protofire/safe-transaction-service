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
from logging import getLogger

from eth_abi import decode as decode_abi
from eth_abi.exceptions import DecodingError
from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from web3.types import FilterTrace

logger = getLogger(__name__)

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

    :param traces: Traces of a single transaction, parents before children
    :param safe_addresses: Safes whose emptied `delegatecall` inputs are logged
    :return: Copy of the traces with the unknown internal call inputs emptied
    """
    traces_by_address = {
        tuple(trace.get("traceAddress") or []): trace for trace in traces
    }
    top_level = traces_by_address.get(())
    top_level_action = (top_level or {}).get("action") or {}
    initializer = get_proxy_factory_initializer(top_level_action.get("input"))
    created_addresses = {
        (trace.get("result") or {}).get("address")
        for trace in traces
        if trace.get("type") == "create"
    } - {None}

    known_inputs: dict[tuple[int, ...], HexBytes] = {}
    fixed_traces: list[FilterTrace] = []
    for trace in traces:
        action = trace.get("action") or {}
        trace_address = tuple(trace.get("traceAddress") or [])
        if action.get("input") is None:
            # Not a call (create, suicide, reward)
            fixed_traces.append(trace)
            continue

        input_: HexBytes | None = None
        if not trace_address:
            input_ = HexBytes(action["input"])
        else:
            parent_address = trace_address[:-1]
            parent_action = (traces_by_address.get(parent_address) or {}).get(
                "action"
            ) or {}
            if (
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
        fixed_traces.append({**trace, "action": {**action, "input": input_}})
    return fixed_traces
