import base64
import json
import time
from unittest import mock

from django.conf import settings
from django.test import override_settings
from django.urls import reverse

from eth_account import Account
from eth_account.messages import encode_typed_data
from hexbytes import HexBytes
from rest_framework import status
from rest_framework.test import APIRequestFactory, APITestCase
from safe_eth.eth.utils import fast_keccak_text
from safe_eth.safe.tests.safe_test_case import SafeTestCaseMixin
from safe_eth.util.util import to_0x_hex_str

from ...events.services.queue_service import QueueService
from ..helpers import DelegateSignatureHelperV2
from ..models import MultisigConfirmation, MultisigTransaction
from ..read_permit import (
    OwnerPermitAuthentication,
    ReadPrincipal,
    is_entitled,
)
from ..services.event_service import build_event_payload
from .factories import MultisigConfirmationFactory, MultisigTransactionFactory

ERC20_TRANSFER = HexBytes(
    "0xa9059cbb" + "00" * 12 + "11" * 20 + "00" * 31 + "2a"  # amount = 42
)


def build_permit_token(
    signer: Account,
    owner: str,
    safe: str,
    chain_id: int,
    expiry: int | None = None,
    domain_name: str | None = None,
) -> str:
    expiry = int(time.time()) + 3600 if expiry is None else expiry
    signable = encode_typed_data(
        full_message={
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
                "name": domain_name or settings.READ_PERMIT_DOMAIN_NAME,
                "version": "1",
                "chainId": chain_id,
            },
            "message": {"safe": safe, "owner": owner, "expiry": expiry},
        }
    )
    sig = to_0x_hex_str(signer.sign_message(signable).signature)
    permit = {
        "owner": owner,
        "safe": safe,
        "chainId": chain_id,
        "expiry": expiry,
        "sig": sig,
    }
    return base64.urlsafe_b64encode(json.dumps(permit).encode()).rstrip(b"=").decode()


class TestOwnerPermitAuthentication(SafeTestCaseMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.owner = Account.create()
        self.safe = Account.create().address
        self.chain_id = self.ethereum_client.get_chain_id()

    def authenticate(self, authorization: str | None):
        headers = {"HTTP_AUTHORIZATION": authorization} if authorization else {}
        request = APIRequestFactory().get("/", **headers)
        return OwnerPermitAuthentication().authenticate(request)

    def bearer(self, **kwargs) -> str:
        params = {
            "signer": self.owner,
            "owner": self.owner.address,
            "safe": self.safe,
            "chain_id": self.chain_id,
        }
        params.update(kwargs)
        return "Bearer " + build_permit_token(**params)

    def test_valid_permit(self):
        user, principal = self.authenticate(self.bearer())
        self.assertFalse(user.is_authenticated)
        self.assertEqual(
            principal, ReadPrincipal(owner=self.owner.address, safe=self.safe)
        )

    def test_invalid_permits_are_anonymous(self):
        now = int(time.time())
        delegate_hash, _ = DelegateSignatureHelperV2.calculate_hash_and_preimage(
            self.owner.address, self.chain_id
        )
        delegate_sig = to_0x_hex_str(
            self.owner.unsafe_sign_hash(delegate_hash)["signature"]
        )
        delegate_permit = base64.urlsafe_b64encode(
            json.dumps(
                {
                    "owner": self.owner.address,
                    "safe": self.safe,
                    "chainId": self.chain_id,
                    "expiry": now + 3600,
                    "sig": delegate_sig,
                }
            ).encode()
        ).decode()
        for authorization in (
            None,
            "Bearer",
            "Bearer some-api-key",
            "Bearer " + base64.urlsafe_b64encode(b"not json").decode(),
            "Bearer " + base64.urlsafe_b64encode(b'{"owner": 1}').decode(),
            "Bearer " + delegate_permit,
            self.bearer(domain_name="Another environment"),
            self.bearer(chain_id=self.chain_id + 1),
            self.bearer(expiry=now - 1),
            self.bearer(expiry=now + settings.READ_PERMIT_MAX_TTL_SECONDS + 60),
            self.bearer(signer=Account.create()),
            "Token "
            + build_permit_token(
                self.owner, self.owner.address, self.safe, self.chain_id
            ),
        ):
            with self.subTest(authorization=authorization):
                self.assertIsNone(self.authenticate(authorization))

    def test_service_key(self):
        self.assertIsNone(self.authenticate("Bearer service-key"))
        with override_settings(TX_SERVICE_READ_SERVICE_KEYS=["service-key"]):
            _, principal = self.authenticate("Bearer service-key")
            self.assertEqual(principal, ReadPrincipal(service=True))
            self.assertIsNone(self.authenticate("Bearer service-key-2"))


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

    def owner_permit(self, safe: str | None = None, signer: Account | None = None):
        signer = signer or self.owner
        return "Bearer " + build_permit_token(
            signer, signer.address, safe or self.safe_address, self.chain_id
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
            "owner": self.owner_permit(),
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

    @override_settings(
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    )
    def test_owners_cache(self):
        request = mock.MagicMock(
            auth=ReadPrincipal(owner=self.owner.address, safe=self.safe_address)
        )
        with mock.patch(
            "safe_transaction_service.history.read_permit.get_safe_owners",
            return_value=[self.owner.address],
        ) as get_safe_owners_mock:
            self.assertTrue(is_entitled(request, self.safe_address))
            self.assertTrue(is_entitled(request, self.safe_address))
            self.assertFalse(is_entitled(request, Account.create().address))
            get_safe_owners_mock.assert_called_once_with(self.safe_address)


class TestEventPayloadsWithoutData(SafeTestCaseMixin, APITestCase):
    @mock.patch.object(QueueService, "send_event")
    def test_payloads(self, send_event_mock):
        pending_tx = MultisigTransactionFactory(ethereum_tx=None, data=ERC20_TRANSFER)
        payload = build_event_payload(MultisigTransaction, pending_tx)[0]
        self.assertEqual(payload["type"], "PENDING_MULTISIG_TRANSACTION")
        self.assertNotIn("data", payload)

        confirmation = MultisigConfirmationFactory(multisig_transaction=pending_tx)
        payload = build_event_payload(MultisigConfirmation, confirmation)[0]
        self.assertEqual(payload["type"], "NEW_CONFIRMATION")
        self.assertNotIn("data", payload)

        executed_tx = MultisigTransactionFactory(data=ERC20_TRANSFER)
        payload = build_event_payload(MultisigTransaction, executed_tx)[0]
        self.assertEqual(payload["type"], "EXECUTED_MULTISIG_TRANSACTION")
        self.assertEqual(payload["data"], to_0x_hex_str(ERC20_TRANSFER))
