"""Tests for wuwaterm_client.config."""

from __future__ import annotations

import json
from pathlib import Path

from wuwaterm_client.config import (
    APPEARANCE_DARK,
    APPEARANCE_VALUES,
    DEFAULT_APPEARANCE,
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    DEFAULT_TRANSLATE_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    ClientConfig,
    config_path,
    normalize_mirror_prefix,
    usable_base_url,
    usable_mirror_prefix,
)


def test_config_file_never_contains_the_credential(tmp_path: Path) -> None:
    config = ClientConfig(
        base_url="http://127.0.0.1:9000",
        request_timeout_seconds=5.0,
        translate_timeout_seconds=30.0,
    )
    config.save(base_dir=tmp_path)

    path = config_path(tmp_path)
    assert path.exists()
    raw_text = path.read_text(encoding="utf-8")

    for forbidden in ("token", "authorization", "bearer", "wtd1."):
        assert forbidden not in raw_text.lower()

    data = json.loads(raw_text)
    assert set(data) == {
        "base_url",
        "request_timeout_seconds",
        "translate_timeout_seconds",
        "appearance",
        "zoom_percent",
        "recent",
        "mode",
        "llm_base_url",
        "llm_model",
        "llm_provider_preset",
        "dictionary_mirror_prefix",
        "send_user_memory_references",
    }


def test_config_round_trip(tmp_path: Path) -> None:
    original = ClientConfig(
        base_url="https://example.local:8787", request_timeout_seconds=12.0
    )
    original.save(base_dir=tmp_path)

    loaded = ClientConfig.load(base_dir=tmp_path)
    assert loaded == original


def test_config_load_missing_file_returns_defaults(tmp_path: Path) -> None:
    loaded = ClientConfig.load(base_dir=tmp_path)
    assert loaded == ClientConfig()
    # The timeouts are the client's own business; the address is not.
    assert loaded.base_url is None


def test_config_load_malformed_file_returns_defaults(tmp_path: Path) -> None:
    path = config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json at all {{{", encoding="utf-8")
    loaded = ClientConfig.load(base_dir=tmp_path)
    assert loaded == ClientConfig()
    assert loaded.base_url is None


def test_config_load_ignores_unrecognized_keys(tmp_path: Path) -> None:
    path = config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"base_url": "http://127.0.0.1:9001", "some_future_field": "ignored"}
        ),
        encoding="utf-8",
    )
    loaded = ClientConfig.load(base_dir=tmp_path)
    assert loaded.base_url == "http://127.0.0.1:9001"


def test_a_hand_edited_timeout_is_clamped_rather_than_trusted(tmp_path) -> None:
    """`load` never raises, which must not mean it never checks.

    The Settings dialog cannot produce these values; a hand-edited config file
    can, and a zero or negative timeout would go straight into the HTTP
    client.
    """
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "base_url": "http://127.0.0.1:8787",
                "request_timeout_seconds": 0,
                "translate_timeout_seconds": 100000,
            }
        ),
        encoding="utf-8",
    )

    config = ClientConfig.load(tmp_path)

    assert config.request_timeout_seconds == MIN_TIMEOUT_SECONDS
    assert config.translate_timeout_seconds == MAX_TIMEOUT_SECONDS


def test_a_non_numeric_timeout_falls_back_to_the_default(tmp_path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"request_timeout_seconds": "soon"}), encoding="utf-8"
    )

    config = ClientConfig.load(tmp_path)

    assert config.request_timeout_seconds == DEFAULT_REQUEST_TIMEOUT_SECONDS


def test_a_non_finite_timeout_falls_back_to_the_default(tmp_path) -> None:
    """Python's JSON parser accepts NaN, and min/max pass it through."""
    (tmp_path / "config.json").write_text(
        '{"request_timeout_seconds": NaN, "translate_timeout_seconds": Infinity}',
        encoding="utf-8",
    )

    config = ClientConfig.load(tmp_path)

    assert config.request_timeout_seconds == DEFAULT_REQUEST_TIMEOUT_SECONDS
    assert config.translate_timeout_seconds == DEFAULT_TRANSLATE_TIMEOUT_SECONDS


def test_a_base_url_of_the_wrong_type_leaves_the_client_unconfigured(tmp_path) -> None:
    """Annotations are not runtime validation: a list would reach httpx."""
    (tmp_path / "config.json").write_text(
        json.dumps({"base_url": ["http://127.0.0.1:8787"]}), encoding="utf-8"
    )

    assert ClientConfig.load(tmp_path).base_url is None


def test_the_appearance_preference_survives_a_round_trip(tmp_path: Path) -> None:
    """The reason the key set above grew: "follow the system" is the default,
    and an owner who pins dark has to still have it pinned next launch."""
    ClientConfig(base_url="https://api.example.invalid", appearance=APPEARANCE_DARK, zoom_percent=130).save(
        base_dir=tmp_path
    )

    assert ClientConfig.load(tmp_path).appearance == APPEARANCE_DARK
    assert ClientConfig.load(tmp_path).zoom_percent == 130


def test_an_appearance_value_the_client_does_not_know_falls_back(tmp_path) -> None:
    """A hand-edited file is the only way one can arrive, and an unknown value
    must not reach the theme loader as though it named a scheme."""
    for written in ("midnight", "", 3, None, ["dark"]):
        (tmp_path / "config.json").write_text(
            json.dumps({"appearance": written}), encoding="utf-8"
        )
        assert ClientConfig.load(tmp_path).appearance == DEFAULT_APPEARANCE

    assert DEFAULT_APPEARANCE in APPEARANCE_VALUES


def test_an_address_that_cannot_be_used_is_recognized() -> None:
    """The port is the case a text field will not catch on its own."""
    assert usable_base_url("http://127.0.0.1:8787")
    assert usable_base_url("https://example.invalid/api")
    assert not usable_base_url("http://127.0.0.1:notaport")
    assert not usable_base_url("127.0.0.1:8787")
    assert not usable_base_url("ftp://127.0.0.1")
    assert not usable_base_url("http://")
    assert not usable_base_url("")
    assert not usable_base_url(None)


def test_an_unusable_saved_address_leaves_the_client_unconfigured(tmp_path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"base_url": "http://127.0.0.1:notaport"}), encoding="utf-8"
    )

    assert ClientConfig.load(tmp_path).base_url is None


def test_plain_http_is_only_accepted_for_this_machine() -> None:
    """A remote http:// address carries the bearer credential in the clear."""
    assert usable_base_url("http://127.0.0.1:8787")
    assert usable_base_url("http://localhost:8787")
    assert usable_base_url("http://[::1]:8787")
    assert not usable_base_url("http://192.0.2.10:8787")
    assert not usable_base_url("http://api.example.invalid")
    # TLS anywhere is fine.
    assert usable_base_url("https://api.example.invalid")


def test_a_base_address_may_not_carry_a_query_or_fragment() -> None:
    """Joining a request path onto it drops them, so the setting would lie."""
    assert usable_base_url("https://api.example.invalid/prefix")
    assert not usable_base_url("https://api.example.invalid/?x=1")
    assert not usable_base_url("https://api.example.invalid/#part")


def test_an_address_may_not_carry_credentials() -> None:
    """The device token lives in the credential store, not in a JSON file."""
    assert not usable_base_url("https://user:pass@api.example.invalid")
    assert not usable_base_url("https://user@api.example.invalid")


def test_an_address_the_client_itself_cannot_parse_is_refused() -> None:
    """urlsplit drops an embedded control character; httpx refuses it.

    Saving one produced an address that prevented the application from
    starting until the file was repaired by hand.
    """
    assert not usable_base_url("https://\texample.invalid")
    assert not usable_base_url("https://exa\nmple.invalid")


def test_default_translate_timeout_exceeds_core_request_budget() -> None:
    """Client translate timeout leaves headroom above Core's 90 s request budget."""
    assert DEFAULT_TRANSLATE_TIMEOUT_SECONDS == 100.0


# -- mode and direct-mode model settings (managed Core) --------------------


def test_an_old_file_with_an_address_is_migrated_to_remote(tmp_path) -> None:
    """A release before this one only knew a server address."""
    config_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    config_path(tmp_path).write_text(
        json.dumps({"base_url": "https://api.example.invalid"}), encoding="utf-8"
    )

    loaded = ClientConfig.load(tmp_path)

    assert loaded.base_url == "https://api.example.invalid"
    assert loaded.mode == "remote"


def test_an_old_file_without_an_address_is_direct(tmp_path) -> None:
    config_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    config_path(tmp_path).write_text(
        json.dumps({"appearance": "dark"}), encoding="utf-8"
    )

    loaded = ClientConfig.load(tmp_path)

    assert loaded.base_url is None
    assert loaded.mode == "direct"


def test_an_explicit_mode_wins_over_the_migration(tmp_path) -> None:
    config_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    config_path(tmp_path).write_text(
        json.dumps({"mode": "direct", "base_url": "https://api.example.invalid"}),
        encoding="utf-8",
    )

    assert ClientConfig.load(tmp_path).mode == "direct"


def test_an_unknown_mode_falls_back_to_the_address_rule(tmp_path) -> None:
    config_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    config_path(tmp_path).write_text(
        json.dumps({"mode": "sideways", "base_url": "https://api.example.invalid"}),
        encoding="utf-8",
    )

    assert ClientConfig.load(tmp_path).mode == "remote"


def test_the_model_endpoint_is_held_to_the_transport_rule(tmp_path) -> None:
    config_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    config_path(tmp_path).write_text(
        json.dumps(
            {
                "mode": "direct",
                "llm_base_url": "http://192.0.2.10:8080/v1",
                "llm_model": "  some-model  ",
            }
        ),
        encoding="utf-8",
    )

    loaded = ClientConfig.load(tmp_path)

    # Plain HTTP to another machine would put the model key on the wire.
    assert loaded.llm_base_url is None
    assert loaded.llm_model == "some-model"


def test_a_secure_model_endpoint_survives_and_a_control_character_does_not(tmp_path) -> None:
    config_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    config_path(tmp_path).write_text(
        json.dumps(
            {
                "llm_base_url": "https://models.example.invalid/v1",
                "llm_model": "bad\u0000model",
                "llm_provider_preset": "not a preset!",
            }
        ),
        encoding="utf-8",
    )

    loaded = ClientConfig.load(tmp_path)

    assert loaded.llm_base_url == "https://models.example.invalid/v1"
    assert loaded.llm_model is None
    assert loaded.llm_provider_preset == "deepseek"


def test_readiness_separates_direct_and_remote_modes() -> None:
    """Mode readiness must not conflate a remote address with direct LLM config."""
    fresh = ClientConfig()
    assert fresh.is_direct_mode is True
    assert fresh.is_remote_mode is False
    assert fresh.is_direct_llm_configured is False
    assert fresh.is_remote_configured is False
    assert fresh.is_configured is False

    # Direct mode with a leftover remote base_url is NOT configured for direct LLM.
    direct_with_stale_remote = ClientConfig(
        mode="direct", base_url="https://api.example.invalid"
    )
    assert direct_with_stale_remote.is_direct_mode is True
    assert direct_with_stale_remote.is_remote_configured is True
    assert direct_with_stale_remote.is_direct_llm_configured is False
    assert direct_with_stale_remote.is_configured is False

    # Direct mode needs both a usable LLM endpoint and model name.
    direct_ready = ClientConfig(
        mode="direct",
        llm_base_url="https://api.deepseek.com/v1",
        llm_model="deepseek-chat",
    )
    assert direct_ready.is_direct_llm_configured is True
    assert direct_ready.is_configured is True

    direct_missing_model = ClientConfig(
        mode="direct",
        llm_base_url="https://api.deepseek.com/v1",
    )
    assert direct_missing_model.is_direct_llm_configured is False
    assert direct_missing_model.is_configured is False

    # Remote mode with direct LLM settings but no server base_url is NOT configured.
    remote_missing_server = ClientConfig(
        mode="remote",
        llm_base_url="https://api.deepseek.com/v1",
        llm_model="deepseek-chat",
    )
    assert remote_missing_server.is_remote_mode is True
    assert remote_missing_server.is_remote_configured is False
    assert remote_missing_server.is_direct_llm_configured is True
    assert remote_missing_server.is_configured is False

    remote_ready = ClientConfig(mode="remote", base_url="https://api.example.invalid")
    assert remote_ready.is_remote_configured is True
    assert remote_ready.is_configured is True


def test_dictionary_mirror_prefix_validation_and_persistence(tmp_path: Path) -> None:
    """Custom data mirror prefix matches Core's HTTPS-only no-traversal rules."""
    assert usable_mirror_prefix("https://mirror.example.invalid/Arikatsu/WutheringWaves_Data/")
    assert (
        normalize_mirror_prefix("  https://mirror.example.invalid/data/  ")
        == "https://mirror.example.invalid/data"
    )
    # Core's fetch_pinned_source_http refuses plain HTTP even for loopback.
    assert not usable_mirror_prefix("http://127.0.0.1:8080/mirror")
    assert not usable_mirror_prefix("http://mirror.example.invalid/data")
    assert not usable_mirror_prefix("https://user:pass@mirror.example.invalid/data")
    assert not usable_mirror_prefix("https://mirror.example.invalid/data?token=1")
    assert not usable_mirror_prefix("https://mirror.example.invalid/data#frag")
    assert not usable_mirror_prefix("https://mirror.example.invalid/a/../b")
    assert not usable_mirror_prefix("https://mirror.example.invalid/a/./b")
    assert not usable_mirror_prefix("https://\tmirror.example.invalid/data")
    assert not usable_mirror_prefix("")
    assert not usable_mirror_prefix(None)

    # Valid mirror prefix round-trips normalized without trailing slash.
    saved = ClientConfig(
        mode="direct",
        dictionary_mirror_prefix="https://mirror.example.invalid/WutheringData/",
    )
    saved.save(base_dir=tmp_path)
    loaded = ClientConfig.load(tmp_path)
    assert loaded.dictionary_mirror_prefix == "https://mirror.example.invalid/WutheringData"

    # Unusable hand-edited mirror prefix falls back to None without losing other fields.
    config_path(tmp_path).write_text(
        json.dumps(
            {
                "mode": "direct",
                "llm_base_url": "https://api.deepseek.com/v1",
                "dictionary_mirror_prefix": "http://mirror.example.invalid/bad",
            }
        ),
        encoding="utf-8",
    )
    repaired = ClientConfig.load(tmp_path)
    assert repaired.dictionary_mirror_prefix is None
    assert repaired.llm_base_url == "https://api.deepseek.com/v1"


def test_send_user_memory_references_is_opt_in_and_only_true_loads(tmp_path: Path) -> None:
    """The privacy authorization defaults off; anything but JSON true stays off."""
    assert ClientConfig().send_user_memory_references is False

    saved = ClientConfig(mode="direct", send_user_memory_references=True)
    saved.save(base_dir=tmp_path)
    assert ClientConfig.load(tmp_path).send_user_memory_references is True

    for bogus in ("yes", 1, "true"):
        config_path(tmp_path).write_text(
            json.dumps({"mode": "direct", "send_user_memory_references": bogus}),
            encoding="utf-8",
        )
        assert ClientConfig.load(tmp_path).send_user_memory_references is False

    config_path(tmp_path).write_text(
        json.dumps({"mode": "direct"}), encoding="utf-8"
    )
    assert ClientConfig.load(tmp_path).send_user_memory_references is False
