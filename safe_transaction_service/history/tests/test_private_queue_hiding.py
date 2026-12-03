from django.db import transaction
from django.test import override_settings
from django.urls import reverse

from eth_account import Account
from rest_framework import status
from rest_framework.test import APITestCase
from safe_eth.eth.utils import fast_keccak_text
from safe_eth.safe.tests.safe_test_case import SafeTestCaseMixin
from safe_eth.util.util import to_0x_hex_str

from ...account_abstraction.tests.factories import (
    SafeOperationConfirmationFactory,
    SafeOperationFactory,
)
from ...safe_messages.tests.factories import (
    SafeMessageConfirmationFactory,
    SafeMessageFactory,
)
from ..cache import CacheSafeTxsView
from ..models import PrivateQueueSafe
from .factories import MultisigConfirmationFactory, MultisigTransactionFactory
from .test_read_permit import build_permit_token

SERVICE_KEY = "service-key"
SERVICE_AUTHORIZATION = f"Bearer {SERVICE_KEY}"
LOGGER_NAME = "safe_transaction_service.history.read_permit"
VERSIONS = ("v1", "v2")
FAKE_SIGNATURE = "0x" + "11" * 65


def random_hash(text: str) -> str:
    return to_0x_hex_str(fast_keccak_text(text))


class PrivateQueueFixturesMixin(SafeTestCaseMixin):
    """
    A Safe with one owner, one executed and two pending multisig transactions,
    a message and pending and executed 4337 operations
    """

    pending_nonces = (1, 2)

    def setUp(self):
        super().setUp()
        self.owner = Account.create()
        self.safe_address = self.deploy_test_safe(owners=[self.owner.address]).address
        self.chain_id = self.ethereum_client.get_chain_id()
        self.executed_tx = MultisigTransactionFactory(
            safe=self.safe_address, nonce=0, value=0, trusted=True
        )
        self.pending_txs = [
            MultisigTransactionFactory(
                safe=self.safe_address,
                ethereum_tx=None,
                nonce=nonce,
                value=7,
                trusted=True,
            )
            for nonce in self.pending_nonces
        ]
        self.pending_tx = self.pending_txs[0]
        self.pending_confirmation = MultisigConfirmationFactory(
            multisig_transaction=self.pending_tx, force_sign_with_account=self.owner
        )
        self.message = SafeMessageFactory(safe=self.safe_address)
        SafeMessageConfirmationFactory(safe_message=self.message)
        self.pending_safe_operation = SafeOperationFactory(
            user_operation__sender=self.safe_address,
            user_operation__ethereum_tx=None,
        )
        self.pending_safe_operation_confirmation = SafeOperationConfirmationFactory(
            safe_operation=self.pending_safe_operation
        )
        self.executed_safe_operation = SafeOperationFactory(
            user_operation__sender=self.safe_address
        )

    def make_private(self, mode: str = "shared") -> None:
        PrivateQueueSafe.objects.update_or_create(
            address=self.safe_address, defaults={"mode": mode}
        )

    def owner_permit(self) -> str:
        return "Bearer " + build_permit_token(
            self.owner, self.owner.address, self.safe_address, self.chain_id
        )

    def remove_view_cache(self) -> None:
        for cache_tag in (
            CacheSafeTxsView.LIST_MULTISIGTRANSACTIONS_VIEW_CACHE_KEY,
            CacheSafeTxsView.LIST_MODULETRANSACTIONS_VIEW_CACHE_KEY,
            CacheSafeTxsView.LIST_TRANSFERS_VIEW_CACHE_KEY,
        ):
            CacheSafeTxsView(cache_tag, self.safe_address).remove_cache()

    def get(self, url: str, authorization: str | None = None, **kwargs):
        headers = {"Authorization": authorization} if authorization else {}
        return self.client.get(url, headers=headers, **kwargs)


@override_settings(
    PRIVATE_QUEUE_ENFORCEMENT="enforce", TX_SERVICE_READ_SERVICE_KEYS=[SERVICE_KEY]
)
class TestPrivateQueueHiding(PrivateQueueFixturesMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.make_private()

    def list_url(self, version: str) -> str:
        return reverse(
            f"{version}:history:multisig-transactions", args=(self.safe_address,)
        )

    def detail_url(self, version: str, safe_tx_hash: str) -> str:
        return reverse(f"{version}:history:multisig-transaction", args=(safe_tx_hash,))

    def confirmations_url(self, safe_tx_hash: str) -> str:
        return reverse(
            "v1:history:multisig-transaction-confirmations", args=(safe_tx_hash,)
        )

    def assert_like_missing(self, response, missing_response, hidden_id, missing_id):
        self.assertEqual(response.status_code, missing_response.status_code)
        self.assertEqual(
            response.content.replace(hidden_id.encode(), b"<id>"),
            missing_response.content.replace(missing_id.encode(), b"<id>"),
        )

    def assert_headers(self, response):
        self.assertIn("authorization", response["Vary"].lower())
        cache_control = {
            value.strip() for value in response["Cache-Control"].lower().split(",")
        }
        self.assertLessEqual({"private", "no-store"}, cache_control)

    def test_anonymous_list_has_no_pending_rows_and_count_excludes_them(self):
        for version in VERSIONS:
            with self.subTest(version=version):
                for response in (
                    self.get(self.list_url(version)),
                    self.client.head(self.list_url(version)),
                    self.get(self.list_url(version), "Bearer garbage"),
                ):
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertEqual(response.data["count"], 1)
                    self.assertEqual(response.data["count_unique_nonce"], 1)
                    self.assertEqual(
                        [row["safe_tx_hash"] for row in response.data["results"]],
                        [self.executed_tx.safe_tx_hash],
                    )
                    self.assert_headers(response)

    def test_anonymous_filters_do_not_match_hidden_rows(self):
        for version in VERSIONS:
            for query in (
                {"nonce": self.pending_tx.nonce},
                {"to": self.pending_tx.to},
                {"value__gt": 0},
                {"safe_tx_hash": self.pending_tx.safe_tx_hash},
                {"executed": False},
            ):
                with self.subTest(version=version, query=query):
                    url = self.list_url(version)
                    response = self.get(url, data=query)
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertEqual(response.data["count"], 0)
                    self.assertEqual(response.data["results"], [])
                    response = self.get(url, SERVICE_AUTHORIZATION, data=query)
                    self.assertGreaterEqual(response.data["count"], 1)

    def test_anonymous_detail_confirmations_delete_return_404_like_missing(self):
        hidden = self.pending_tx.safe_tx_hash
        missing = random_hash("missing")
        for version in VERSIONS:
            with self.subTest(version=version):
                missing_response = self.get(self.detail_url(version, missing))
                self.assertEqual(
                    missing_response.status_code, status.HTTP_404_NOT_FOUND
                )
                response = self.get(self.detail_url(version, hidden))
                self.assert_like_missing(response, missing_response, hidden, missing)
                self.assert_headers(response)
                for body in ({"signature": FAKE_SIGNATURE}, {}):
                    missing_response = self.client.delete(
                        self.detail_url(version, missing), body, format="json"
                    )
                    response = self.client.delete(
                        self.detail_url(version, hidden), body, format="json"
                    )
                    self.assert_like_missing(
                        response, missing_response, hidden, missing
                    )

        missing_response = self.get(self.confirmations_url(missing))
        response = self.get(self.confirmations_url(hidden))
        self.assert_like_missing(response, missing_response, hidden, missing)
        self.assertEqual(response.data["count"], 0)
        for body in ({"signature": FAKE_SIGNATURE}, {}):
            missing_response = self.client.post(
                self.confirmations_url(missing), body, format="json"
            )
            response = self.client.post(
                self.confirmations_url(hidden), body, format="json"
            )
            self.assert_like_missing(response, missing_response, hidden, missing)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_service_key_and_owner_permit_see_everything(self):
        for authorization in (SERVICE_AUTHORIZATION, self.owner_permit()):
            for version in VERSIONS:
                with self.subTest(version=version, authorization=authorization[:20]):
                    response = self.get(self.list_url(version), authorization)
                    self.assertEqual(response.data["count"], 3)
                    self.assertEqual(response.data["count_unique_nonce"], 3)
                    response = self.get(
                        self.detail_url(version, self.pending_tx.safe_tx_hash),
                        authorization,
                    )
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertFalse(response.data["is_executed"])
            response = self.get(
                self.confirmations_url(self.pending_tx.safe_tx_hash), authorization
            )
            self.assertEqual(response.data["count"], 1)

    def test_other_safe_permit_and_non_owner_permit_are_anonymous(self):
        other_owner = Account.create()
        other_safe = self.deploy_test_safe(owners=[other_owner.address]).address
        non_owner = Account.create()
        for authorization in (
            "Bearer "
            + build_permit_token(
                other_owner, other_owner.address, other_safe, self.chain_id
            ),
            "Bearer "
            + build_permit_token(
                non_owner, non_owner.address, self.safe_address, self.chain_id
            ),
        ):
            for version in VERSIONS:
                with self.subTest(version=version):
                    response = self.get(self.list_url(version), authorization)
                    self.assertEqual(response.data["count"], 1)

    def test_executed_rows_unchanged_for_private_safe(self):
        executed = self.executed_tx.safe_tx_hash
        for version in VERSIONS:
            with self.subTest(version=version):
                response = self.get(self.detail_url(version, executed))
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    response.content,
                    self.get(
                        self.detail_url(version, executed), SERVICE_AUTHORIZATION
                    ).content,
                )
                anonymous_row = self.get(self.list_url(version)).data["results"][0]
                service_rows = self.get(
                    self.list_url(version), SERVICE_AUTHORIZATION
                ).data["results"]
                self.assertIn(anonymous_row, service_rows)

    def test_mode_links_hides_too(self):
        self.make_private("links")
        self.assertEqual(self.get(self.list_url("v2")).data["count"], 1)
        self.make_private("off")
        self.remove_view_cache()
        self.assertEqual(self.get(self.list_url("v2")).data["count"], 3)

    def test_messages_hidden(self):
        list_url = reverse("v1:safe_messages:safe-messages", args=(self.safe_address,))
        response = self.get(list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 0)
        self.assert_headers(response)
        self.assertEqual(self.get(list_url, SERVICE_AUTHORIZATION).data["count"], 1)

        hidden = self.message.message_hash
        missing = random_hash("missing-message")
        detail = reverse("v1:safe_messages:message", args=(hidden,))
        missing_detail = reverse("v1:safe_messages:message", args=(missing,))
        response = self.get(detail)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assert_like_missing(response, self.get(missing_detail), hidden, missing)
        self.assertEqual(
            self.get(detail, SERVICE_AUTHORIZATION).status_code, status.HTTP_200_OK
        )

        for body in ({"signature": FAKE_SIGNATURE}, {}):
            response = self.client.post(
                reverse("v1:safe_messages:signatures", args=(hidden,)),
                body,
                format="json",
            )
            missing_response = self.client.post(
                reverse("v1:safe_messages:signatures", args=(missing,)),
                body,
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
            self.assert_like_missing(response, missing_response, hidden, missing)

    def test_safe_operations_hidden(self):
        executed = self.executed_safe_operation
        for name, key in (
            ("safe-operations", "safe_operation_hash"),
            ("user-operations", "user_operation_hash"),
        ):
            with self.subTest(name=name):
                url = reverse(
                    f"v1:account_abstraction:{name}", args=(self.safe_address,)
                )
                response = self.get(url)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["count"], 1)
                self.assertEqual(
                    response.data["results"][0][key],
                    executed.hash
                    if key == "safe_operation_hash"
                    else executed.user_operation.hash,
                )
                self.assert_headers(response)
                self.assertEqual(self.get(url, SERVICE_AUTHORIZATION).data["count"], 2)

        missing = random_hash("missing-operation")
        for name, hidden in (
            ("safe-operation", self.pending_safe_operation.hash),
            ("safe-operation-confirmations", self.pending_safe_operation.hash),
            ("user-operation", self.pending_safe_operation.user_operation.hash),
        ):
            with self.subTest(name=name):
                url = reverse(f"v1:account_abstraction:{name}", args=(hidden,))
                missing_url = reverse(f"v1:account_abstraction:{name}", args=(missing,))
                self.assert_like_missing(
                    self.get(url), self.get(missing_url), hidden, missing
                )
                self.assertEqual(
                    self.get(url, SERVICE_AUTHORIZATION).status_code,
                    status.HTTP_200_OK,
                )
        executed_url = reverse(
            "v1:account_abstraction:safe-operation", args=(executed.hash,)
        )
        self.assertEqual(self.get(executed_url).status_code, status.HTTP_200_OK)

        hidden = self.pending_safe_operation.hash
        for body in ({"signature": FAKE_SIGNATURE}, {}):
            response = self.client.post(
                reverse(
                    "v1:account_abstraction:safe-operation-confirmations",
                    args=(hidden,),
                ),
                body,
                format="json",
            )
            missing_response = self.client.post(
                reverse(
                    "v1:account_abstraction:safe-operation-confirmations",
                    args=(missing,),
                ),
                body,
                format="json",
            )
            self.assert_like_missing(response, missing_response, hidden, missing)

    def test_view_cache_does_not_serve_owner_response_to_anonymous(self):
        with override_settings(CACHE_VIEW_DEFAULT_TIMEOUT=60):
            for version in VERSIONS:
                with self.subTest(version=version):
                    self.remove_view_cache()
                    url = self.list_url(version)
                    self.assertEqual(
                        self.get(url, SERVICE_AUTHORIZATION).data["count"], 3
                    )
                    response = self.get(url)
                    self.assertEqual(response.data["count"], 1)
                    self.assertNotIn(
                        self.pending_tx.safe_tx_hash, response.content.decode()
                    )
                    self.assertEqual(
                        self.get(url, SERVICE_AUTHORIZATION).data["count"], 3
                    )

    def test_view_cache_built_under_log_is_not_served_under_enforce(self):
        with override_settings(CACHE_VIEW_DEFAULT_TIMEOUT=60):
            for version in VERSIONS:
                with self.subTest(version=version):
                    self.remove_view_cache()
                    url = self.list_url(version)
                    with override_settings(PRIVATE_QUEUE_ENFORCEMENT="log"):
                        self.assertEqual(self.get(url).data["count"], 3)
                    response = self.get(url)
                    self.assertEqual(response.data["count"], 1)
                    self.assertNotIn(
                        self.pending_tx.safe_tx_hash, response.content.decode()
                    )

    def test_view_cache_is_cleared_when_mode_changes(self):
        self.make_private("off")
        self.remove_view_cache()
        url = self.list_url("v2")
        self.assertEqual(self.get(url).data["count"], 3)  # Cached for the anonymous
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                self.make_private("shared")
        self.assertEqual(self.get(url).data["count"], 1)

    def test_log_mode_hides_nothing_and_logs(self):
        with override_settings(PRIVATE_QUEUE_ENFORCEMENT="log"):
            self.remove_view_cache()
            with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
                response = self.get(self.list_url("v2"))
                self.assertEqual(response.data["count"], 3)
                self.assertEqual(response.data["count_unique_nonce"], 3)
                response = self.get(self.detail_url("v2", self.pending_tx.safe_tx_hash))
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assert_headers(response)
                response = self.get(
                    reverse("v1:safe_messages:safe-messages", args=(self.safe_address,))
                )
                self.assertEqual(response.data["count"], 1)
        records = [
            record
            for record in logs.records
            if record.getMessage() == "private_queue_would_hide"
        ]
        self.assertEqual(len(records), 3)
        self.assertEqual([record.count for record in records], [2, 1, 1])
        for record in records:
            self.assertEqual(record.safe, self.safe_address)
            self.assertEqual(record.chainId, self.chain_id)
            self.assertTrue(record.route)
        output = "".join(logs.output).lower()
        for pending_tx in self.pending_txs:
            self.assertNotIn(pending_tx.safe_tx_hash[2:].lower(), output)
            self.assertNotIn(pending_tx.to[2:].lower(), output)


class TestPublicSafeUnchanged(PrivateQueueFixturesMixin, APITestCase):
    def urls(self) -> list[str]:
        pending_hash = self.pending_tx.safe_tx_hash
        urls = [
            reverse(
                "v1:history:multisig-transaction-confirmations", args=(pending_hash,)
            ),
            reverse("v1:safe_messages:safe-messages", args=(self.safe_address,)),
            reverse("v1:safe_messages:message", args=(self.message.message_hash,)),
            reverse(
                "v1:account_abstraction:safe-operations", args=(self.safe_address,)
            ),
            reverse(
                "v1:account_abstraction:user-operations", args=(self.safe_address,)
            ),
            reverse(
                "v1:account_abstraction:safe-operation",
                args=(self.pending_safe_operation.hash,),
            ),
            reverse(
                "v1:account_abstraction:safe-operation-confirmations",
                args=(self.pending_safe_operation.hash,),
            ),
            reverse(
                "v1:account_abstraction:user-operation",
                args=(self.pending_safe_operation.user_operation.hash,),
            ),
        ]
        for version in VERSIONS:
            urls += [
                reverse(
                    f"{version}:history:multisig-transactions",
                    args=(self.safe_address,),
                ),
                reverse(
                    f"{version}:history:multisig-transaction", args=(pending_hash,)
                ),
            ]
        return urls

    def test_public_safe_unchanged(self):
        PrivateQueueSafe.objects.create(address=Account.create().address, mode="shared")
        for url in self.urls():
            for query in ({}, {"executed": False}):
                with self.subTest(url=url, query=query):
                    self.remove_view_cache()
                    production = self.get(url, data=query)
                    self.assertEqual(production.status_code, status.HTTP_200_OK)
                    for enforcement in ("log", "enforce"):
                        with override_settings(PRIVATE_QUEUE_ENFORCEMENT=enforcement):
                            self.remove_view_cache()
                            response = self.get(url, data=query)
                            self.assertEqual(
                                response.status_code, production.status_code
                            )
                            self.assertEqual(response.content, production.content)

    def test_public_safe_with_off_record_unchanged(self):
        PrivateQueueSafe.objects.create(address=self.safe_address, mode="off")
        self.test_public_safe_unchanged()
