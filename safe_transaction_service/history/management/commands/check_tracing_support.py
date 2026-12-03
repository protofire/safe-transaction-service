from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from safe_eth.eth import EthereumClient

from safe_transaction_service.utils.ethereum import get_chain_id

from ...whitelist import get_whitelisted_safes


def get_client_version(ethereum_client: EthereumClient) -> str:
    return ethereum_client.w3.client_version


def is_rskj(client_version: str) -> bool:
    """
    RSKj tracing quirks:

    - `trace_filter` only matches `fromAddress`/`toAddress` with the sender/receiver of
      the transaction, not with internal calls.
    - Every internal call has the transaction input as `input`.

    :return: `True` for RSKj nodes
    """
    return client_version.lower().startswith("rskj/")


class Command(BaseCommand):
    help = """
    Check the tracing node (ETHEREUM_TRACING_NODE_URL) supports the queries used to index
    WHITELISTED_SAFES on L1 (ETH_L2_NETWORK=False) and is on the same chain as
    ETHEREUM_NODE_URL. Nothing is checked on L2 or with an empty whitelist (stock).
    """

    def handle(self, *args, **options):
        whitelisted_safes = get_whitelisted_safes()
        if settings.ETH_L2_NETWORK or not whitelisted_safes:
            self.stdout.write("Tracing support check not needed")
            return

        tracing = EthereumClient(settings.ETHEREUM_TRACING_NODE_URL)
        try:
            tracing_chain_id = tracing.get_chain_id()
            chain_id = get_chain_id()
            if tracing_chain_id != chain_id:
                raise CommandError(
                    f"Tracing node chainId {tracing_chain_id} does not match "
                    f"EthereumRPC chainId {chain_id}"
                )

            block_number = tracing.current_block_number - 1
            client_version = get_client_version(tracing)
            if is_rskj(client_version) and not settings.ETH_INTERNAL_TRACES_FIX_INPUTS:
                raise CommandError(
                    f"Tracing node {client_version} returns the transaction input as the "
                    "input of every internal call. Set ETH_INTERNAL_TRACES_FIX_INPUTS=True"
                )
            if settings.ETH_INTERNAL_NO_FILTER:
                pass
            elif settings.ETH_INTERNAL_TXS_FIND_USING_LOGS:
                # Same queries as `InternalTxIndexer` with a whitelist and logs. Any
                # node supports `eth_getLogs`, so check `trace_transaction` too
                tracing.slow_w3.eth.get_logs(
                    {
                        "fromBlock": block_number,
                        "toBlock": block_number,
                        "address": [min(whitelisted_safes)],
                    }
                )
                tx_hash = self._get_recent_tx_hash(tracing, block_number)
                if tx_hash:
                    tracing.tracing.trace_transactions([tx_hash])
            else:
                if is_rskj(client_version):
                    raise CommandError(
                        f"Tracing node {client_version} trace_filter only matches the "
                        "sender and receiver of the transaction, so it misses the Safe "
                        "traces. Set ETH_INTERNAL_TXS_FIND_USING_LOGS=True"
                    )
                # Same query as `InternalTxIndexer` with a whitelist
                tracing.tracing.trace_filter(
                    from_block=block_number,
                    to_block=block_number,
                    from_address=[min(whitelisted_safes)],
                )
            if (
                settings.ETH_INTERNAL_NO_FILTER
                or settings.ETH_INTERNAL_TXS_NUMBER_TRACE_BLOCKS
            ):
                tracing.tracing.trace_blocks([block_number])
        except CommandError:
            raise
        except Exception as e:
            raise CommandError(f"Tracing node check failed: {e}") from e

        self.stdout.write(
            self.style.SUCCESS(f"Tracing node chainId {chain_id} supports tracing")
        )

    def _get_recent_tx_hash(
        self, ethereum_client: EthereumClient, block_number: int, max_blocks: int = 100
    ) -> bytes | None:
        """
        :return: Hash of the last tx found from `block_number` backwards, `None` if the
            last `max_blocks` blocks have no txs
        """
        for number in range(block_number, max(block_number - max_blocks, -1), -1):
            transactions = ethereum_client.w3.eth.get_block(number)["transactions"]
            if transactions:
                return transactions[-1]
        return None
