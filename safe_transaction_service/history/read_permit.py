"""
Read access to pending (not executed) rows of Safes with a private queue: service key
authentication, entitlement check and hiding of the rows.
"""

import hashlib
import hmac
import logging
from dataclasses import dataclass
from functools import cached_property
from typing import Literal

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db.models import Model, Q, QuerySet
from django.http import Http404
from django.utils.cache import patch_cache_control, patch_vary_headers

from eth_typing import ChecksumAddress
from rest_framework import status
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.response import Response

from safe_transaction_service.utils.ethereum import get_chain_id

from .models import PrivateQueueMode
from .private_queue import HIDDEN_MODES, enforcement, get_private_queue_mode

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReadPrincipal:
    service: bool = False


def _is_service_key(token: str) -> bool:
    candidate = token.encode()
    return any(
        hmac.compare_digest(candidate, key.encode())
        for key in settings.TX_SERVICE_READ_SERVICE_KEYS
    )


class ServiceKeyAuthentication(BaseAuthentication):
    """
    `Authorization: Bearer <service key>`. Fail-soft: a missing or invalid key leaves the
    caller anonymous, it never causes 401/403. No Django user is created, the principal
    is available as `request.auth`.
    """

    keyword = "Bearer"

    def authenticate(self, request):
        try:
            parts = get_authorization_header(request).split()
            if len(parts) != 2 or parts[0].lower() != self.keyword.lower().encode():
                return None
            if not _is_service_key(parts[1].decode()):
                return None
        except Exception:  # Untrusted input, any failure means anonymous
            return None
        return AnonymousUser(), ReadPrincipal(service=True)


def is_entitled(request, safe: ChecksumAddress | None) -> bool:
    principal = request.auth
    return isinstance(principal, ReadPrincipal) and principal.service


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


def refuse_unentitled_write(request, safe: ChecksumAddress) -> Response | None:
    """
    A Safe in `links` mode takes messages, message signatures and 4337 operations only
    through the gateway (service key), which lets only owners write them

    :return: 422 response if the write must be refused, `None` otherwise
    """
    if is_entitled(request, safe):
        return None
    return refuse_public_write(request, safe)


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
