import base64
import json
from unittest import mock

from django.test import override_settings
from django.urls import reverse

from eth_account import Account
from hexbytes import HexBytes
from rest_framework import status
from rest_framework.test import APIRequestFactory, APITestCase
from safe_eth.eth.utils import fast_keccak_text
from safe_eth.safe.tests.safe_test_case import SafeTestCaseMixin
from safe_eth.util.util import to_0x_hex_str

from ...events.services.queue_service import QueueService
from ..models import MultisigConfirmation, MultisigTransaction
from ..read_permit import (
    ReadPrincipal,
    ServiceKeyAuthentication,
    is_entitled,
)
from ..services.event_service import build_event_payload
from .factories import MultisigConfirmationFactory, MultisigTransactionFactory

ERC20_TRANSFER = HexBytes(
    "0xa9059cbb" + "00" * 12 + "11" * 20 + "00" * 31 + "2a"  # amount = 42
)


class TestServiceKeyAuthentication(APITestCase):
    def authenticate(self, authorization: str | None):
        headers = {"HTTP_AUTHORIZATION": authorization} if authorization else {}
        request = APIRequestFactory().get("/", **headers)
        return ServiceKeyAuthentication().authenticate(request)

    def test_service_key(self):
        self.assertIsNone(self.authenticate("Bearer service-key"))
        with override_settings(TX_SERVICE_READ_SERVICE_KEYS=["service-key"]):
            user, principal = self.authenticate("Bearer service-key")
            self.assertFalse(user.is_authenticated)
            self.assertEqual(principal, ReadPrincipal(service=True))
            self.assertIsNone(self.authenticate("Bearer service-key-2"))

    @override_settings(TX_SERVICE_READ_SERVICE_KEYS=["service-key"])
    def test_other_credentials_are_anonymous(self):
        signer = Account.create()
        # A former owner read permit is not a credential anymore
        permit = base64.urlsafe_b64encode(
            json.dumps(
                {
                    "owner": signer.address,
                    "safe": Account.create().address,
                    "chainId": 1,
                    "expiry": 2**31,
                    "sig": "0x" + "11" * 65,
                }
            ).encode()
        ).decode()
        for authorization in (
            None,
            "Bearer",
            "Bearer some-api-key",
            "Bearer " + permit,
            "Token service-key",
            "Bearer service-key extra",
        ):
            with self.subTest(authorization=authorization):
                self.assertIsNone(self.authenticate(authorization))

    def test_is_entitled_only_with_service_key(self):
        safe = Account.create().address
        self.assertTrue(
            is_entitled(mock.MagicMock(auth=ReadPrincipal(service=True)), safe)
        )
        for auth in (None, ReadPrincipal(), "token"):
            with self.subTest(auth=auth):
                self.assertFalse(is_entitled(mock.MagicMock(auth=auth), safe))


class TestPendingTxCacheHeaders(SafeTestCaseMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.owner = Account.create()
        self.safe_address = self.deploy_test_safe(owners=[self.owner.address]).address
        self.chain_id = self.ethereum_client.get_chain_id()
        self.pending_tx = MultisigTransactionFactory(
            safe=self.safe_address,
            ethereum_tx=None,
            data=ERC20_TRANSFER,
            trusted=True,
        )
        MultisigConfirmationFactory(
            multisig_transaction=self.pending_tx,
            force_sign_with_account=self.owner,
        )
        self.executed_tx = MultisigTransactionFactory(
            safe=self.safe_address, data=ERC20_TRANSFER, trusted=True
        )

    def get(self, url: str, authorization: str | None = None):
        headers = {"HTTP_AUTHORIZATION": authorization} if authorization else {}
        return self.client.get(url, format="json", **headers)

    def head(self, url: str, authorization: str | None = None):
        headers = {"HTTP_AUTHORIZATION": authorization} if authorization else {}
        return self.client.head(url, **headers)

    def header_values(self, response, name: str) -> set[str]:
        return {
            value.strip().lower()
            for value in response.get(name, "").split(",")
            if value.strip()
        }

    def assert_shared_cache_headers(self, response, base_vary: set[str]):
        self.assertLessEqual(
            base_vary | {"authorization"}, self.header_values(response, "Vary")
        )
        self.assertLessEqual(
            {"private", "no-store"}, self.header_values(response, "Cache-Control")
        )

    @override_settings(TX_SERVICE_READ_SERVICE_KEYS=["service-key"])
    def test_shared_cache_headers(self):
        missing_hash = to_0x_hex_str(fast_keccak_text("missing"))
        urls = {
            "v1 confirmations": reverse(
                "v1:history:multisig-transaction-confirmations",
                args=(self.pending_tx.safe_tx_hash,),
            )
        }
        for version in ("v1", "v2"):
            urls.update(
                {
                    f"{version} list": reverse(
                        f"{version}:history:multisig-transactions",
                        args=(self.safe_address,),
                    ),
                    f"{version} all-transactions": reverse(
                        f"{version}:history:all-transactions",
                        args=(self.safe_address,),
                    ),
                    f"{version} pending detail": reverse(
                        f"{version}:history:multisig-transaction",
                        args=(self.pending_tx.safe_tx_hash,),
                    ),
                    f"{version} executed detail": reverse(
                        f"{version}:history:multisig-transaction",
                        args=(self.executed_tx.safe_tx_hash,),
                    ),
                    f"{version} missing detail": reverse(
                        f"{version}:history:multisig-transaction", args=(missing_hash,)
                    ),
                }
            )
        callers = {
            "anonymous": None,
            "service": "Bearer service-key",
        }
        for name, url in urls.items():
            for caller, authorization in callers.items():
                off = self.get(url, authorization)
                base_vary = self.header_values(off, "Vary")
                with self.subTest(url=name, caller=caller, mode="off"):
                    self.assertNotIn("authorization", base_vary)
                    self.assertFalse(off.has_header("Cache-Control"))
                for mode in ("log", "enforce"):
                    with self.subTest(url=name, caller=caller, mode=mode):
                        with override_settings(PRIVATE_QUEUE_ENFORCEMENT=mode):
                            response = self.get(url, authorization)
                            self.assert_shared_cache_headers(response, base_vary)
                            if name == "v1 confirmations":
                                # HEAD is not tested: the view has no serializer for HEAD
                                self.assert_shared_cache_headers(
                                    self.client.post(url, {}, format="json"), set()
                                )
                            else:
                                self.assert_shared_cache_headers(
                                    self.head(url, authorization), base_vary
                                )

    @override_settings(PRIVATE_QUEUE_ENFORCEMENT="enforce")
    def test_shared_cache_headers_not_modified(self):
        for version in ("v1", "v2"):
            url = reverse(
                f"{version}:history:all-transactions", args=(self.safe_address,)
            )
            with self.subTest(url=url):
                response = self.get(url)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertTrue(response.has_header("ETag"))
                conditional = self.client.get(url, HTTP_IF_NONE_MATCH=response["ETag"])
                self.assertEqual(conditional.status_code, status.HTTP_304_NOT_MODIFIED)
                self.assertEqual(conditional["ETag"], response["ETag"])
                self.assert_shared_cache_headers(
                    conditional, self.header_values(response, "Vary")
                )

    def all_transactions_urls(self):
        return [
            reverse(f"{version}:history:all-transactions", args=(self.safe_address,))
            for version in ("v1", "v2")
        ]

    def test_etag_is_quoted_weak(self):
        for url in self.all_transactions_urls():
            with self.subTest(url=url):
                self.assertRegex(self.get(url)["ETag"], r'^W/"[0-9a-f]{32}"$')

    def test_not_modified_in_every_mode(self):
        for mode in ("off", "log", "enforce"):
            for url in self.all_transactions_urls():
                with self.subTest(url=url, mode=mode):
                    with override_settings(PRIVATE_QUEUE_ENFORCEMENT=mode):
                        response = self.get(url)
                        self.assertRegex(response["ETag"], r'^W/"[0-9a-f]{32}"$')
                        conditional = self.client.get(
                            url, HTTP_IF_NONE_MATCH=response["ETag"]
                        )
                        self.assertEqual(
                            conditional.status_code, status.HTTP_304_NOT_MODIFIED
                        )
                        self.assertEqual(conditional["ETag"], response["ETag"])
                        if mode == "off":
                            self.assertFalse(conditional.has_header("Cache-Control"))
                        else:
                            self.assert_shared_cache_headers(
                                conditional, self.header_values(response, "Vary")
                            )


class TestEventPayloadsOfPublicSafes(SafeTestCaseMixin, APITestCase):
    @mock.patch.object(QueueService, "send_event")
    def test_payloads_keep_data(self, send_event_mock):
        # Events of private Safes are replaced by PRIVATE_QUEUE_UPDATED, public ones are unchanged
        for enforcement in ("off", "log", "enforce"):
            with (
                self.subTest(enforcement=enforcement),
                override_settings(PRIVATE_QUEUE_ENFORCEMENT=enforcement),
            ):
                pending_tx = MultisigTransactionFactory(
                    ethereum_tx=None, data=ERC20_TRANSFER
                )
                payload = build_event_payload(MultisigTransaction, pending_tx)[0]
                self.assertEqual(payload["type"], "PENDING_MULTISIG_TRANSACTION")
                self.assertEqual(payload["data"], to_0x_hex_str(ERC20_TRANSFER))

        confirmation = MultisigConfirmationFactory(multisig_transaction=pending_tx)
        payload = build_event_payload(MultisigConfirmation, confirmation)[0]
        self.assertEqual(payload["type"], "NEW_CONFIRMATION")
        self.assertNotIn("data", payload)

        executed_tx = MultisigTransactionFactory(data=ERC20_TRANSFER)
        payload = build_event_payload(MultisigTransaction, executed_tx)[0]
        self.assertEqual(payload["type"], "EXECUTED_MULTISIG_TRANSACTION")
        self.assertEqual(payload["data"], to_0x_hex_str(ERC20_TRANSFER))
