import re
from collections.abc import Iterator

from django.test import override_settings
from django.urls import URLPattern, URLResolver, get_resolver, resolve
from django.urls.exceptions import Resolver404

from eth_account import Account
from hexbytes import HexBytes
from rest_framework.test import APITestCase
from safe_eth.util.util import to_0x_hex_str

from .factories import SafeContractFactory, SafeLastStatusFactory
from .test_private_queue_hiding import (
    SERVICE_AUTHORIZATION,
    SERVICE_KEY,
    PrivateQueueFixturesMixin,
)

# Patterns that cannot be filled to reach pending rows, with the reason
SKIPPED_PATTERNS: dict[str, str] = {}

# Patterns the service key must see pending rows on: proves the URLs are filled right
ENTITLED_LEAK_PATTERNS = {
    "api/v1/safes/<str:address>/multisig-transactions/",
    "api/v2/safes/<str:address>/multisig-transactions/",
    "api/v1/multisig-transactions/<str:safe_tx_hash>/",
    "api/v2/multisig-transactions/<str:safe_tx_hash>/",
    "api/v1/multisig-transactions/<str:safe_tx_hash>/confirmations/",
    "api/v1/messages/<str:message_hash>/",
    "api/v1/safes/<str:address>/messages/",
    "api/v1/safe-operations/<str:safe_operation_hash>/",
    "api/v1/safe-operations/<str:safe_operation_hash>/confirmations/",
    "api/v1/safes/<str:address>/safe-operations/",
    "api/v1/user-operations/<str:user_operation_hash>/",
    "api/v1/safes/<str:address>/user-operations/",
}

QUERY_STRINGS = ("", "?trusted=False&executed=False&queued=True&limit=200")

ROUTE_PARAM = re.compile(r"<(?:\w+:)?(\w+)>")
REGEX_GROUP_START = re.compile(r"\(\?P<(\w+)>")


def walk_patterns(patterns, prefix: str = "") -> Iterator[tuple[str, URLPattern]]:
    for pattern in patterns:
        key = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from walk_patterns(pattern.url_patterns, key)
        else:
            yield key, pattern


def closing_parenthesis(text: str, start: int) -> int:
    """
    :return: index of the parenthesis closing the one at `start`
    """
    depth, index = 0, start
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 1  # Skip the escaped character
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    raise ValueError(f"Unbalanced parenthesis in {text}")


def fill_regex(key: str, values: dict[str, str]) -> str:
    while (start := key.find("(?:")) != -1:  # Optional groups are left out
        end = closing_parenthesis(key, start)
        if key[end + 1 : end + 2] != "?":
            raise ValueError(f"Mandatory non capturing group in {key}")
        key = key[:start] + key[end + 2 :]
    while match := REGEX_GROUP_START.search(key):
        end = closing_parenthesis(key, match.start())
        key = key[: match.start()] + values[match.group(1)] + key[end + 1 :]
    return key.replace("^", "").replace("$", "").replace("\\", "")


def fill_pattern(key: str, values: dict[str, str]) -> str:
    """
    :raises KeyError: for a parameter without a value
    """
    url = fill_regex(key, values)
    return "/" + ROUTE_PARAM.sub(lambda match: values[match.group(1)], url)


@override_settings(
    PRIVATE_QUEUE_ENFORCEMENT="enforce", TX_SERVICE_READ_SERVICE_KEYS=[SERVICE_KEY]
)
class TestPrivateQueueRouter(PrivateQueueFixturesMixin, APITestCase):
    pending_nonces = (7349, 7350)

    def setUp(self):
        super().setUp()
        self.make_private()
        # Indexed Safe, so Safe info, balances, creation and export answer 200
        SafeContractFactory(address=self.safe_address)
        SafeLastStatusFactory(
            address=self.safe_address, owners=[self.owner.address], threshold=1, nonce=0
        )

    def url_values(self) -> dict[str, str]:
        pending_hash = self.pending_tx.safe_tx_hash
        return {
            "address": self.safe_address,
            "safe_tx_hash": pending_hash,
            "message_hash": self.message.message_hash,
            "safe_operation_hash": self.pending_safe_operation.hash,
            "user_operation_hash": self.pending_safe_operation.user_operation.hash,
            "delegate_address": Account.create().address,
            "transfer_id": "i" + pending_hash[2:] + "0",
            "module_transaction_id": "i" + pending_hash[2:] + "0",
            "object_id": pending_hash,
            "content_type_id": "1",
            "id": "1",
            "app_label": "history",
            "url": "private-queue-leak-test/",
        }

    def leaks(self, body: str) -> list[str]:
        body = body.lower()
        tokens = [
            self.message.message_hash,
            self.pending_safe_operation.hash,
            self.pending_safe_operation.user_operation.hash,
            to_0x_hex_str(HexBytes(self.pending_confirmation.signature)),
            to_0x_hex_str(HexBytes(self.pending_safe_operation_confirmation.signature)),
        ]
        for pending_tx in self.pending_txs:
            tokens += [pending_tx.safe_tx_hash, pending_tx.to]
        found = [token for token in tokens if token[2:].lower() in body]
        found += [
            f"nonce {nonce}"
            for nonce in self.pending_nonces
            if re.search(rf'"nonce"\s*:\s*"?{nonce}\b', body)
        ]
        return found

    def get_urls(self) -> dict[str, str]:
        values = self.url_values()
        urls, unknown = {}, []
        for key, pattern in walk_patterns(get_resolver().url_patterns):
            if key in SKIPPED_PATTERNS:
                continue
            try:
                url = fill_pattern(key, values)
                if resolve(url.split("?")[0]).func != pattern.callback:
                    raise Resolver404(url)
            except (KeyError, ValueError, Resolver404) as exc:
                unknown.append(f"{key} ({exc!r})")
                continue
            urls[key] = url
        self.assertEqual(
            unknown, [], "Fill these patterns or add them to SKIPPED_PATTERNS"
        )
        return urls

    def test_skipped_patterns_exist(self):
        keys = {key for key, _ in walk_patterns(get_resolver().url_patterns)}
        self.assertLessEqual(set(SKIPPED_PATTERNS), keys)
        self.assertLessEqual(ENTITLED_LEAK_PATTERNS, keys)

    def test_no_get_route_leaks_hidden_pending_tx(self):
        urls = self.get_urls()
        self.remove_view_cache()
        # The service key goes first, so any view cache holds its full responses
        entitled_leaks = {
            key
            for key, url in urls.items()
            for query in QUERY_STRINGS
            if self.leaks(self.get(url + query, SERVICE_AUTHORIZATION).content.decode())
        }
        self.assertLessEqual(ENTITLED_LEAK_PATTERNS, entitled_leaks)

        anonymous_leaks = {}
        for url in urls.values():
            for query in QUERY_STRINGS:
                response = self.get(url + query)
                if found := self.leaks(response.content.decode()):
                    anonymous_leaks[url + query] = found
        self.assertEqual(anonymous_leaks, {})
