"""
Per-Safe private queue switch: mode lookup, hidden Safes filter and mode changes.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Literal

from django.conf import settings
from django.core.cache import cache as django_cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from safe_eth.eth.eip712 import eip712_encode_hash
from safe_eth.safe.safe_signature import SafeSignature, SafeSignatureType

from safe_transaction_service.events.services.queue_service import get_queue_service
from safe_transaction_service.safe_messages.models import SafeMessage
from safe_transaction_service.utils.ethereum import get_chain_id

from .models import MultisigTransaction, PrivateQueueMode, PrivateQueueSafe

logger = logging.getLogger(__name__)

PRIVATE_QUEUE_MODE_CACHE_SECONDS = 60
# Same window as the gateway: a mode switch signature is accepted for 10 minutes
PRIVATE_QUEUE_MAX_TIMESTAMP_DRIFT_SECONDS = 600
PRIVATE_QUEUE_UPDATED = "PRIVATE_QUEUE_UPDATED"
HIDDEN_MODES = (PrivateQueueMode.LINKS.value, PrivateQueueMode.SHARED.value)
PRIVATE_QUEUE_REPLACED_EVENT_TYPES = frozenset(
    {
        "PENDING_MULTISIG_TRANSACTION",
        "NEW_CONFIRMATION",
        "DELETED_MULTISIG_TRANSACTION",
        "MESSAGE_CREATED",
        "MESSAGE_CONFIRMATION",
    }
)

# Suppression relies on payloads being built synchronously in the signal handler
# (not in on_commit or Celery), while the context is set.
# Safes whose pending rows are being deleted by a mode switch. The mode row may already
# be `off` (and the mode cache stale) while deleting, so the mode cannot be used there
_safes_switching_off: ContextVar[frozenset[str]] = ContextVar(
    "private_queue_safes_switching_off", default=frozenset()
)


class StalePrivateQueueTimestamp(Exception):
    """The provided timestamp is not newer than the stored one"""


def _generation_key(safe: ChecksumAddress) -> str:
    return f"private_queue_mode_generation:{safe}"


def _cache_key(safe: ChecksumAddress, generation: int) -> str:
    return f"private_queue_mode:{safe}:{generation}"


def clear_private_queue_mode_cache(safe: ChecksumAddress) -> None:
    """
    Moves the Safe to a new cache generation. A reader that read the old mode from the
    database before the switch committed stores it under the old generation, which is
    not read anymore.
    """
    generation_key = _generation_key(safe)
    try:
        django_cache.incr(generation_key)
    except ValueError:
        django_cache.set(generation_key, 1, None)


def get_private_queue_mode(
    safe: ChecksumAddress,
) -> Literal["off", "links", "shared"]:
    # The generation must be read before the database
    generation = django_cache.get(_generation_key(safe), 0)
    cache_key = _cache_key(safe, generation)
    mode = django_cache.get(cache_key)
    if mode is None:
        mode = (
            PrivateQueueSafe.objects.filter(address=safe)
            .values_list("mode", flat=True)
            .first()
            or PrivateQueueMode.OFF.value
        )
        django_cache.set(cache_key, mode, PRIVATE_QUEUE_MODE_CACHE_SECONDS)
    return mode


def hidden_safes_q(field: str = "safe") -> Q:
    """
    :param field: Name of the model field holding the Safe address
    :return: `Q` matching rows of Safes with a private queue (`links` or `shared`)
    """
    return Q(
        **{
            f"{field}__in": PrivateQueueSafe.objects.filter(
                mode__in=HIDDEN_MODES
            ).values("address")
        }
    )


def enforcement() -> Literal["off", "log", "enforce"]:
    return settings.PRIVATE_QUEUE_ENFORCEMENT


@contextmanager
def _suppress_per_item_events(safe: ChecksumAddress) -> Iterator[None]:
    token = _safes_switching_off.set(_safes_switching_off.get() | {safe})
    try:
        yield
    finally:
        _safes_switching_off.reset(token)


def make_events_content_free(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    For Safes with a private queue (and enforcement `log` or `enforce`) replace pending, confirmation,
    delete and message events by one `PRIVATE_QUEUE_UPDATED` without transaction data.
    Other events (e.g. executed transactions) are returned unchanged.

    :param payloads: Payloads built for one instance, all with the same `address` and `chainId`
    :return: Payloads to publish
    """
    if enforcement() == "off":
        return payloads
    replaced = [
        payload
        for payload in payloads
        if payload.get("type") in PRIVATE_QUEUE_REPLACED_EVENT_TYPES
        and payload.get("address")
    ]
    if not replaced:
        return payloads
    safe = replaced[0]["address"]
    if safe in _safes_switching_off.get():
        # The switch to `off` sends a single event after commit
        return [payload for payload in payloads if payload not in replaced]
    if get_private_queue_mode(safe) not in HIDDEN_MODES:
        return payloads
    return [payload for payload in payloads if payload not in replaced] + [
        {
            "type": PRIVATE_QUEUE_UPDATED,
            "address": safe,
            "chainId": replaced[0]["chainId"],
        }
    ]


def _delete_pending(safe: ChecksumAddress, private_since: datetime | None) -> None:
    """
    Deletes the pending multisig transactions of the Safe and the messages created while
    its queue was private. Messages from before stay: they were public already and dapps
    may still verify them.
    """
    pending_txs = MultisigTransaction.objects.filter(safe=safe, ethereum_tx=None)
    messages = SafeMessage.objects.filter(safe=safe)
    if private_since:
        messages = messages.filter(created__gte=private_since)
    if enforcement() == "enforce":
        with _suppress_per_item_events(safe):
            pending_txs.delete()
            messages.delete()
    else:
        logger.info(
            "private_queue_would_delete safe=%s pending_txs=%d messages=%d",
            safe,
            pending_txs.count(),
            messages.count(),
        )


def _send_private_queue_updated(safe: ChecksumAddress) -> None:
    if settings.DISABLE_SERVICE_EVENTS:
        return
    get_queue_service().send_event(
        {
            "type": PRIVATE_QUEUE_UPDATED,
            "address": safe,
            "chainId": str(get_chain_id()),
        }
    )


def set_private_queue_mode(
    safe: ChecksumAddress,
    mode: str,
    updated_by: ChecksumAddress,
    timestamp: int,
    signature: str | bytes,
) -> PrivateQueueSafe:
    """
    Atomically store the mode of a Safe. Switching to `off`, or from `shared` to `links`,
    deletes the pending multisig transactions of the Safe and the messages created while
    it was private when enforcement is `enforce`.

    :raises StalePrivateQueueTimestamp: if `timestamp` is not greater than the stored one
    """
    with transaction.atomic():
        private_queue_safe, _ = (
            PrivateQueueSafe.objects.select_for_update().get_or_create(address=safe)
        )
        if timestamp <= private_queue_safe.signed_timestamp:
            raise StalePrivateQueueTimestamp(
                f"Timestamp {timestamp} is not newer than "
                f"{private_queue_safe.signed_timestamp}"
            )
        was_private = private_queue_safe.mode in HIDDEN_MODES
        was_shared = private_queue_safe.mode == PrivateQueueMode.SHARED
        private_since = private_queue_safe.enabled_at
        private_queue_safe.mode = mode
        private_queue_safe.updated_by = updated_by
        private_queue_safe.signature = HexBytes(signature)
        private_queue_safe.signed_timestamp = timestamp
        if mode == PrivateQueueMode.OFF:
            private_queue_safe.enabled_at = None
        elif not was_private:
            private_queue_safe.enabled_at = timezone.now()
        private_queue_safe.save()
        # In `links` mode nothing is kept on the server, as in `off`
        drops_queue = (mode == PrivateQueueMode.OFF and was_private) or (
            mode == PrivateQueueMode.LINKS and was_shared
        )
        if drops_queue:
            _delete_pending(safe, private_since)
    if drops_queue and enforcement() == "enforce":
        _send_private_queue_updated(safe)
    return private_queue_safe


def get_private_queue_mode_hash(
    safe: ChecksumAddress, mode: str, timestamp: int, chain_id: int
) -> bytes:
    """
    :return: EIP-712 hash of the mode switch the owner signs (the same as in the gateway)
    """
    return eip712_encode_hash(
        {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                ],
                "PrivateQueueMode": [
                    {"name": "safe", "type": "address"},
                    {"name": "mode", "type": "string"},
                    {"name": "timestamp", "type": "uint256"},
                ],
            },
            "primaryType": "PrivateQueueMode",
            "domain": {"name": "Private queue", "version": "1", "chainId": chain_id},
            "message": {"safe": safe, "mode": mode, "timestamp": timestamp},
        }
    )


def recover_private_queue_mode_signer(
    safe: ChecksumAddress, mode: str, timestamp: int, signature: bytes
) -> ChecksumAddress | None:
    """
    :return: the EOA that signed the mode switch, `None` if the signature is not a single
        EOA signature
    """
    safe_signatures = SafeSignature.parse_signature(
        signature, get_private_queue_mode_hash(safe, mode, timestamp, get_chain_id())
    )
    if (
        len(safe_signatures) != 1
        or safe_signatures[0].signature_type != SafeSignatureType.EOA
    ):
        return None
    return safe_signatures[0].owner


def is_fresh_timestamp(timestamp: int) -> bool:
    return (
        abs(int(timezone.now().timestamp()) - timestamp)
        <= PRIVATE_QUEUE_MAX_TIMESTAMP_DRIFT_SECONDS
    )
