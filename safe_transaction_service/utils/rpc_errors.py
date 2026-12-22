"""
Classification of RPC node errors, so callers can react to why a request failed
"""

import json
import re
from collections.abc import Iterator
from enum import Enum

from web3.exceptions import BadResponseFormat


class RpcErrorKind(Enum):
    RANGE_TOO_LARGE = "range_too_large"
    RATE_LIMITED = "rate_limited"
    # Empty or invalid answer: send the same request again
    TRANSIENT = "transient"
    OTHER = "other"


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
        if isinstance(error, (BadResponseFormat, json.JSONDecodeError)):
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
