# SPDX-License-Identifier: FSL-1.1-MIT
from logging import getLogger

from django.conf import settings
from django.db import transaction
from django.db.models import Model
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone

import gevent
from gevent.greenlet import Greenlet

from ..events.services.queue_service import get_queue_service, loggable_event
from ..utils.database import close_unusable_or_obsolete_connections
from .cache import (
    CacheSafeTxsView,
    remove_cache_view_by_instance,
    remove_cache_view_for_addresses,
)
from .models import (
    ERC20Transfer,
    ERC721Transfer,
    InternalTx,
    ModuleTransaction,
    MultisigConfirmation,
    MultisigTransaction,
    PrivateQueueSafe,
    SafeContract,
    SafeContractDelegate,
    SafeLastStatus,
    SafeMasterCopy,
    SafeStatus,
    TokenTransfer,
    post_bulk_create,
)
from .private_queue import clear_private_queue_mode_cache
from .services.event_service import (
    build_delete_delegate_payload,
    build_event_payload,
    build_save_delegate_payload,
    is_relevant_event,
)

logger = getLogger(__name__)


@receiver(
    post_save,
    sender=MultisigConfirmation,
    dispatch_uid="multisig_confirmation.bind_confirmation",
)
@receiver(
    post_save,
    sender=MultisigTransaction,
    dispatch_uid="multisig_transaction.bind_confirmation",
)
def bind_confirmation(
    sender: type[Model],
    instance: MultisigConfirmation | MultisigTransaction,
    created: bool,
    **kwargs,
) -> None:
    """
    When a `MultisigConfirmation` is saved, it tries to bind it to an existing `MultisigTransaction`, and the opposite.

    :param sender: Could be MultisigConfirmation or MultisigTransaction
    :param instance: Instance of MultisigConfirmation or `MultisigTransaction`
    :param created: `True` if model has just been created, `False` otherwise
    :param kwargs:
    :return:
    """
    if not created:
        return None

    if sender == MultisigTransaction:
        updated = MultisigConfirmation.objects.bindable_to_transaction(
            instance.safe_tx_hash, instance.safe
        ).update(multisig_transaction=instance)
        if updated:
            # Update modified on MultisigTransaction if at least one confirmation is added. Tx will now be trusted
            now = timezone.now()
            MultisigTransaction.objects.filter(pk=instance.safe_tx_hash).update(
                modified=now, trusted=True
            )
            # Keep the in-memory instance in sync so subsequent signal handlers
            # (e.g. process_event → is_relevant_event) see the updated state.
            instance.trusted = True
            instance.modified = now
    elif sender == MultisigConfirmation:
        if instance.multisig_transaction_id:
            # Update modified on MultisigTransaction if one confirmation is added. Tx will now be trusted
            MultisigTransaction.objects.filter(
                safe_tx_hash=instance.multisig_transaction_id
            ).update(modified=instance.created, trusted=True)
        elif instance.multisig_transaction_hash and instance.safe_address:
            # Only a transaction of the Safe that approved it: the same safeTxHash on another Safe is not bound
            same_safe_transaction = MultisigTransaction.objects.filter(
                safe_tx_hash=instance.multisig_transaction_hash,
                safe=instance.safe_address,
            )
            newly_trusted_transaction = same_safe_transaction.filter(
                trusted=False
            ).first()
            same_safe_transaction.update(modified=instance.created, trusted=True)
            # Use a subquery so the FK update only runs if the MultisigTransaction
            # exists, regardless of whether the previous update changed any values
            MultisigConfirmation.objects.filter(pk=instance.pk).filter(
                multisig_transaction_hash__in=same_safe_transaction.values(
                    "safe_tx_hash"
                )
            ).update(multisig_transaction_id=instance.multisig_transaction_hash)
            if newly_trusted_transaction:
                # `update` sends no `post_save`: publish the transaction that just became
                # trusted once, as when it is proposed trusted
                newly_trusted_transaction.modified = instance.created
                newly_trusted_transaction.trusted = True
                _process_event(
                    MultisigTransaction, newly_trusted_transaction, False, False
                )


@receiver(
    post_save,
    sender=SafeMasterCopy,
    dispatch_uid="safe_master_copy.clear_version_cache",
)
def safe_master_copy_clear_cache(
    sender: type[Model],
    instance: SafeMasterCopy,
    created: bool,
    **kwargs,
) -> None:
    """
    Clear SafeMasterCopy cache if something is modified

    :param sender:
    :param instance:
    :param created:
    :param kwargs:
    :return:
    """
    SafeMasterCopy.objects.get_version_for_address.cache_clear()


def _process_event(
    sender: type[Model],
    instance: TokenTransfer
    | InternalTx
    | MultisigConfirmation
    | MultisigTransaction
    | SafeContract,
    created: bool,
    deleted: bool,
) -> None:
    """
    Process models and
    :param sender:
    :param instance:
    :param created:
    :param deleted:
    :return:
    """
    if settings.DISABLE_SERVICE_EVENTS:
        return None

    assert not (created and deleted), (
        "An instance cannot be created and deleted at the same time"
    )
    # Instances and payloads can hold the content of a private queue: only identifiers are logged
    object_id = f"{sender.__name__}:{instance.pk}"
    if settings.CACHE_VIEW_DEFAULT_TIMEOUT:
        logger.debug("Removing cache for object=%s", object_id)
        remove_cache_view_by_instance(instance)
        logger.debug("Removed cache for object=%s", object_id)

    # Skip heavy cache invalidation and payload generation for events
    # that won't be emitted anyway (for example, old/reindexed txs).
    if not is_relevant_event(sender, instance, created):
        logger.debug(
            "Skipping non-relevant event for created=%s object=%s",
            created,
            object_id,
        )
        return None

    logger.debug("Start building payloads for created=%s object=%s", created, object_id)
    payloads = build_event_payload(sender, instance, deleted=deleted)
    logger.debug(
        "End building payloads %s for created=%s object=%s",
        [loggable_event(payload) for payload in payloads],
        created,
        object_id,
    )
    for payload in payloads:
        if address := payload.get("address"):
            logger.debug(
                "[%s] Triggering send_event tasks for created=%s object=%s",
                address,
                created,
                object_id,
            )
            queue_service = get_queue_service()
            queue_service.send_event(payload)


@receiver(
    post_save,
    sender=ModuleTransaction,
    dispatch_uid="module_transaction.process_event",
)
@receiver(
    post_save,
    sender=MultisigConfirmation,
    dispatch_uid="multisig_confirmation.process_event",
)
@receiver(
    post_save,
    sender=MultisigTransaction,
    dispatch_uid="multisig_transaction.process_event",
)
@receiver(
    post_save,
    sender=ERC20Transfer,
    dispatch_uid="erc20_transfer.process_event",
)
@receiver(
    post_save,
    sender=ERC721Transfer,
    dispatch_uid="erc721_transfer.process_event",
)
@receiver(post_save, sender=InternalTx, dispatch_uid="internal_tx.process_event")
@receiver(
    post_save,
    sender=SafeContract,
    dispatch_uid="safe_contract.process_event",
)
def process_event(
    sender: type[Model],
    instance: TokenTransfer
    | InternalTx
    | MultisigConfirmation
    | MultisigTransaction
    | SafeContract,
    created: bool,
    **kwargs,
) -> None:
    return _process_event(sender, instance, created, False)


def _process_event_and_close_connections(
    sender: type[Model],
    instance: TokenTransfer
    | InternalTx
    | MultisigConfirmation
    | MultisigTransaction
    | SafeContract,
    created: bool,
    deleted: bool,
) -> None:
    """
    Run ``_process_event`` and return any DB connection opened by the greenlet to the pool.

    These greenlets are spawned fire-and-forget from the indexer flow, so they run on their
    own greenlet-local connection *after* Celery's ``task_postrun`` cleanup
    (``config.celery_app.close_db_connections``) has already fired for the task. Nothing else
    closes that connection, so it lingers until the psycopg3 pool recycles it by idle/lifetime
    timers. Some senders (e.g. ``MultisigConfirmation``) lazily load FKs while building the
    payload, opening such a connection.

    Mirrors the ``task_postrun`` cleanup pattern. ``close_if_unusable_or_obsolete`` is a no-op
    when no connection was opened (the common transfer/ether case touches only Redis/queue), so
    this is cheap.

    :param sender: Sender type
    :param instance: Sender instance
    :param created: `True` if the instance has just been created, `False` otherwise
    :param deleted: `True` if the instance has been deleted, `False` otherwise
    :return:
    """
    try:
        _process_event(sender, instance, created, deleted)
    finally:
        close_unusable_or_obsolete_connections()


@receiver(
    post_bulk_create,
    sender=ModuleTransaction,
    dispatch_uid="module_transaction.process_event",
)
@receiver(
    post_bulk_create,
    sender=MultisigConfirmation,
    dispatch_uid="multisig_confirmation.process_event",
)
@receiver(
    post_bulk_create,
    sender=MultisigTransaction,
    dispatch_uid="multisig_transaction.process_event",
)
@receiver(
    post_bulk_create,
    sender=ERC20Transfer,
    dispatch_uid="erc20_transfer.process_event",
)
@receiver(
    post_bulk_create,
    sender=ERC721Transfer,
    dispatch_uid="erc721_transfer.process_event",
)
@receiver(post_bulk_create, sender=InternalTx, dispatch_uid="internal_tx.process_event")
@receiver(
    post_bulk_create,
    sender=SafeContract,
    dispatch_uid="safe_contract.process_event",
)
def process_event_from_bulk_create(
    sender: type[Model],
    instance: TokenTransfer
    | InternalTx
    | MultisigConfirmation
    | MultisigTransaction
    | SafeContract,
    created: bool,
    **kwargs,
) -> Greenlet:
    """
    Handle post_bulk_create signals by spawning a greenlet to process events asynchronously.

    :param sender: Model class that sent the signal
    :param instance: Instance of the created model
    :param created: `True` if model has just been created, `False` otherwise
    :param kwargs:
    :return: Greenlet running _process_event
    """
    return gevent.spawn(
        _process_event_and_close_connections, sender, instance, created, False
    )


@receiver(
    post_delete,
    sender=MultisigTransaction,
    dispatch_uid="multisig_transaction.process_delete_multisig_transaction_event",
)
def process_delete_multisig_transaction_event(
    sender: type[Model], instance: MultisigTransaction, *args, **kwargs
):
    return _process_event(sender, instance, False, True)


@receiver(
    post_save,
    sender=SafeLastStatus,
    dispatch_uid="safe_last_status.add_to_historical_table",
)
def add_to_historical_table(
    sender: type[Model],
    instance: SafeLastStatus,
    created: bool,
    **kwargs,
) -> SafeStatus:
    """
    Add every `SafeLastStatus` entry to `SafeStatus` historical table

    :param sender:
    :param instance:
    :param created:
    :param kwargs:
    :return: SafeStatus
    """
    logger.debug(
        "Storing created=%s object=%s on `SafeStatus` table",
        created,
        instance,
    )
    safe_status = SafeStatus.from_status_instance(instance)
    safe_status.save()
    return safe_status


@receiver(
    post_save,
    sender=SafeContractDelegate,
    dispatch_uid="safe_contract_delegate.process_save_delegate_user_event",
)
def process_save_delegate_user_event(
    sender: type[Model],
    instance: SafeContractDelegate,
    created: bool,
    **kwargs,
):
    payload_event = build_save_delegate_payload(instance, created)
    queue_service = get_queue_service()
    queue_service.send_event(payload_event)


@receiver(
    post_delete,
    sender=SafeContractDelegate,
    dispatch_uid="safe_contract_delegate.process_delete_delegate_user_event",
)
def process_delete_delegate_user_event(
    sender: type[Model], instance: SafeContractDelegate, *args, **kwargs
):
    payload_event = build_delete_delegate_payload(instance)
    queue_service = get_queue_service()
    queue_service.send_event(payload_event)


@receiver(
    post_save,
    sender=PrivateQueueSafe,
    dispatch_uid="private_queue_safe.clear_mode_cache_on_save",
)
@receiver(
    post_delete,
    sender=PrivateQueueSafe,
    dispatch_uid="private_queue_safe.clear_mode_cache_on_delete",
)
def clear_private_queue_mode_cache_receiver(
    sender: type[Model], instance: PrivateQueueSafe, **kwargs
) -> None:
    # Clear only after commit: a concurrent reader could re-cache the old mode otherwise
    address = instance.address

    def clear_caches() -> None:
        clear_private_queue_mode_cache(address)
        # Cached lists were built for the old mode
        remove_cache_view_for_addresses(
            CacheSafeTxsView.LIST_MULTISIGTRANSACTIONS_VIEW_CACHE_KEY, [address]
        )

    transaction.on_commit(clear_caches)
