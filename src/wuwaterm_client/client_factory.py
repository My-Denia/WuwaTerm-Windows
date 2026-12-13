"""The one seam between the workbench and the two ways of reaching Core.

``ApiClient`` speaks the HTTP API to a WuwaTerm server; ``LocalCoreClient``
runs the same Core engine in this process. Both offer the workbench's call
surface (``document_controller.WorkbenchApiClient``), so the views never
need to know which one they hold - this module is the only place that
decides, and it decides from one stored setting.

PR 1 of the embedded-Core work adds the seam and leaves the window on the
remote client: the dialogs and the hot switch are the next change. Keeping
the choice here means that switch touches one line, not every view.
"""

from __future__ import annotations

from .api import ApiClient
from .config import MODE_DIRECT, MODE_REMOTE, ClientConfig
from .local_core_client import LocalCoreClient
from .services.dictionary_bootstrap import DictionaryBootstrapService

# The concrete client types. A union, not a new protocol: both already
# satisfy ``WorkbenchApiClient``, and a second structural type would only be
# a place for the two to drift apart.
Client = ApiClient | LocalCoreClient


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
    return LocalCoreClient.from_config(config, bootstrap=bootstrap)
