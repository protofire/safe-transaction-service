"""
Read access to pending (not executed) rows of Safes with a private queue: owner
ReadPermit and service key authentication, entitlement check and hiding of the rows.
"""

import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from functools import cached_property
from typing import Literal

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache as django_cache
from django.db.models import Model, Q, QuerySet
from django.http import Http404
from django.utils.cache import patch_cache_control, patch_vary_headers

from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from rest_framework import status
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from safe_eth.eth.eip712 import eip712_encode_hash
from safe_eth.eth.utils import fast_is_checksum_address
from safe_eth.safe.safe_signature import SafeSignature, SafeSignatureType

from safe_transaction_service.utils.ethereum import get_chain_id
from safe_transaction_service.utils.serializers import get_safe_owners

from .models import PrivateQueueMode
from .private_queue import HIDDEN_MODES, enforcement, get_private_queue_mode

logger = logging.getLogger(__name__)

READ_PERMIT_FIELDS = {"owner", "safe", "chainId", "expiry", "sig"}


@dataclass(frozen=True)
class ReadPrincipal:
    owner: ChecksumAddress | None = None
    safe: ChecksumAddress | None = None
    service: bool = False


def get_read_permit_hash(
    safe: ChecksumAddress, owner: ChecksumAddress, expiry: int, chain_id: int
) -> bytes:
    return eip712_encode_hash(
        {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                ],
                "ReadPermit": [
                    {"name": "safe", "type": "address"},
                    {"name": "owner", "type": "address"},
                    {"name": "expiry", "type": "uint256"},
                ],
            },
            "primaryType": "ReadPermit",
            "domain": {
                "name": settings.READ_PERMIT_DOMAIN_NAME,
                "version": "1",
                "chainId": chain_id,
            },
            "message": {"safe": safe, "owner": owner, "expiry": expiry},
        }
    )


def _is_service_key(token: str) -> bool:
    candidate = token.encode()
    return any(
        hmac.compare_digest(candidate, key.encode())
        for key in settings.TX_SERVICE_READ_SERVICE_KEYS
    )


def _parse_read_permit(token: str) -> ReadPrincipal | None:
    permit = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    if not isinstance(permit, dict) or set(permit) != READ_PERMIT_FIELDS:
        return None
    owner, safe = permit["owner"], permit["safe"]
    chain_id, expiry, sig = permit["chainId"], permit["expiry"], permit["sig"]
    if not (fast_is_checksum_address(owner) and fast_is_checksum_address(safe)):
        return None
    if type(chain_id) is not int or type(expiry) is not int or type(sig) is not str:
        return None
    if chain_id != get_chain_id():
        return None
    ttl = expiry - int(time.time())
    if ttl <= 0 or ttl > settings.READ_PERMIT_MAX_TTL_SECONDS:
        return None
    signature = HexBytes(sig)
    if len(signature) != 65:
        return None
    safe_signatures = SafeSignature.parse_signature(
        signature, get_read_permit_hash(safe, owner, expiry, chain_id)
    )
    # shortcut: EIP-1271 contract owners not supported, add on request
    if (
        len(safe_signatures) != 1
        or safe_signatures[0].signature_type != SafeSignatureType.EOA
        or safe_signatures[0].owner != owner
    ):
        return None
    return ReadPrincipal(owner=owner, safe=safe)


class OwnerPermitAuthentication(BaseAuthentication):
    """
    `Authorization: Bearer <credential>` where credential is a service key or a base64url
    encoded JSON ReadPermit. Fail-soft: a missing or invalid credential leaves the caller
    anonymous, it never causes 401/403. No Django user is created, the principal is
    available as `request.auth`.
    """

    keyword = "Bearer"

    def authenticate(self, request):
        try:
            parts = get_authorization_header(request).split()
            if len(parts) != 2 or parts[0].lower() != self.keyword.lower().encode():
                return None
            token = parts[1].decode()
            if _is_service_key(token):
                principal = ReadPrincipal(service=True)
            else:
                principal = _parse_read_permit(token)
        except Exception:  # Untrusted input, any failure means anonymous
            return None
        return (AnonymousUser(), principal) if principal else None


def _get_current_owners(safe: ChecksumAddress) -> list[ChecksumAddress]:
    cache_key = f"read_permit_owners:{safe}"
    owners = django_cache.get(cache_key)
    if owners is None:
        try:
            owners = get_safe_owners(safe)
        except ValidationError:
            return []  # Fail closed, do not cache the failure
        django_cache.set(cache_key, owners, settings.READ_PERMIT_OWNERS_CACHE_SECONDS)
    return owners


def is_entitled(request, safe: ChecksumAddress | None) -> bool:
    principal = request.auth
    if not isinstance(principal, ReadPrincipal):
        return False
    if principal.service:
        return True
    return principal.safe == safe and principal.owner in _get_current_owners(safe)


def get_weak_etag(results) -> str:
    return 'W/"' + hashlib.md5(str(results).encode()).hexdigest() + '"'


def patch_pending_tx_cache_headers(response):
    # The body depends on `Authorization`: shared caches (proxy, CDN) must not store it
    if enforcement() != "off":
        patch_vary_headers(response, ("Authorization",))
        patch_cache_control(response, private=True, no_store=True)
    return response


def private_queue_action(
    request, safe: ChecksumAddress
) -> Literal["show", "log", "hide"]:
    """
    :return: what to do with the pending rows of `safe` for the caller: `hide` them,
        only `log` that they would be hidden, or `show` them
    """
    mode = enforcement()
    if (
        mode == "off"
        or get_private_queue_mode(safe) not in HIDDEN_MODES
        or is_entitled(request, safe)
    ):
        return "show"
    return "hide" if mode == "enforce" else "log"


def log_would_hide(request, safe: ChecksumAddress, count: int) -> None:
    logger.info(
        "private_queue_would_hide",
        extra={
            "chainId": get_chain_id(),
            "safe": safe,
            "route": getattr(request.resolver_match, "route", None),
            "count": count,
        },
    )


def log_would_refuse(request, safe: ChecksumAddress) -> None:
    logger.info(
        "private_queue_would_refuse",
        extra={
            "chainId": get_chain_id(),
            "safe": safe,
            "route": getattr(request.resolver_match, "route", None),
            "count": 1,
        },
    )


def refuse_public_write(request, safe: ChecksumAddress) -> Response | None:
    """
    A Safe in `links` mode takes no proposals or confirmations through the public API,
    from any caller

    :return: 422 response if the write must be refused, `None` otherwise
    """
    mode = enforcement()
    if mode == "off" or get_private_queue_mode(safe) != PrivateQueueMode.LINKS.value:
        return None
    if mode == "log":
        log_would_refuse(request, safe)
        return None
    return Response(
        status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        data={"code": 1001, "message": "Public proposals are disabled for this Safe"},
    )


def hides_pending(request, safe: ChecksumAddress) -> bool:
    """
    For a single pending row of `safe`: `True` if it must look non-existent to the caller
    """
    action = private_queue_action(request, safe)
    if action == "log":
        log_would_hide(request, safe, 1)
    return action == "hide"


def context_hides_pending(context: dict, safe: ChecksumAddress) -> bool:
    """
    For a pending row looked up by a serializer: `True` if it must look non-existent to
    the caller of the request in the serializer `context`
    """
    request = context.get("request")
    return request is not None and hides_pending(request, safe)


def not_found(instance: Model) -> Http404:
    """
    :return: the same exception `get_object_or_404` raises for a missing row
    """
    return Http404(f"No {instance._meta.object_name} matches the given query.")


class PrivateQueueHeadersMixin:
    def finalize_response(self, request, response, *args, **kwargs):
        return patch_pending_tx_cache_headers(
            super().finalize_response(request, response, *args, **kwargs)
        )


class PrivateQueueQuerysetMixin(PrivateQueueHeadersMixin):
    """
    Hides the pending rows of a Safe with a private queue from non entitled callers.
    Hiding is applied to the queryset, so `count`, filters and pagination only see the
    visible rows. By default the Safe is the `address` url kwarg.
    """

    # Rows hidden from non entitled callers, `None` hides every row
    private_queue_pending_q: Q | None = Q(ethereum_tx=None)

    def get_private_queue_safe(self) -> ChecksumAddress | None:
        return self.kwargs["address"]

    def get_private_queue_pending(self, queryset: QuerySet) -> QuerySet:
        if self.private_queue_pending_q is None:
            return queryset
        return queryset.filter(self.private_queue_pending_q)

    @cached_property
    def private_queue_hides_pending(self) -> bool:
        # Skip the lookup of the Safe when nothing is hidden or logged
        if enforcement() == "off":
            return False
        safe = self.get_private_queue_safe()
        if safe is None:
            return False
        action = private_queue_action(self.request, safe)
        if action == "log":
            pending = self.get_private_queue_pending(self.get_queryset())
            log_would_hide(self.request, safe, pending.count())
        return action == "hide"

    def hide_private_queue_pending(self, queryset: QuerySet) -> QuerySet:
        if getattr(self, "swagger_fake_view", False) or not (
            self.private_queue_hides_pending
        ):
            return queryset
        if self.private_queue_pending_q is None:
            return queryset.none()
        return queryset.exclude(self.private_queue_pending_q)

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        return self.hide_private_queue_pending(super().filter_queryset(queryset))


class PrivateQueueDetailMixin(PrivateQueueHeadersMixin):
    """
    A non entitled caller gets the same 404 for a hidden pending row as for a missing one
    """

    def get_private_queue_pending_safe(self, instance) -> ChecksumAddress | None:
        """
        :return: Safe of `instance` if it is pending, `None` otherwise
        """
        return None if instance.ethereum_tx_id else instance.safe

    def get_object(self):
        instance = super().get_object()
        safe = self.get_private_queue_pending_safe(instance)
        if safe and hides_pending(self.request, safe):
            raise not_found(instance)
        return instance
