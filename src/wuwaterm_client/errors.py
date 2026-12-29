"""Client-side error-code -> user-facing message mapping.

Message text lives in strings.py; this module only maps codes to it.

The codes in the first block below mirror the server's stable error taxonomy
(docs/api/openapi.json, ErrorDetailBody.code) so the client can branch on the
same enumerated values the API returns; matching an external wire contract's
constant names is not translation logic, it is just naming this client's
side of the same envelope. The codes in the second block are produced
entirely locally by this client (transport failures, user-initiated
cancellation, and a refusal to send the credential through an address or a
transport this client will not use) and are never sent by the server.
"""

from __future__ import annotations

from . import strings

# -- Codes mirrored from the server's stable error envelope ----------------

ERROR_UNAUTHORIZED = "unauthorized"
ERROR_FORBIDDEN = "forbidden"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_PAYLOAD_TOO_LARGE = "payload_too_large"
ERROR_INVALID_REQUEST = "invalid_request"
ERROR_INPUT_TOO_LONG = "input_too_long"
ERROR_LLM_UNAVAILABLE = "llm_unavailable"
ERROR_LLM_BUDGET_EXHAUSTED = "llm_budget_exhausted"
ERROR_KNOWLEDGE_UNAVAILABLE = "knowledge_unavailable"
# GET /v1/terms/localized answers 503 with this code when the mounted
# dictionary has no readable Japanese/Korean surfaces (Core ADR 0027).
ERROR_LOCALIZED_TERMS_UNAVAILABLE = "localized_terms_unavailable"
ERROR_INTERNAL = "internal"

# -- Codes produced only by this client -----------------------------------

ERROR_OFFLINE = "offline"
ERROR_TIMEOUT = "timeout"
ERROR_CANCELLED = "cancelled"
ERROR_UNSUPPORTED_CORE = "unsupported_core"
ERROR_CORE_DISCONNECTED = "core_disconnected"
ERROR_CORE_START_FAILED = "core_start_failed"
ERROR_UNKNOWN = "unknown"
# Raised before any request is sent, in three situations, of which only the
# first is worded into the message below and only the first is reachable by an
# owner:
#   1. the configured address would carry the device token to another machine
#      without transport protection;
#   2. the address is protected in transit but is not a usable base address at
#      all - embedded credentials, a query, a fragment, an unparseable port.
#      The settings dialog refuses these first with its own precise message,
#      and ClientConfig.load falls back to the default, so this arm exists to
#      keep the transport from being the most permissive layer, not to be
#      seen;
#   3. a caller-injected transport is not one this client can reason about, or
#      does not verify server certificates. Unreachable from the UI, from
#      configuration and from the packaged application.
ERROR_INSECURE_ENDPOINT = "insecure_endpoint"
# No server address is configured at all: the configuration file is missing,
# unreadable, malformed, or the address in it is not one this client will use.
# Distinct from the code above on purpose - "the address you set is unsafe"
# and "you have not set an address" send the owner to different places - and
# distinct from `offline`, which is what the client used to report when it
# silently substituted a development address for a missing setting.
ERROR_NOT_CONFIGURED = "not_configured"

MESSAGE_BY_CODE: dict[str, str] = {
    "document_core_required": "请更新 Core 后再翻译。查词仍可使用。",
    "document_too_long": "原文超过 20 万字，请分成几份再翻译。",
    "document_incomplete": "译文没有覆盖全部原文。请重试，已收到的段落会保留。",
    "document_no_progress": "这次没有译出新段落，请稍后重试。",
    ERROR_UNAUTHORIZED: strings.ERROR_MSG_UNAUTHORIZED,
    ERROR_FORBIDDEN: strings.ERROR_MSG_FORBIDDEN,
    ERROR_RATE_LIMITED: strings.ERROR_MSG_RATE_LIMITED,
    ERROR_PAYLOAD_TOO_LARGE: strings.ERROR_MSG_PAYLOAD_TOO_LARGE,
    ERROR_INVALID_REQUEST: strings.ERROR_MSG_INVALID_REQUEST,
    ERROR_INPUT_TOO_LONG: strings.ERROR_MSG_INPUT_TOO_LONG,
    ERROR_LLM_UNAVAILABLE: strings.ERROR_MSG_LLM_UNAVAILABLE,
    ERROR_LLM_BUDGET_EXHAUSTED: strings.ERROR_MSG_LLM_BUDGET_EXHAUSTED,
    ERROR_KNOWLEDGE_UNAVAILABLE: strings.ERROR_MSG_KNOWLEDGE_UNAVAILABLE,
    ERROR_LOCALIZED_TERMS_UNAVAILABLE: strings.ERROR_MSG_LOCALIZED_TERMS_UNAVAILABLE,
    ERROR_INTERNAL: strings.ERROR_MSG_INTERNAL,
    ERROR_OFFLINE: strings.ERROR_MSG_OFFLINE,
    ERROR_TIMEOUT: strings.ERROR_MSG_TIMEOUT,
    ERROR_CANCELLED: strings.STATUS_CANCELLED,
    ERROR_UNSUPPORTED_CORE: strings.ERROR_MSG_UNSUPPORTED_CORE,
    ERROR_CORE_DISCONNECTED: strings.ERROR_MSG_CORE_DISCONNECTED,
    ERROR_CORE_START_FAILED: strings.ERROR_MSG_CORE_START_FAILED,
    ERROR_UNKNOWN: strings.ERROR_MSG_UNKNOWN,
    ERROR_INSECURE_ENDPOINT: strings.ERROR_MSG_INSECURE_ENDPOINT,
    ERROR_NOT_CONFIGURED: strings.ERROR_MSG_NOT_CONFIGURED,
}


LLM_DETAIL_MESSAGE_BY_CODE: dict[str, str] = {
    "not_configured": strings.ERROR_MSG_LLM_DETAIL_NOT_CONFIGURED,
    "auth_failed": strings.ERROR_MSG_LLM_DETAIL_AUTH_FAILED,
    "insufficient_balance": strings.ERROR_MSG_LLM_DETAIL_INSUFFICIENT_BALANCE,
    "model_not_found": strings.ERROR_MSG_LLM_DETAIL_MODEL_NOT_FOUND,
    "invalid_parameters": strings.ERROR_MSG_LLM_DETAIL_INVALID_PARAMETERS,
    "timeout": strings.ERROR_MSG_LLM_DETAIL_TIMEOUT,
    "truncated_output": strings.ERROR_MSG_LLM_DETAIL_TRUNCATED_OUTPUT,
    "upstream_error": strings.ERROR_MSG_LLM_DETAIL_UPSTREAM_ERROR,
    "invalid_response": strings.ERROR_MSG_LLM_DETAIL_INVALID_RESPONSE,
    "connection_failed": strings.ERROR_MSG_LLM_DETAIL_CONNECTION_FAILED,
}


def known_llm_detail(code: str, detail: str | None) -> str | None:
    if (
        code == ERROR_LLM_UNAVAILABLE
        and isinstance(detail, str)
        and detail in LLM_DETAIL_MESSAGE_BY_CODE
    ):
        return detail
    return None


def message_for(code: str, detail: str | None = None) -> str:
    resolved = known_llm_detail(code, detail)
    if resolved is not None:
        return LLM_DETAIL_MESSAGE_BY_CODE[resolved]
    return MESSAGE_BY_CODE.get(code, strings.ERROR_MSG_UNKNOWN)


class ClientError(Exception):
    """Raised for any non-2xx API response or transport failure.

    ``code`` is a stable string a caller can branch on; ``detail`` is an
    optional allowlisted failure reason for ``llm_unavailable``; ``message``
    is the mapped user-facing text from strings.py. ``request_id`` and
    ``status_code`` are populated when the server produced them (never set
    for the client-only transport/cancellation codes).
    """

    def __init__(
        self,
        code: str,
        *,
        detail: str | None = None,
        request_id: str | None = None,
        status_code: int | None = None,
    ) -> None:
        self.code = code
        self.detail = known_llm_detail(code, detail)
        self.request_id = request_id
        self.status_code = status_code
        self.message = message_for(code, self.detail)
        super().__init__(f"{code}: {self.message}")


def error_status(exc: "ClientError") -> str:
    """One line for a status bar: the mapped message, plus the server's own
    request id when there is one.

    The id is the only handle the owner has when asking what happened on the
    other side; dropping it turns a traceable failure into an anecdote.
    """
    message = message_for(exc.code, exc.detail)
    if exc.request_id:
        return f"{message} | {strings.REQUEST_ID_LABEL.format(request_id=exc.request_id)}"
    return message
