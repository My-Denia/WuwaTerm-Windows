"""Non-secret client settings, persisted as JSON under the per-user app data
directory.

The device token is never stored here, and never held by this module at
all: see credentials.py, which is the only place that touches it and keeps
it exclusively in the OS credential store.
"""

from __future__ import annotations

import dataclasses
import datetime
import ipaddress
import json
import math
import os
import tempfile
import urllib.parse
from pathlib import Path

import httpx

APP_DIR_NAME = "WuwaTerm"
CONFIG_FILE_NAME = "config.json"

# How this client reaches the translation core. ``remote`` talks to a WuwaTerm
# HTTP API over the network with a device token; ``direct`` runs the shared
# Core engine inside this process against local dictionary files and an
# OpenAI-compatible model endpoint. The two are one setting, not two programs:
# the workbench above them is the same.
MODE_DIRECT = "direct"
MODE_REMOTE = "remote"
MODE_VALUES = (MODE_DIRECT, MODE_REMOTE)
DEFAULT_MODE = MODE_DIRECT

# Direct mode's model settings. The endpoint is an ordinary OpenAI-compatible
# base URL and is held to the same predicate as the remote server address; the
# preset names one of Core's built-in provider profiles.
DEFAULT_LLM_PROVIDER_PRESET = "deepseek"
MAX_LLM_MODEL_CHARS = 200
MAX_PROVIDER_PRESET_CHARS = 64


@dataclasses.dataclass(frozen=True)
class LlmProviderPresetSpec:
    """Built-in direct-mode provider profile defaults shared by the dialogs."""

    key: str
    core_profile: str
    default_base_url: str
    default_model: str


LLM_PROVIDER_PRESETS: tuple[LlmProviderPresetSpec, ...] = (
    LlmProviderPresetSpec(
        key="deepseek",
        core_profile="deepseek",
        default_base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
    ),
    LlmProviderPresetSpec(
        key="openai",
        core_profile="openai",
        default_base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini",
    ),
    LlmProviderPresetSpec(
        key="custom",
        core_profile="omit_all",
        default_base_url="",
        default_model="",
    ),
)


def provider_preset_key(core_profile: str | None) -> str:
    """Map a stored Core provider profile name back to a UI preset key."""
    if core_profile in ("deepseek", "openai_compatible_deepseek"):
        return "deepseek"
    if core_profile in ("openai", "openai_reasoning"):
        return "openai"
    return "custom"


def provider_preset_spec(key: str) -> LlmProviderPresetSpec:
    for spec in LLM_PROVIDER_PRESETS:
        if spec.key == key:
            return spec
    return LLM_PROVIDER_PRESETS[-1]


def usable_llm_model(value: object) -> bool:
    """Whether ``value`` is a valid, non-empty model identifier."""
    return _stored_llm_model(value) is not None

# There is deliberately NO default server address. See ClientConfig.base_url.
DEFAULT_REQUEST_TIMEOUT_SECONDS = 10.0
DEFAULT_TRANSLATE_TIMEOUT_SECONDS = 100.0
# The same bounds the Settings dialog enforces. A hand-edited config file is
# the only way a value outside them can arrive, and "never raises" must not
# mean "passes a zero or a string straight into the HTTP client".
MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 600.0

# Appearance is a three-state preference, not a boolean: "follow the system"
# is a distinct choice from either fixed value, and the owner has to be able
# to pin one when the system setting is not what they want in front of them.
# The same three literals appear in theme.py, which deliberately imports
# nothing from here - see the note there, and the test that compares them.
APPEARANCE_SYSTEM = "system"
APPEARANCE_LIGHT = "light"
APPEARANCE_DARK = "dark"
APPEARANCE_VALUES = (APPEARANCE_SYSTEM, APPEARANCE_LIGHT, APPEARANCE_DARK)
DEFAULT_APPEARANCE = APPEARANCE_SYSTEM


# Recently opened manuscripts. The list lives here, in the per-user config,
# and nowhere else: a full path is personal data and must never reach a
# manuscript, an export, a log line or a request.
MAX_RECENT = 10
MAX_RECENT_PATH_CHARS = 4096
# A fingerprint, a short text revision and two spans (see ManuscriptView).
MAX_FINGERPRINT_CHARS = 160
MIN_PANEL_WIDTH = 120
MAX_PANEL_WIDTH = 2000
# A scrollbar value or text offset beyond this is a corrupt file, not a position.
_MAX_POSITION = 2**40
CURSOR_SIDES = ("source", "target")


@dataclasses.dataclass(frozen=True)
class RecentCursor:
    side: str
    # Raw scalar index into that side's text, not a Qt UTF-16 position.
    offset: int


@dataclasses.dataclass(frozen=True)
class RecentScroll:
    source: int = 0
    target: int = 0


@dataclasses.dataclass(frozen=True)
class RecentEntry:
    path: str
    opened_at: str
    cursor: RecentCursor | None = None
    scroll: RecentScroll = RecentScroll()
    # One occurrence of a semantic issue: fingerprint, text revision and spans.
    selected_issue_id: str | None = None
    panel_width: int | None = None


def recent_key(path: str) -> str:
    """What makes two stored paths the same file on this platform."""
    return os.path.normcase(path)


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _MAX_POSITION else None


def sanitize_recent_entry(raw: object) -> RecentEntry | None:
    """One entry from untrusted data, or None; the same check the loader uses."""
    if not isinstance(raw, dict):
        return None
    path = raw.get("path")
    if (not isinstance(path, str) or not path or len(path) > MAX_RECENT_PATH_CHARS
            or "\0" in path or not os.path.isabs(path)):
        return None
    opened_at = raw.get("opened_at")
    if not isinstance(opened_at, str) or len(opened_at) > 64:
        return None
    try:
        datetime.datetime.fromisoformat(opened_at)
    except ValueError:
        return None
    # Position fields are a convenience: a bad one costs the position, not
    # the entry.
    cursor = None
    raw_cursor = raw.get("cursor")
    if isinstance(raw_cursor, dict):
        offset = _count(raw_cursor.get("offset"))
        if raw_cursor.get("side") in CURSOR_SIDES and offset is not None:
            cursor = RecentCursor(raw_cursor["side"], offset)
    scroll = RecentScroll()
    raw_scroll = raw.get("scroll")
    if isinstance(raw_scroll, dict):
        source, target = _count(raw_scroll.get("source")), _count(raw_scroll.get("target"))
        if source is not None and target is not None:
            scroll = RecentScroll(source, target)
    issue = raw.get("selected_issue_id")
    if not isinstance(issue, str) or not issue or len(issue) > MAX_FINGERPRINT_CHARS:
        issue = None
    width = raw.get("panel_width")
    if (isinstance(width, bool) or not isinstance(width, int)
            or not MIN_PANEL_WIDTH <= width <= MAX_PANEL_WIDTH):
        width = None
    return RecentEntry(path, opened_at, cursor, scroll, issue, width)


def _stored_recent(value: object) -> tuple[RecentEntry, ...]:
    """The recent list from disk, entry by entry; never raises.

    No ``exists()`` here: a network share or removed drive must not slow or
    break start-up, and the menu checks when it is shown.
    """
    if not isinstance(value, list):
        return ()
    seen: set[str] = set()
    entries: list[RecentEntry] = []
    for raw in value:
        entry = sanitize_recent_entry(raw)
        if entry is None or recent_key(entry.path) in seen:
            continue
        seen.add(recent_key(entry.path))
        entries.append(entry)
        if len(entries) == MAX_RECENT:
            break
    return tuple(entries)


def app_data_dir() -> Path:
    """Per-user app data directory. ``%APPDATA%/WuwaTerm`` on Windows.

    ``%APPDATA%`` is the ROAMING profile (``…/AppData/Roaming``), which is
    where a setting that has to outlive a restart belongs. It is deliberately
    neither ``%LOCALAPPDATA%/Temp`` nor anything else a disk-cleanup tool
    treats as disposable: this file is the only record of which server the
    client talks to, and losing it now costs the owner that address rather
    than being papered over by a fallback.
    """
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / APP_DIR_NAME
    return Path.home() / ".config" / APP_DIR_NAME


def config_path(base_dir: Path | None = None) -> Path:
    return (base_dir if base_dir is not None else app_data_dir()) / CONFIG_FILE_NAME


def _sane_timeout(value: object, fallback: float) -> float:
    """A timeout from disk, clamped, or the default if it is not a number.

    Python's JSON parser accepts `NaN` and `Infinity`, and `min`/`max` pass
    NaN straight through, so a non-finite value would reach httpx as a
    deadline that never expires. Finiteness is checked, not assumed.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return fallback
    number = float(value)
    if not math.isfinite(number):
        return fallback
    return float(min(max(number, MIN_TIMEOUT_SECONDS), MAX_TIMEOUT_SECONDS))


def _is_loopback(hostname: str) -> bool:
    host = hostname.strip("[]").lower()
    if host in ("localhost", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def endpoint_is_confidential(value: object) -> bool:
    """Whether requests sent to `value` are protected in transit.

    True for `https://` (the client always verifies the server certificate,
    see api.py) and for plain `http://` to this machine's own loopback
    address, where the bytes never leave the host. False for everything
    else, including an address this function cannot parse: the client
    refuses what it cannot show to be safe rather than assuming it is.

    This is the whole of the client's transport-confidentiality policy, and
    it is deliberately independent of how the network path is arranged. The
    device token travels in a request header on every call, so an address
    that carries it in the clear to another machine is refused wherever it
    arrives from - the settings field, a hand-edited config file, or a
    caller constructing the transport directly.
    """
    if not isinstance(value, str):
        return False
    try:
        parsed = urllib.parse.urlsplit(value.strip())
    except ValueError:
        return False
    if not parsed.hostname:
        return False
    if parsed.scheme == "https":
        return True
    if parsed.scheme == "http":
        return _is_loopback(parsed.hostname)
    return False


def usable_base_url(value: object) -> bool:
    """Whether an address can actually be used to reach the service.

    A plain text field accepts `http://127.0.0.1:notaport` happily, and the
    result is a setting that fails every request until someone works out that
    the setting itself is wrong. Checked once, where it is entered and where
    it is read back from disk.
    """
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate:
        return False
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        parsed.port
    except ValueError:
        return False
    # Plain HTTP is only acceptable to this machine. Any other host must be
    # reached over the configured secure endpoint (https, certificate
    # verified); anything else carries the bearer credential over the wire in
    # the clear, and a mistyped or hand-edited address is exactly how that
    # happens by accident.
    if not endpoint_is_confidential(candidate):
        return False
    # A base address is a scheme, a host, a port and an optional path prefix.
    # A query or fragment on it is silently dropped when a request path is
    # joined onto it, so accepting one stores a setting that does not mean
    # what it says.
    if parsed.query or parsed.fragment:
        return False
    # Credentials do not belong in a stored address. This client authenticates
    # with a device token held in the credential store, and a username or
    # password embedded here would be written to a plain JSON file and sent as
    # a second, unmanaged credential.
    if parsed.username is not None or parsed.password is not None:
        return False
    # Last: hand it to the parser the client actually uses. urlsplit discards
    # an embedded control character silently, and httpx then refuses the same
    # string - which would have meant a saved address that prevents the
    # application from starting until the file is repaired by hand.
    try:
        httpx.URL(candidate)
    except (httpx.InvalidURL, ValueError, UnicodeError):
        return False
    return True


def usable_mirror_prefix(value: object) -> bool:
    """Whether ``value`` is a safe HTTPS prefix for pinned game-data fetches.

    Mirrors Core's ``wuwaterm.data_source._validate_base_url_prefix`` plus
    ``httpx.URL`` parsing: must be ``https://`` with a valid host/port, no
    embedded credentials, no query or fragment, and no ``.``/``..`` path
    traversal segments.
    """
    if not isinstance(value, str):
        return False
    cleaned = value.strip().rstrip("/")
    if not cleaned:
        return False
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    try:
        parsed.port
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.query or parsed.fragment:
        return False
    if any(seg in (".", "..") for seg in parsed.path.split("/") if seg):
        return False
    try:
        httpx.URL(cleaned)
    except (httpx.InvalidURL, ValueError, UnicodeError):
        return False
    return True


def normalize_mirror_prefix(value: object) -> str | None:
    """Return the normalized HTTPS mirror prefix, or ``None`` if unusable."""
    if not usable_mirror_prefix(value):
        return None
    assert isinstance(value, str)
    return value.strip().rstrip("/")


def _stored_appearance(value: object) -> str:
    """A stored appearance preference, or the default if it is not one of the
    three the application knows.

    A hand-edited file is the only way an unknown value can arrive, and the
    answer is the same one the rest of this module gives: fall back rather
    than carry something unusable into the UI. Unlike the address, falling
    back here costs nothing - it is a matter of taste, and the client can
    pick for itself.
    """
    if isinstance(value, str) and value in APPEARANCE_VALUES:
        return value
    return DEFAULT_APPEARANCE


def _stored_base_url(value: object) -> str | None:
    """A stored address, or None when there is not a usable one.

    Annotations are not runtime validation: a list here would reach httpx.
    What is NOT here is a fallback. This used to substitute a development
    address on this machine for anything it could not accept, and the result
    was the worst kind of failure - a client that looked configured, pointed
    at a port nothing was listening on, and reported "could not reach the
    server" for a configuration problem. A missing or unusable address is now
    reported as exactly that.
    """
    if not usable_base_url(value):
        return None
    return value.strip()


def _stored_mode(value: object) -> str | None:
    """A stored mode, or None if it is not one this client knows.

    None is not a mode: the caller falls back to the compatibility rule in
    ``ClientConfig.load`` (an address means remote, no address means direct).
    """
    if isinstance(value, str) and value in MODE_VALUES:
        return value
    return None


def _stored_optional_address(value: object) -> str | None:
    """An optional stored address, held to the same predicate as ``base_url``.

    The direct-mode model endpoint carries an API key on every request, so it
    gets exactly the transport rule the remote server address gets: https, or
    plain http only to this machine's loopback.
    """
    if value is None:
        return None
    if not usable_base_url(value):
        return None
    return value.strip()


def _stored_llm_model(value: object) -> str | None:
    """A model id: non-blank, bounded, and free of control characters."""
    if not isinstance(value, str):
        return None
    model = value.strip()
    if not model or len(model) > MAX_LLM_MODEL_CHARS:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in model):
        return None
    return model


def _stored_provider_preset(value: object) -> str:
    """A provider preset name, or the default.

    The name is checked here only for shape (ASCII word characters); whether
    it names a profile Core knows is resolved where the profile is used, by
    Core's own registry, so this file never carries a second copy of it.
    """
    if isinstance(value, str):
        preset = value.strip()
        if 0 < len(preset) <= MAX_PROVIDER_PRESET_CHARS and all(
            ch.isascii() and (ch.isalnum() or ch in "_-") for ch in preset
        ):
            return preset
    return DEFAULT_LLM_PROVIDER_PRESET


def stored_file_is_replaceable(base_dir: Path | None = None) -> bool:
    """Whether a background write may replace the file on disk.

    A file that exists but cannot be read as settings still holds the only
    record of the owner's server address, which they can repair by hand. The
    recent-files list must not overwrite it with defaults; an explicit
    settings change still may. A missing file is fine to create.
    """
    try:
        raw = json.loads(config_path(base_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict)


@dataclasses.dataclass(frozen=True)
class ClientConfig:
    """Non-secret client settings.

    ``base_url`` is ``None`` when this client has no server address it can
    use: the configuration file is missing, unreadable, malformed, or the
    address it holds is not one this client will send a device token to.
    That is the UNCONFIGURED state, and it is explicit on purpose - the file
    really did go missing on the owner's machine once (a reboot, an external
    cleanup tool; the credential in the OS store survived), and the silent
    substitution of a local development address turned "your setting is gone"
    into "the server is down".
    """

    base_url: str | None = None
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS
    translate_timeout_seconds: float = DEFAULT_TRANSLATE_TIMEOUT_SECONDS
    appearance: str = DEFAULT_APPEARANCE
    recent: tuple[RecentEntry, ...] = ()
    # ``direct`` (the shared Core runs here) or ``remote`` (a WuwaTerm HTTP
    # API). Appended after the pre-existing fields on purpose: a positional
    # constructor call written before this release keeps its meaning. When
    # omitted, an explicit ``base_url`` implies ``remote`` and an empty config
    # defaults to ``direct`` — matching the file migration rule in ``load``.
    mode: str = ""
    # Direct mode's OpenAI-compatible model endpoint, model id and Core
    # provider preset. The API key is not here - it lives in the OS
    # credential store under its own origin-scoped slot (credentials.py).
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_provider_preset: str = DEFAULT_LLM_PROVIDER_PRESET
    # Optional HTTPS base URL prefix passed to Core's
    # ``fetch_pinned_source_http(..., base_url_prefix=...)`` when fetching
    # pinned WutheringData sources for the local dictionary.
    dictionary_mirror_prefix: str | None = None
    # Privacy authorization for user-memory-context-v1, explicit and OFF by
    # default: when true (and the serving side lists the capability),
    # matched personal-glossary entries (including notes) and confirmed
    # translation-memory pairs may ride along on a translation request as
    # read-only references. Appended last like the fields above so older
    # positional constructions keep their meaning; a config file without it
    # loads as False.
    send_user_memory_references: bool = False
    zoom_percent: int = 100

    def __post_init__(self) -> None:
        if not self.mode:
            inferred = MODE_REMOTE if self.base_url is not None else DEFAULT_MODE
            object.__setattr__(self, "mode", inferred)

    @property
    def is_remote_mode(self) -> bool:
        """Whether this configuration selects a remote Core HTTP server."""
        return self.mode == MODE_REMOTE

    @property
    def is_direct_mode(self) -> bool:
        """Whether this configuration selects the embedded local Core engine."""
        return self.mode != MODE_REMOTE

    @property
    def is_remote_configured(self) -> bool:
        """Whether remote mode names a usable Core server address."""
        return self.base_url is not None

    @property
    def is_direct_llm_configured(self) -> bool:
        """Whether direct mode names a usable model endpoint and model id."""
        return self.llm_base_url is not None and self.llm_model is not None

    @property
    def is_configured(self) -> bool:
        """Whether the active mode's non-secret configuration is ready.

        Remote mode requires a usable Core server address (``base_url``).
        Direct mode requires a usable model endpoint and model id
        (``llm_base_url`` and ``llm_model``); local dictionary availability
        and OS keyring secrets are checked separately by the runtime.
        """
        if self.is_remote_mode:
            return self.is_remote_configured
        return self.is_direct_llm_configured

    @classmethod
    def load(cls, base_dir: Path | None = None) -> ClientConfig:
        """Load from disk. Never raises.

        Timeouts and the appearance preference fall back to their defaults,
        which are a matter of taste and which the client can pick for
        itself. The address does not: anything
        missing, unreadable, malformed or unusable leaves ``base_url`` as
        ``None`` and the client unconfigured.

        The read is ATTEMPTED rather than preceded by an existence check. A
        `path.exists()` in front of it was a second way to touch the file
        system, outside this try, and `stat` fails for reasons of its own -
        a denying ACL, an unreadable parent, an I/O error - none of which are
        "the file is not there". The exception escaped, and a client whose
        contract is "never raises, fall back to unconfigured" instead failed
        to start at all. Asking for the bytes answers both questions at once:
        `FileNotFoundError` and `PermissionError` are both `OSError`, and
        both mean this launch has no usable configuration.
        """
        path = config_path(base_dir)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        known_fields = {field.name for field in dataclasses.fields(cls)}
        filtered = {key: value for key, value in raw.items() if key in known_fields}
        defaults = cls()
        for name, fallback in (
            ("request_timeout_seconds", defaults.request_timeout_seconds),
            ("translate_timeout_seconds", defaults.translate_timeout_seconds),
        ):
            if name in filtered:
                filtered[name] = _sane_timeout(filtered[name], fallback)
        if "base_url" in filtered:
            filtered["base_url"] = _stored_base_url(filtered["base_url"])
        # Compatibility migration, applied only when the file has no explicit
        # mode: an address written by an older release means remote; no
        # address means this is a fresh install and direct is the default.
        # A file that names a mode keeps it, even an unusable one is repaired
        # by the same rule rather than silently flipping the client's mode.
        stored_mode = _stored_mode(filtered.get("mode"))
        if stored_mode is not None:
            filtered["mode"] = stored_mode
        else:
            filtered["mode"] = (
                MODE_REMOTE if filtered.get("base_url") is not None else MODE_DIRECT
            )
        filtered["llm_base_url"] = _stored_optional_address(filtered.get("llm_base_url"))
        filtered["llm_model"] = _stored_llm_model(filtered.get("llm_model"))
        filtered["llm_provider_preset"] = _stored_provider_preset(
            filtered.get("llm_provider_preset")
        )
        filtered["dictionary_mirror_prefix"] = normalize_mirror_prefix(
            filtered.get("dictionary_mirror_prefix")
        )
        # Only an actual JSON true authorizes sending local memory content;
        # anything else (missing, string, number) stays at the safe default.
        filtered["send_user_memory_references"] = (
            filtered.get("send_user_memory_references") is True
        )
        zoom = filtered.get("zoom_percent")
        if type(zoom) is not int or zoom not in range(90, 151, 10):
            filtered["zoom_percent"] = 100
        if "appearance" in filtered:
            filtered["appearance"] = _stored_appearance(filtered["appearance"])
        # Sanitised before construction: a hostile `recent` must not cost the
        # address and the other settings.
        filtered["recent"] = _stored_recent(filtered.get("recent"))
        try:
            return cls(**filtered)
        except TypeError:
            return cls()

    def save(self, base_dir: Path | None = None) -> None:
        """Write the settings to disk atomically.

        The bytes go to a temporary file in the SAME directory, are flushed
        to the device, and only then replace the target in one ``os.replace``
        call. What this buys: the target is never opened for truncation, so
        a crash, a power loss or a full disk part-way through a save cannot
        leave a truncated ``config.json`` behind. ``load`` would read that as
        malformed - and a malformed file now costs the owner their server
        address rather than being papered over by a fallback.

        What it does NOT claim: crash-ordering guarantees. There is no
        parent-directory fsync (a directory cannot be opened for one on
        Windows), so this bounds what a HALF-FINISHED WRITE can leave on
        disk, not what survives a power cut at an arbitrary instant.
        """
        path = config_path(base_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = dataclasses.asdict(self)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{CONFIG_FILE_NAME}.", dir=path.parent
        )
        try:
            # `mkstemp` returns a RAW descriptor, and `fdopen` is what takes
            # ownership of it - so a failure IN `fdopen` leaves the descriptor
            # open and owned by nobody. The cleanup below would then unlink a
            # file this process still holds a handle to, which on Windows
            # fails and leaks both. Ownership is transferred or the descriptor
            # is closed here; there is no third outcome.
            try:
                handle = os.fdopen(descriptor, "w", encoding="utf-8")
            except BaseException:
                os.close(descriptor)
                raise
            with handle:
                handle.write(json.dumps(payload, indent=2, sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            # A half-written temporary file left behind would accumulate in
            # the owner's profile, one per failed save.
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
