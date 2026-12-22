"""
Classification of RPC node errors, so callers can react to why a request failed
"""

import re
from collections.abc import Iterator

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
