"""Tests for wuwaterm_client.credentials using an in-memory fake keyring
backend. The real Windows Credential Manager is never touched by these
tests."""

from __future__ import annotations

import keyring
import keyring.errors
from keyring.backend import KeyringBackend
import pytest

from wuwaterm_client import credentials
from wuwaterm_client.credentials import SERVICE_NAME


class _FakeKeyring(KeyringBackend):
    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        key = (service, username)
        if key not in self._store:
            raise keyring.errors.PasswordDeleteError("not found")
        del self._store[key]


@pytest.fixture()
def fake_keyring():
    previous = keyring.get_keyring()
    backend = _FakeKeyring()
    keyring.set_keyring(backend)
    try:
        yield backend
    finally:
        keyring.set_keyring(previous)


def test_no_token_stored_initially(fake_keyring) -> None:
    assert credentials.read_token() is None
    assert credentials.has_token() is False


def test_store_and_read_token(fake_keyring) -> None:
    credentials.store_token("wtd1.deadbeef.secret")
    assert credentials.read_token() == "wtd1.deadbeef.secret"
    assert credentials.has_token() is True


def test_store_token_overwrites_previous(fake_keyring) -> None:
    credentials.store_token("wtd1.deadbeef.first")
    credentials.store_token("wtd1.deadbeef.second")
    assert credentials.read_token() == "wtd1.deadbeef.second"


def test_delete_token(fake_keyring) -> None:
    credentials.store_token("wtd1.deadbeef.secret")
    credentials.delete_token()
    assert credentials.read_token() is None
    assert credentials.has_token() is False


def test_delete_token_when_absent_does_not_raise(fake_keyring) -> None:
    credentials.delete_token()
    assert credentials.read_token() is None


def test_active_backend_name_reflects_current_backend(fake_keyring) -> None:
    assert credentials.active_backend_name() == "_FakeKeyring"


def test_service_name_is_stable() -> None:
    assert SERVICE_NAME == "WuwaTerm"


def test_a_store_that_cannot_be_read_is_reported_not_raised(monkeypatch) -> None:
    """The vault can be temporarily unavailable.

    A raw backend exception escaped into whichever caller was running: during
    start-up, before a window existed, or from inside a request, where it
    bypassed every view's error handling.
    """
    import keyring
    import keyring.errors

    from wuwaterm_client import credentials

    def explode(*args, **kwargs):
        raise keyring.errors.KeyringError("vault unavailable")

    monkeypatch.setattr(keyring, "get_password", explode)

    with pytest.raises(credentials.CredentialStoreUnavailable):
        credentials.read_token()
    # The question "is one stored" still has an answer.
    assert credentials.has_token() is False


def test_a_store_that_cannot_be_written_is_reported_not_raised(monkeypatch) -> None:
    import keyring
    import keyring.errors

    from wuwaterm_client import credentials

    def explode(*args, **kwargs):
        raise keyring.errors.PasswordSetError("vault unavailable")

    monkeypatch.setattr(keyring, "set_password", explode)

    with pytest.raises(credentials.CredentialStoreUnavailable):
        credentials.store_token("wtd1.device.secret")


def test_forgetting_reports_a_vault_that_is_unavailable(monkeypatch) -> None:
    """Nothing to delete and cannot reach the vault are different outcomes."""
    import keyring
    import keyring.errors

    from wuwaterm_client import credentials

    def missing(*args, **kwargs):
        raise keyring.errors.PasswordDeleteError("no such entry")

    monkeypatch.setattr(keyring, "delete_password", missing)
    credentials.delete_token()  # forgetting what is not there is fine

    def unavailable(*args, **kwargs):
        raise keyring.errors.KeyringError("vault unavailable")

    monkeypatch.setattr(keyring, "delete_password", unavailable)
    with pytest.raises(credentials.CredentialStoreUnavailable):
        credentials.delete_token()


def test_a_native_backend_failure_is_normalized_too(monkeypatch) -> None:
    """WinVaultKeyring re-raises pywintypes.error, which is not a KeyringError.

    This module is the only boundary to that native component, and every
    failure of it means the same thing here.
    """
    import keyring

    from wuwaterm_client import credentials

    class _NativeError(Exception):
        """Stands in for pywintypes.error, which is not a KeyringError."""

    def explode(*args, **kwargs):
        raise _NativeError("(5, 'CredDelete', 'Access is denied.')")

    monkeypatch.setattr(keyring, "delete_password", explode)
    with pytest.raises(credentials.CredentialStoreUnavailable):
        credentials.delete_token()

    monkeypatch.setattr(keyring, "get_password", explode)
    with pytest.raises(credentials.CredentialStoreUnavailable):
        credentials.read_token()
    assert credentials.has_token() is False

    monkeypatch.setattr(keyring, "set_password", explode)
    with pytest.raises(credentials.CredentialStoreUnavailable):
        credentials.store_token("wtd1.device.secret")


def test_origin_normalization_and_strict_isolation(fake_keyring) -> None:
    assert credentials.credential_origin("HTTPS://Example.COM:443/wuwaterm-api/?a=1#f") == "https://example.com"
    assert credentials.credential_origin("http://127.0.0.1:80/api") == "http://127.0.0.1"
    assert credentials.credential_origin("https://[::1]:8443/root") == "https://[::1]:8443"
    assert credentials.credential_origin("https://user:pass@example.com") is None
    assert credentials.credential_origin(None) is None
    assert credentials.credential_origin("   ") is None

    credentials.store_token("wtd1.legacy.secret")
    credentials.store_token("wtd1.serverA.secret", origin="https://server-a.example/api")

    assert credentials.read_token(origin="HTTPS://server-a.example:443/other/") == "wtd1.serverA.secret"
    assert credentials.has_token(origin="https://server-a.example") is True
    assert credentials.read_token(origin="https://server-b.example") is None
    assert credentials.has_token(origin="https://server-b.example") is False
    assert credentials.read_token(origin=None) is None
    assert credentials.has_token(origin=None) is False

    with pytest.raises(ValueError):
        credentials.store_token("wtd1.unscoped", origin=None)


def test_migrate_legacy_token_once_per_origin(fake_keyring) -> None:
    credentials.store_token("wtd1.old.secret")
    assert credentials.migrate_legacy_token("https://server-a.example/api") is True
    assert credentials.read_token(origin="https://server-a.example") == "wtd1.old.secret"
    assert credentials.read_token() is None
    assert credentials.read_token(origin="https://server-b.example") is None
    assert credentials.migrate_legacy_token("https://server-a.example") is False


# -- the direct-mode model key has its own slot ----------------------------


def test_llm_api_key_is_isolated_from_the_device_token(fake_keyring) -> None:
    origin = "https://models.example.invalid"
    credentials.store_token("wtd1.device.secret", origin="https://server.example.invalid")
    credentials.store_llm_api_key("sk-model", origin=origin)

    assert credentials.read_llm_api_key(origin=origin) == "sk-model"
    assert credentials.has_llm_api_key(origin=origin) is True
    # Neither credential is visible through the other's slot.
    assert credentials.read_token(origin="https://server.example.invalid") == "wtd1.device.secret"
    assert credentials.read_token(origin=origin) is None
    assert credentials.read_llm_api_key(origin="https://server.example.invalid") is None


def test_llm_api_key_refuses_an_originless_slot(fake_keyring) -> None:
    assert credentials.read_llm_api_key(origin=None) is None
    assert credentials.has_llm_api_key(origin=None) is False
    credentials.delete_llm_api_key(origin=None)  # nothing to forget is success
    with pytest.raises(ValueError):
        credentials.store_llm_api_key("sk-model", origin=None)


def test_llm_api_key_can_be_deleted_once(fake_keyring) -> None:
    origin = "https://models.example.invalid"
    credentials.store_llm_api_key("sk-model", origin=origin)
    credentials.delete_llm_api_key(origin=origin)
    assert credentials.read_llm_api_key(origin=origin) is None
    # Deleting again is not an error.
    credentials.delete_llm_api_key(origin=origin)
