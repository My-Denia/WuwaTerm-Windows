"""Choose remote HTTP, bundled managed Core, or source-mode direct execution."""

from __future__ import annotations

import os
import sys

from .api import ApiClient
from .config import MODE_DIRECT, MODE_REMOTE, ClientConfig
from .core_manager import CORE_EXECUTABLE_ENV
from .local_core_client import LocalCoreClient
from .managed_client import ManagedClient, ManagedDictionary
from .services.dictionary_bootstrap import DictionaryBootstrapService

DirectClient = LocalCoreClient | ManagedClient
Client = ApiClient | DirectClient


def create_dictionary_service(config: ClientConfig, *, data_dir=None):
    managed = getattr(sys, "frozen", False) or os.environ.get(CORE_EXECUTABLE_ENV, "").strip()
    service = ManagedDictionary if managed else DictionaryBootstrapService
    return service(data_dir=data_dir, base_url_prefix=config.dictionary_mirror_prefix)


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
    bootstrap: DictionaryBootstrapService | None = None,
) -> Client:
    """Build the client for ``config`` - the only constructor a view needs."""
    if client_mode(config) == MODE_REMOTE:
        return ApiClient.from_config(config)
    if bootstrap is None:
        bootstrap = create_dictionary_service(config)
    if isinstance(bootstrap, ManagedDictionary):
        return ManagedClient(config, bootstrap)
    return LocalCoreClient.from_config(config, bootstrap=bootstrap)
