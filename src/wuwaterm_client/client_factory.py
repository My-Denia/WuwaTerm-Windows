"""Choose remote HTTP or a managed local Core."""

from __future__ import annotations

from .api import ApiClient
from .config import MODE_DIRECT, MODE_REMOTE, ClientConfig
from .managed_client import ManagedClient, ManagedDictionary

DirectClient = ManagedClient
Client = ApiClient | ManagedClient


def create_dictionary_service(config: ClientConfig, *, data_dir=None) -> ManagedDictionary:
    return ManagedDictionary(data_dir=data_dir, base_url_prefix=config.dictionary_mirror_prefix)


def client_mode(config: ClientConfig) -> str:
    """The effective mode: an explicit setting, never an accident.

    ``ClientConfig.load`` has already applied the migration rule (an old file
    that only has an address is remote), so anything that is not the literal
    ``remote`` is direct.
    """
    return MODE_REMOTE if config.mode == MODE_REMOTE else MODE_DIRECT


def create_api_client(
    config: ClientConfig,
    *,
    bootstrap: ManagedDictionary | None = None,
) -> Client:
    """Build the client for ``config`` - the only constructor a view needs."""
    if client_mode(config) == MODE_REMOTE:
        return ApiClient.from_config(config)
    if bootstrap is None:
        bootstrap = create_dictionary_service(config)
    return ManagedClient(config, bootstrap)
