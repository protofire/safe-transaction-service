from django.conf import settings

from safe_eth.eth import EthereumClient, EthereumNetwork, get_auto_ethereum_client


def get_chain_id() -> int:
    return get_auto_ethereum_client().get_chain_id()


def get_ethereum_network() -> EthereumNetwork:
    return EthereumNetwork(get_chain_id())


def build_ethereum_client(ethereum_node_url: str | None) -> EthereumClient:
    """
    Build a new `EthereumClient` for the provided node honoring the service RPC
    configuration, so it behaves like the client returned by `get_auto_ethereum_client()`.

    Only `batch_request_max_size` is taken from settings. The rest of the parameters
    keep the `EthereumClient` defaults the indexers used before.

    :param ethereum_node_url:
    :return: A new `EthereumClient` instance
    """
    return EthereumClient(
        ethereum_node_url,
        batch_request_max_size=settings.ETHEREUM_RPC_BATCH_REQUEST_MAX_SIZE,
    )
