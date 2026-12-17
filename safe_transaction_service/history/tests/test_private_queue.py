import logging
import time
from datetime import timedelta
from unittest import mock

from django.contrib import admin
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from eth_account import Account
from hexbytes import HexBytes
from rest_framework import status
from rest_framework.test import APITestCase
from safe_eth.eth.constants import NULL_ADDRESS
from safe_eth.eth.utils import fast_keccak_text
from safe_eth.safe import Safe
from safe_eth.util.util import to_0x_hex_str

from ...events.services.queue_service import QueueService
from ...safe_messages.models import SafeMessage
from ...safe_messages.tests.factories import (
    SafeMessageConfirmationFactory,
    SafeMessageFactory,
)
from ...utils.ethereum import get_chain_id
from ..models import MultisigTransaction, PrivateQueueSafe
from ..private_queue import (
    StalePrivateQueueTimestamp,
    clear_private_queue_mode_cache,
    enforcement,
    get_private_queue_mode,
    get_private_queue_mode_hash,
    hidden_safes_q,
    set_private_queue_mode,
)
from .factories import MultisigConfirmationFactory, MultisigTransactionFactory
from .test_private_queue_hiding import (
    VERSIONS,
    PrivateQueueFixturesMixin,
    random_hash,
)

SERVICE_KEY = "service-key"
SIGNATURE = "0x" + "11" * 65
READ_PERMIT_LOGGER = "safe_transaction_service.history.read_permit"


def sign_mode_switch(
    signer, safe: str, mode: str, timestamp: int, chain_id: int | None = None
) -> str:
    chain_id = get_chain_id() if chain_id is None else chain_id
    signature = signer.unsafe_sign_hash(
        get_private_queue_mode_hash(safe, mode, timestamp, chain_id)
    )["signature"]
    return to_0x_hex_str(signature)


@override_settings(TX_SERVICE_READ_SERVICE_KEYS=[SERVICE_KEY])
class TestPrivateQueueView(APITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.safe = Account.create().address
        self.signer = Account.create()
        self.owner = self.signer.address
        self.now = int(time.time())
        self.url = reverse("v1:history:private-queue", args=(self.safe,))
        owners_patcher = mock.patch(
            "safe_transaction_service.history.views.get_safe_owners",
            return_value=[self.owner],
        )
        self.get_safe_owners_mock = owners_patcher.start()
        self.addCleanup(owners_patcher.stop)

    def put(self, mode="shared", offset=0, signer=None, signature=None, **data):
        timestamp = data.pop("timestamp", self.now + offset)
        body = {
            "mode": mode,
            "updatedBy": self.owner,
            "timestamp": timestamp,
            "signature": signature
            or sign_mode_switch(signer or self.signer, self.safe, mode, timestamp),
            **data,
        }
        return self.client.put(
            self.url,
            data=body,
            format="json",
            headers={"Authorization": f"Bearer {SERVICE_KEY}"},
        )

    def test_get_without_service_key_returns_404(self):
        PrivateQueueSafe.objects.create(address=self.safe, mode="shared")
        self.assertEqual(self.client.get(self.url).status_code, 404)
        response = self.client.get(self.url, headers={"Authorization": "Bearer other"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.put_anonymous().status_code, 404)
        self.assertEqual(PrivateQueueSafe.objects.get().mode, "shared")

    def put_anonymous(self):
        return self.client.put(
            self.url,
            data={
                "mode": "off",
                "updatedBy": self.owner,
                "timestamp": self.now,
                "signature": sign_mode_switch(self.signer, self.safe, "off", self.now),
            },
            format="json",
        )

    def test_get_unknown_safe_returns_off(self):
        response = self.client.get(
            self.url, headers={"Authorization": f"Bearer {SERVICE_KEY}"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "address": self.safe,
                "mode": "off",
                "enabledAt": None,
                "updatedBy": None,
                "timestamp": 0,
                "modified": None,
            },
        )

    def test_responses_are_not_stored_by_shared_caches(self):
        responses = (
            self.client.get(
                self.url, headers={"Authorization": f"Bearer {SERVICE_KEY}"}
            ),
            self.put("shared"),
            self.put_anonymous(),
        )
        for response in responses:
            with self.subTest(status=response.status_code):
                self.assertIn("Authorization", response["Vary"])
                self.assertIn("private", response["Cache-Control"])
                self.assertIn("no-store", response["Cache-Control"])

    def test_put_sets_mode_and_returns_it(self):
        response = self.put("shared")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertEqual(body["address"], self.safe)
        self.assertEqual(body["mode"], "shared")
        self.assertEqual(body["updatedBy"], self.owner)
        self.assertEqual(body["timestamp"], self.now)
        self.assertIsNotNone(body["enabledAt"])
        self.assertIsNotNone(body["modified"])
        get_response = self.client.get(
            self.url, headers={"Authorization": f"Bearer {SERVICE_KEY}"}
        )
        self.assertEqual(get_response.json(), body)
        self.get_safe_owners_mock.assert_called_with(self.safe)

    def test_put_invalid_body_returns_400(self):
        self.assertEqual(self.put("invalid").status_code, 400)
        self.assertEqual(self.put(timestamp=2**63).status_code, 400)

    def test_put_without_a_valid_owner_signature_returns_403(self):
        other = Account.create()
        invalid = {
            "signed by another account": self.put(signer=other),
            "signed for another mode": self.put(
                signature=sign_mode_switch(self.signer, self.safe, "off", self.now)
            ),
            "signed for another Safe": self.put(
                signature=sign_mode_switch(
                    self.signer, Account.create().address, "shared", self.now
                )
            ),
            "signed for another chain": self.put(
                signature=sign_mode_switch(
                    self.signer, self.safe, "shared", self.now, get_chain_id() + 1
                )
            ),
            "not an EOA signature": self.put(signature=SIGNATURE),
            "timestamp too old": self.put(offset=-601),
            "timestamp in the future": self.put(offset=601),
        }
        self.get_safe_owners_mock.return_value = [other.address]
        invalid["signer not an owner"] = self.put()
        for case, response in invalid.items():
            with self.subTest(case=case):
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(PrivateQueueSafe.objects.exists())

    def test_put_accepts_timestamps_within_10_minutes(self):
        for offset in (-600, 600):
            with self.subTest(offset=offset):
                PrivateQueueSafe.objects.all().delete()
                self.assertEqual(self.put("shared", offset).status_code, 200)

    def test_put_stale_timestamp_returns_409(self):
        self.assertEqual(self.put("shared", 100).status_code, 200)
        for offset in (100, 99):
            self.assertEqual(self.put("links", offset).status_code, 409)
        self.assertEqual(PrivateQueueSafe.objects.get().mode, "shared")
        self.assertEqual(self.put("links", 101).status_code, 200)

    def test_enabled_at_kept_when_changing_between_private_modes(self):
        enabled_at = self.put("shared", 1).json()["enabledAt"]
        self.assertEqual(self.put("links", 2).json()["enabledAt"], enabled_at)
        self.assertIsNone(self.put("off", 3).json()["enabledAt"])


@override_settings(
    CACHES={
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "local_storage": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
    }
)
class TestSetPrivateQueueMode(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.safe = Account.create().address
        self.owner = Account.create().address
        self.other_safe = Account.create().address

    def create_queue(self):
        self.pending = [
            MultisigTransactionFactory(safe=self.safe, ethereum_tx=None)
            for _ in range(2)
        ]
        self.other_pending = MultisigTransactionFactory(
            safe=self.other_safe, ethereum_tx=None
        )
        self.executed = MultisigTransactionFactory(safe=self.safe)
        self.public_message = SafeMessageFactory(
            safe=self.safe, message_hash=to_0x_hex_str(fast_keccak_text("message"))
        )
        # Created before the Safe went private
        SafeMessage.objects.filter(pk=self.public_message.pk).update(
            created=timezone.now() - timedelta(days=1)
        )

    def create_private_message(self) -> SafeMessage:
        return SafeMessageFactory(
            safe=self.safe, message_hash=to_0x_hex_str(fast_keccak_text("private"))
        )

    def switch(self, mode, timestamp):
        return set_private_queue_mode(self.safe, mode, self.owner, timestamp, SIGNATURE)

    @override_settings(PRIVATE_QUEUE_ENFORCEMENT="enforce")
    def test_switch_to_off_deletes_pending_txs_and_private_messages_keeps_executed(
        self,
    ):
        self.create_queue()
        self.switch("shared", 1)
        self.create_private_message()
        self.assertEqual(MultisigTransaction.objects.count(), 4)
        with mock.patch.object(QueueService, "send_event") as send_event_mock:
            self.switch("off", 2)
        self.assertEqual(
            list(MultisigTransaction.objects.filter(safe=self.safe)), [self.executed]
        )
        self.assertEqual(MultisigTransaction.objects.count(), 2)  # Other safe kept
        # Messages from before the Safe went private stay
        self.assertEqual(
            list(SafeMessage.objects.filter(safe=self.safe)), [self.public_message]
        )
        self.assertIn(
            mock.call(
                {
                    "type": "PRIVATE_QUEUE_UPDATED",
                    "address": self.safe,
                    "chainId": mock.ANY,
                }
            ),
            send_event_mock.call_args_list,
        )

    @override_settings(PRIVATE_QUEUE_ENFORCEMENT="enforce")
    def test_switch_to_off_emits_no_per_tx_events(self):
        self.create_queue()
        MultisigTransaction.objects.filter(safe=self.safe).update(trusted=True)
        self.switch("shared", 1)
        with mock.patch.object(QueueService, "send_event") as send_event_mock:
            self.switch("off", 2)
        payloads = [call.args[0] for call in send_event_mock.call_args_list]
        self.assertEqual(
            payloads,
            [
                {
                    "type": "PRIVATE_QUEUE_UPDATED",
                    "address": self.safe,
                    "chainId": mock.ANY,
                }
            ],
        )
        self.assertFalse(any("safeTxHash" in payload for payload in payloads))

    @override_settings(PRIVATE_QUEUE_ENFORCEMENT="enforce")
    def test_switch_to_a_private_mode_deletes_nothing(self):
        self.create_queue()
        self.switch("links", 1)
        self.switch("shared", 2)
        self.create_private_message()
        self.assertEqual(MultisigTransaction.objects.count(), 4)
        self.assertEqual(SafeMessage.objects.filter(safe=self.safe).count(), 2)

    @override_settings(PRIVATE_QUEUE_ENFORCEMENT="enforce")
    def test_switch_from_shared_to_links_deletes_the_shared_queue(self):
        self.create_queue()
        self.switch("shared", 1)
        self.create_private_message()
        with mock.patch.object(QueueService, "send_event") as send_event_mock:
            self.switch("links", 2)
        self.assertEqual(
            list(MultisigTransaction.objects.filter(safe=self.safe)), [self.executed]
        )
        self.assertEqual(
            list(SafeMessage.objects.filter(safe=self.safe)), [self.public_message]
        )
        self.assertEqual(
            [call.args[0] for call in send_event_mock.call_args_list],
            [
                {
                    "type": "PRIVATE_QUEUE_UPDATED",
                    "address": self.safe,
                    "chainId": mock.ANY,
                }
            ],
        )

    @override_settings(PRIVATE_QUEUE_ENFORCEMENT="log")
    def test_switch_to_off_in_log_mode_deletes_nothing(self):
        self.create_queue()
        self.switch("shared", 1)
        with mock.patch.object(QueueService, "send_event") as send_event_mock:
            self.switch("off", 2)
        self.assertEqual(MultisigTransaction.objects.count(), 4)
        self.assertEqual(SafeMessage.objects.count(), 1)
        for call in send_event_mock.call_args_list:
            self.assertNotEqual(call.args[0]["type"], "PRIVATE_QUEUE_UPDATED")

    def test_switch_to_off_with_enforcement_off_deletes_nothing(self):
        self.create_queue()
        self.switch("shared", 1)
        self.switch("off", 2)
        self.assertEqual(MultisigTransaction.objects.count(), 4)

    def test_stale_timestamp_raises_and_changes_nothing(self):
        self.switch("shared", 5)
        with self.assertRaises(StalePrivateQueueTimestamp):
            self.switch("off", 5)
        self.assertEqual(get_private_queue_mode(self.safe), "shared")

    def test_mode_cache_invalidated_on_save(self):
        self.assertEqual(get_private_queue_mode(self.safe), "off")
        with self.captureOnCommitCallbacks(execute=True):
            self.switch("shared", 1)
        self.assertEqual(get_private_queue_mode(self.safe), "shared")
        with self.assertNumQueries(0):
            self.assertEqual(get_private_queue_mode(self.safe), "shared")
        with self.captureOnCommitCallbacks(execute=True):
            self.switch("links", 2)
        self.assertEqual(get_private_queue_mode(self.safe), "links")
        with self.captureOnCommitCallbacks(execute=True):
            PrivateQueueSafe.objects.filter(address=self.safe).delete()
        self.assertEqual(get_private_queue_mode(self.safe), "off")

    def test_mode_cache_invalidated_on_direct_save(self):
        self.assertEqual(get_private_queue_mode(self.safe), "off")
        with self.captureOnCommitCallbacks(execute=True):
            PrivateQueueSafe.objects.create(address=self.safe, mode="links")
        self.assertEqual(get_private_queue_mode(self.safe), "links")

    def test_mode_cache_cleared_only_after_commit(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.switch("shared", 1)
            # A concurrent reader would still see the old committed mode and cache it
            cache.set(f"private_queue_mode:{self.safe}:0", "off", 60)
            self.assertEqual(get_private_queue_mode(self.safe), "off")
        self.assertTrue(callbacks)
        # Not yet committed: the stale value is still cached
        self.assertEqual(get_private_queue_mode(self.safe), "off")
        for callback in callbacks:
            callback()
        self.assertEqual(get_private_queue_mode(self.safe), "shared")

    def test_mode_read_during_a_switch_is_not_cached_for_later_readers(self):
        original_set = cache.set

        def switch_before_storing(key, value, *args, **kwargs):
            if key == f"private_queue_mode:{self.safe}:0":
                # The reader read `off` from the database, then the switch committed
                # and cleared the cache before the reader stored what it read
                self.assertEqual(value, "off")
                PrivateQueueSafe.objects.create(address=self.safe, mode="shared")
                clear_private_queue_mode_cache(self.safe)
            return original_set(key, value, *args, **kwargs)

        with mock.patch.object(cache, "set", side_effect=switch_before_storing):
            self.assertEqual(get_private_queue_mode(self.safe), "off")
        self.assertEqual(get_private_queue_mode(self.safe), "shared")

    def test_hidden_safes_q(self):
        links, shared, off = (Account.create().address for _ in range(3))
        PrivateQueueSafe.objects.create(address=links, mode="links")
        PrivateQueueSafe.objects.create(address=shared, mode="shared")
        PrivateQueueSafe.objects.create(address=off, mode="off")
        txs = {
            safe: MultisigTransactionFactory(safe=safe, ethereum_tx=None)
            for safe in (links, shared, off, self.safe)
        }
        hidden = MultisigTransaction.objects.filter(hidden_safes_q())
        self.assertCountEqual(hidden, [txs[links], txs[shared]])

    def test_enforcement(self):
        self.assertEqual(enforcement(), "off")
        for mode in ("off", "log", "enforce"):
            with override_settings(PRIVATE_QUEUE_ENFORCEMENT=mode):
                self.assertEqual(enforcement(), mode)

    def test_model_not_registered_in_admin(self):
        self.assertFalse(admin.site.is_registered(PrivateQueueSafe))


REFUSAL = {"code": 1001, "message": "Public proposals are disabled for this Safe"}


@override_settings(
    PRIVATE_QUEUE_ENFORCEMENT="enforce", TX_SERVICE_READ_SERVICE_KEYS=[SERVICE_KEY]
)
class TestPublicWritesRefusedInLinksMode(PrivateQueueFixturesMixin, APITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.safe = Safe(self.safe_address, self.ethereum_client)
        self.pending_hash = self.pending_tx.safe_tx_hash

    def set_mode(self, mode: str) -> None:
        PrivateQueueSafe.objects.update_or_create(
            address=self.safe_address, defaults={"mode": mode}
        )
        clear_private_queue_mode_cache(self.safe_address)

    def proposal_url(self, version: str) -> str:
        return reverse(
            f"{version}:history:multisig-transactions", args=(self.safe_address,)
        )

    def confirmation_url(self, safe_tx_hash: str) -> str:
        return reverse(
            "v1:history:multisig-transaction-confirmations", args=(safe_tx_hash,)
        )

    def proposal(self, nonce: int = 10, data: str | None = None) -> dict:
        safe_tx = self.safe.build_multisig_tx(
            Account.create().address,
            1,
            HexBytes(data) if data else b"",
            0, 0, 0, 0, NULL_ADDRESS, NULL_ADDRESS,
            safe_nonce=nonce,
        )  # fmt: skip
        return {
            "to": safe_tx.to,
            "value": 1,
            "data": data,
            "operation": 0,
            "nonce": nonce,
            "safeTxGas": 0,
            "baseGas": 0,
            "gasPrice": 0,
            "gasToken": NULL_ADDRESS,
            "refundReceiver": NULL_ADDRESS,
            "contractTransactionHash": to_0x_hex_str(safe_tx.safe_tx_hash),
            "sender": self.owner.address,
        }

    def sign_proposal(self, proposal: dict) -> str:
        signature = self.owner.unsafe_sign_hash(
            HexBytes(proposal["contractTransactionHash"])
        )
        return to_0x_hex_str(signature["signature"])

    def confirmation(self) -> dict:
        signature = self.owner.unsafe_sign_hash(HexBytes(self.pending_hash))
        return {"signature": to_0x_hex_str(signature["signature"])}

    def post_proposal(self, version: str, authorization=None, nonce: int = 10):
        headers = {"Authorization": authorization} if authorization else {}
        return self.client.post(
            self.proposal_url(version),
            self.proposal(nonce),
            format="json",
            headers=headers,
        )

    def post_confirmation(self, authorization=None):
        headers = {"Authorization": authorization} if authorization else {}
        return self.client.post(
            self.confirmation_url(self.pending_hash),
            self.confirmation(),
            format="json",
            headers=headers,
        )

    def callers(self):
        return (
            None,
            f"Bearer {SERVICE_KEY}",
        )

    def test_links_mode_refuses_proposal_and_confirmation(self):
        self.set_mode("links")
        for authorization in self.callers():
            for version in VERSIONS:
                with self.subTest(authorization=authorization, version=version):
                    response = self.post_proposal(version, authorization)
                    self.assertEqual(
                        response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY
                    )
                    self.assertEqual(response.json(), REFUSAL)
            if authorization is None:
                continue  # Anonymous callers get the 404 of a hidden pending row
            with self.subTest(authorization=authorization, route="confirmation"):
                response = self.post_confirmation(authorization)
                self.assertEqual(
                    response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY
                )
                self.assertEqual(response.json(), REFUSAL)
        self.assertFalse(MultisigTransaction.objects.filter(nonce=10).exists())
        self.assertEqual(self.pending_tx.confirmations.count(), 1)

    def post_creations(self, authorization=None):
        headers = {"Authorization": authorization} if authorization else {}
        return {
            route: self.client.post(
                reverse(route, args=(self.safe_address,)),
                {},
                format="json",
                headers=headers,
            )
            for route in (
                "v1:safe_messages:safe-messages",
                "v1:account_abstraction:safe-operations",
            )
        }

    def test_links_mode_refuses_messages_and_safe_operations_without_service_key(
        self,
    ):
        self.set_mode("links")
        for route, response in self.post_creations().items():
            with self.subTest(route=route):
                self.assertEqual(
                    response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY
                )
                self.assertEqual(response.json(), REFUSAL)
        # The gateway lets owners write them: the body is validated as usual
        for route, response in self.post_creations(f"Bearer {SERVICE_KEY}").items():
            with self.subTest(route=route, authorization="service"):
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_messages_and_safe_operations_not_refused_outside_links_mode(self):
        for mode in ("off", "shared"):
            self.set_mode(mode)
            for route, response in self.post_creations().items():
                with self.subTest(mode=mode, route=route):
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.set_mode("links")
        with override_settings(PRIVATE_QUEUE_ENFORCEMENT="off"):
            for route, response in self.post_creations().items():
                with self.subTest(enforcement="off", route=route):
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_links_mode_hidden_confirmation_looks_missing_for_non_entitled(self):
        self.set_mode("links")
        missing = self.client.post(
            self.confirmation_url(random_hash("missing")),
            self.confirmation(),
            format="json",
        )
        response = self.post_confirmation()
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(missing.status_code, status.HTTP_404_NOT_FOUND)

    def test_shared_mode_accepts_proposal(self):
        self.set_mode("shared")
        for version, nonce in zip(VERSIONS, (10, 11), strict=False):
            with self.subTest(version=version):
                response = self.post_proposal(
                    version, f"Bearer {SERVICE_KEY}", nonce=nonce
                )
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        response = self.post_confirmation(f"Bearer {SERVICE_KEY}")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_off_mode_and_off_enforcement_unchanged(self):
        self.assertEqual(self.post_proposal("v1").status_code, 201)
        self.set_mode("links")
        with override_settings(PRIVATE_QUEUE_ENFORCEMENT="off"):
            self.assertEqual(self.post_proposal("v2", nonce=11).status_code, 201)
            self.assertEqual(self.post_confirmation().status_code, 201)

    def test_log_mode_logs_but_accepts(self):
        self.set_mode("links")
        with override_settings(PRIVATE_QUEUE_ENFORCEMENT="log"):
            with self.assertLogs(READ_PERMIT_LOGGER, level="INFO") as logs:
                proposal = self.post_proposal("v1")
                confirmation = self.post_confirmation()
        self.assertEqual(proposal.status_code, status.HTTP_201_CREATED)
        self.assertEqual(confirmation.status_code, status.HTTP_201_CREATED)
        records = [
            record
            for record in logs.records
            if record.getMessage() == "private_queue_would_refuse"
        ]
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertEqual(record.safe, self.safe_address)
            self.assertEqual(record.chainId, self.chain_id)
            self.assertEqual(record.count, 1)
            self.assertTrue(record.route)

    def test_posts_do_not_log_bodies_or_authorization(self):
        self.set_mode("shared")
        authorization = f"Bearer {SERVICE_KEY}"
        calldata = "0x" + "ab" * 36
        proposal = self.proposal(data=calldata)
        proposal["signature"] = self.sign_proposal(proposal)
        confirmation = self.confirmation()
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger(__name__).info("sentinel")
            response = self.client.post(
                self.proposal_url("v1"),
                proposal,
                format="json",
                headers={"Authorization": authorization},
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertEqual(
                self.post_confirmation(authorization).status_code,
                status.HTTP_201_CREATED,
            )
        # On-chain RPC traffic of web3 (public owner lists) is not service data
        output = " ".join(
            f"{record.getMessage()} {record.__dict__}"
            for record in logs.records
            if not record.name.startswith("web3")
        ).lower()
        secrets = [
            authorization,
            authorization.split()[1],
            calldata,
            proposal["signature"],
            confirmation["signature"],
            proposal["to"],
            self.owner.address,
        ]
        for secret in secrets:
            for variant in {secret, secret[2:] if secret.startswith("0x") else secret}:
                self.assertNotIn(variant.lower(), output)


@override_settings(
    CACHES={
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "local_storage": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
    },
    PRIVATE_QUEUE_ENFORCEMENT="enforce",
)
class TestPrivateQueueEvents(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.safe = Account.create().address
        self.private_payload = {
            "type": "PRIVATE_QUEUE_UPDATED",
            "address": self.safe,
            "chainId": mock.ANY,
        }

    def make_private(self, mode="shared"):
        PrivateQueueSafe.objects.create(address=self.safe, mode=mode)
        cache.clear()

    def published(self, send_event_mock):
        return [call.args[0] for call in send_event_mock.call_args_list]

    def test_private_safe_events_carry_no_tx_data(self):
        for mode in ("links", "shared"):
            with self.subTest(mode=mode):
                PrivateQueueSafe.objects.update_or_create(
                    address=self.safe, defaults={"mode": mode}
                )
                cache.clear()
                with mock.patch.object(QueueService, "send_event") as send_event_mock:
                    tx = MultisigTransactionFactory(
                        safe=self.safe, ethereum_tx=None, trusted=True
                    )
                    MultisigConfirmationFactory(
                        multisig_transaction=tx, signature=b"\x01" * 65
                    )
                    tx.delete()
                    message = SafeMessageFactory(
                        safe=self.safe,
                        message_hash=to_0x_hex_str(fast_keccak_text(mode)),
                    )
                    SafeMessageConfirmationFactory(safe_message=message)
                payloads = self.published(send_event_mock)
                self.assertGreater(len(payloads), 0)
                for payload in payloads:
                    self.assertEqual(payload, self.private_payload)
                    self.assertEqual(set(payload), {"type", "address", "chainId"})

    def test_private_safe_executed_events_unchanged(self):
        self.make_private()
        with mock.patch.object(QueueService, "send_event") as send_event_mock:
            tx = MultisigTransactionFactory(safe=self.safe, trusted=True)
        payloads = self.published(send_event_mock)
        self.assertGreater(len(payloads), 0)
        for payload in payloads:
            self.assertEqual(payload["type"], "EXECUTED_MULTISIG_TRANSACTION")
            self.assertEqual(payload["safeTxHash"], tx.safe_tx_hash)

    def test_public_safe_events_unchanged(self):
        with mock.patch.object(QueueService, "send_event") as send_event_mock:
            tx = MultisigTransactionFactory(
                safe=self.safe, ethereum_tx=None, trusted=True
            )
            MultisigConfirmationFactory(multisig_transaction=tx, signature=b"\x01" * 65)
            tx.delete()
            SafeMessageFactory(
                safe=self.safe, message_hash=to_0x_hex_str(fast_keccak_text("m"))
            )
        self.assertEqual(
            list(
                dict.fromkeys(
                    payload["type"] for payload in self.published(send_event_mock)
                )
            ),
            [
                "PENDING_MULTISIG_TRANSACTION",
                "NEW_CONFIRMATION",
                "DELETED_MULTISIG_TRANSACTION",
                "MESSAGE_CREATED",
            ],
        )

    def test_private_safe_events_unchanged_when_enforcement_off(self):
        self.make_private()
        with override_settings(PRIVATE_QUEUE_ENFORCEMENT="off"):
            with mock.patch.object(QueueService, "send_event") as send_event_mock:
                MultisigTransactionFactory(
                    safe=self.safe, ethereum_tx=None, trusted=True
                )
            self.assertEqual(
                self.published(send_event_mock)[0]["type"],
                "PENDING_MULTISIG_TRANSACTION",
            )

    def test_private_safe_events_content_free_in_log_mode(self):
        self.make_private()
        with override_settings(PRIVATE_QUEUE_ENFORCEMENT="log"):
            with mock.patch.object(QueueService, "send_event") as send_event_mock:
                tx = MultisigTransactionFactory(
                    safe=self.safe, ethereum_tx=None, trusted=True
                )
                tx.delete()
            payloads = self.published(send_event_mock)
            self.assertGreater(len(payloads), 0)
            for payload in payloads:
                self.assertEqual(payload, self.private_payload)
