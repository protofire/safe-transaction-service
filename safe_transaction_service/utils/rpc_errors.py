"""
Classification of RPC node errors, so callers can react to why a request failed
"""

import json
import re
from collections.abc import Iterator
from enum import Enum

from web3.exceptions import BadResponseFormat, Web3RPCError


class RpcErrorKind(Enum):
    RANGE_TOO_LARGE = "range_too_large"
    RATE_LIMITED = "rate_limited"
    # Untrusted answer (empty or invalid body, node behind the range): send it again as is
    TRANSIENT = "transient"
    OTHER = "other"


class UntrustedResponseError(Exception):
    """
    A node answered, but its answer cannot be trusted
    """


# Node messages rejecting an `eth_getLogs` block range that state the maximum range accepted
RANGE_LIMIT_PATTERNS = (
    # requested block range too large: 500000 blocks, limit is 250000
    re.compile(r"range[^\n]*?limit is (\d+)", re.IGNORECASE),
    # query exceeds maxAllowedRange: 30000
    re.compile(r"maxAllowedRange:\s*(\d+)", re.IGNORECASE),
    # maximum blocks distance: 10000
    re.compile(r"maximum blocks distance:\s*(\d+)", re.IGNORECASE),
    # exceed maximum block range: 5000
    re.compile(r"exceed maximum block range:\s*(\d+)", re.IGNORECASE),
    # eth_getLogs block range too large, range: 138001, max: 100000
    re.compile(r"range: \d+, max: (\d+)", re.IGNORECASE),
)
RATE_LIMIT_PATTERN = re.compile(
    r"rate.?limit|too many requests|request limit exceeded|-32016", re.IGNORECASE
)
# Node messages rejecting a JSON-RPC batch for its size: too many calls or too large an answer
BATCH_TOO_LARGE_PATTERN = re.compile(
    # The batch response was too large / Request Entity Too Large / Payload Too Large
    r"(batch|response|payload|entity)[^\n]*too (large|big)"
    # too many RPC calls in batch request
    r"|too many[^\n]*\bin batch"
    # batch size limit exceeded / exceeds max batch size
    r"|batch (size|limit)[^\n]*exceed|exceed[^\n]*batch",
    re.IGNORECASE,
)


def _exception_chain(exception: BaseException | None) -> Iterator[BaseException]:
    seen = set()
    while exception is not None and id(exception) not in seen:
        seen.add(id(exception))
        yield exception
        exception = exception.__cause__ or exception.__context__


def is_batch_too_large(exception: BaseException) -> bool:
    """
    :param exception: error raised sending a JSON-RPC batch, possibly wrapping the original one
    :return: `True` if the node rejected the batch for its size (number of calls or size of the
        answer, HTTP 413), so smaller batches may work
    """
    for error in _exception_chain(exception):
        response = getattr(error, "response", None)
        if getattr(response, "status_code", None) == 413:
            return True
        if BATCH_TOO_LARGE_PATTERN.search(str(error)):
            return True
    return False


def classify_rpc_error(exception: BaseException) -> tuple[RpcErrorKind, int | None]:
    """
    :param exception: error raised querying the node, possibly wrapping the original one
    :return: kind of error and, for `RANGE_TOO_LARGE`, the maximum range if the node states it
    """
    for error in _exception_chain(exception):
        if isinstance(
            error, (UntrustedResponseError, BadResponseFormat, json.JSONDecodeError)
        ):
            return RpcErrorKind.TRANSIENT, None
        response = getattr(error, "response", None)
        if getattr(response, "status_code", None) == 429:
            return RpcErrorKind.RATE_LIMITED, None
        message = str(error)
        if RATE_LIMIT_PATTERN.search(message):
            return RpcErrorKind.RATE_LIMITED, None
        for pattern in RANGE_LIMIT_PATTERNS:
            if match := pattern.search(message):
                return RpcErrorKind.RANGE_TOO_LARGE, int(match.group(1))
    return RpcErrorKind.OTHER, None


def is_retriable_as_is(exception: BaseException) -> bool:
    """
    :return: `True` if the same request may work when sent again (throttling or an untrusted
        answer)
    """
    kind, _ = classify_rpc_error(exception)
    return kind in (RpcErrorKind.RATE_LIMITED, RpcErrorKind.TRANSIENT)


def is_batch_rejected(exception: BaseException) -> bool:
    """
    :param exception: error raised sending a JSON-RPC batch through web3
    :return: `True` if the node refused the request for being a batch: one error object for the
        whole batch (e.g. -32600 "batch not supported") or an HTTP 4xx status. `False` for
        rate limits, untrusted answers, timeouts, connection errors and 5xx
    """
    if classify_rpc_error(exception)[0] != RpcErrorKind.OTHER:
        return False
    if isinstance(exception, Web3RPCError):
        # The error for one of the batched calls has its `id`
        return (exception.rpc_response or {}).get("id") is None
    status_code = getattr(getattr(exception, "response", None), "status_code", None)
    return status_code is not None and 400 <= status_code < 500 and status_code != 408
