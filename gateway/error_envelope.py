"""Single owner of user-facing provider-failure text.

Before this module, every chat surface grew its own fallback string. The worst
of them was ``"The model provider failed after retries."`` — wrong three ways
at once: it blamed the provider when the request was ours, implied retries had
happened when a 400 is never retried, and hid the one field that identified
the real problem. A payload bug, a billing notice and an invalid API key all
rendered identically, which is what turned a one-line defect into a morning of
guesswork on 2026-08-07.

The contract now:

* Adapters do NOT write failure prose. They build a
  :class:`ProviderErrorEnvelope` and hand it to :func:`render_provider_error`.
  That function is the ONLY place user-facing failure text is produced.
* An envelope that cannot be classified is *structurally* required to carry
  both an ``incident_id`` and an ``http_status``. This is enforced by
  ``__post_init__`` and by the required keyword-only parameters of
  :func:`render_unclassified` — not by convention, and not by a comment
  asking the next author to remember.

Kept dependency-light on purpose: no agent/gateway imports, so it can be
unit-tested without standing up the whole stack.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, field
from typing import Optional

__all__ = [
    "ErrorClass",
    "ProviderErrorEnvelope",
    "new_incident_id",
    "render_provider_error",
    "render_unclassified",
]


def new_incident_id() -> str:
    """Return a short correlation id shared by the chat reply and the logs."""
    return "inc_" + uuid.uuid4().hex[:8]


class ErrorClass(enum.Enum):
    """Why the call failed, at the granularity the user's next action depends on."""

    AUTH = "auth"                 # credentials rejected — fix the key
    RATE_LIMIT = "rate_limit"     # throttled / usage-capped — wait or raise cap
    POLICY = "policy"             # provider refused on policy grounds
    CLIENT_ERROR = "client_error"  # our request was malformed — terminal, no retry
    SERVER_ERROR = "server_error"  # provider-side 5xx — retried before surfacing
    TRANSPORT = "transport"       # never got an HTTP response (connect/timeout)
    UNCLASSIFIED = "unclassified"  # we got a status but recognise nothing


#: Classes whose renderers require a status code to say anything true.
_STATUS_REQUIRED = frozenset(
    {
        ErrorClass.CLIENT_ERROR,
        ErrorClass.SERVER_ERROR,
        ErrorClass.UNCLASSIFIED,
    }
)


@dataclass(frozen=True)
class ProviderErrorEnvelope:
    """Structured description of a provider failure.

    Args:
        error_class: Which bucket the failure falls in.
        http_status: The HTTP status, when a response was actually received.
            REQUIRED for ``CLIENT_ERROR``, ``SERVER_ERROR`` and
            ``UNCLASSIFIED`` — those renderers cannot produce a true sentence
            without it.
        provider_message: The provider's own message. MUST already be redacted
            by the caller; this module never sees raw bodies and does no
            redaction of its own.
        error_type: Machine-readable provider error type, e.g.
            ``invalid_request_error``.
        incident_id: Correlation id tying this chat reply to the log record.
            REQUIRED for ``UNCLASSIFIED``: an unrecognised failure is useless
            to the user unless they can point us at the log line.
    """

    error_class: ErrorClass
    http_status: Optional[int] = None
    provider_message: str = ""
    error_type: str = ""
    incident_id: Optional[str] = field(default=None)

    def __post_init__(self) -> None:
        if not isinstance(self.error_class, ErrorClass):
            raise TypeError(
                "error_class must be an ErrorClass, got %r" % (self.error_class,)
            )

        if self.error_class in _STATUS_REQUIRED and self.http_status is None:
            raise ValueError(
                "ProviderErrorEnvelope(%s) requires http_status: the renderer "
                "cannot describe this failure truthfully without it."
                % self.error_class.value
            )

        # The unclassified path is the one that historically produced a
        # confident-sounding, information-free sentence. Make it impossible to
        # construct without the two fields that make it actionable.
        if self.error_class is ErrorClass.UNCLASSIFIED and not self.incident_id:
            raise ValueError(
                "ProviderErrorEnvelope(unclassified) requires incident_id: an "
                "unrecognised failure must be traceable to a log record."
            )


def _status_suffix(status: Optional[int]) -> str:
    return f" (HTTP {status})" if status else ""


def _said(provider_message: str) -> str:
    return f" Provider said: {provider_message}" if provider_message else ""


def _incident_suffix(incident_id: Optional[str]) -> str:
    return f" Incident {incident_id}." if incident_id else ""


def render_unclassified(*, incident_id: str, http_status: int) -> str:
    """Render the unrecognised-failure case.

    Both parameters are keyword-only and have NO defaults: the unclassified
    path physically cannot render without a status and an incident id. That is
    the whole point of this signature — do not add defaults.
    """
    if not incident_id:
        raise ValueError("render_unclassified requires a non-empty incident_id")
    if http_status is None:
        raise ValueError("render_unclassified requires an http_status")
    return (
        f"⚠️ The model provider call failed with an unrecognised error "
        f"(HTTP {http_status}). This was not matched by any known failure "
        f"class, so treat the category as unknown rather than assuming a "
        f"cause. Incident {incident_id} — the full provider response is in "
        f"the gateway logs under that id."
    )


def render_provider_error(envelope: ProviderErrorEnvelope) -> str:
    """Render an envelope to user-safe chat text. The ONLY such renderer.

    ``envelope.provider_message`` is surfaced verbatim, so it must already be
    redacted upstream (see ``gateway.run._extract_gateway_provider_message``,
    which redacts unconditionally regardless of caller).
    """
    if not isinstance(envelope, ProviderErrorEnvelope):
        raise TypeError(
            "render_provider_error expects a ProviderErrorEnvelope, got %r. "
            "Adapters must not pass raw strings — build an envelope."
            % type(envelope).__name__
        )

    cls = envelope.error_class
    status = envelope.http_status
    msg = envelope.provider_message
    incident = _incident_suffix(envelope.incident_id)

    if cls is ErrorClass.AUTH:
        return (
            f"⚠️ Provider authentication failed{_status_suffix(status)}."
            f"{_said(msg)} Check the configured credentials; raw provider "
            f"details are in the gateway logs.{incident}"
        )

    if cls is ErrorClass.RATE_LIMIT:
        return (
            f"⏱️ The model provider is rate-limiting or usage-capping requests"
            f"{_status_suffix(status)}.{_said(msg)}{incident}"
        )

    if cls is ErrorClass.POLICY:
        return (
            f"⚠️ The model provider rejected the request on policy grounds"
            f"{_status_suffix(status)}.{_said(msg)} Check gateway logs for "
            f"details or try rephrasing.{incident}"
        )

    if cls is ErrorClass.CLIENT_ERROR:
        head = f"⚠️ Request rejected by the provider (HTTP {status}"
        head += f", {envelope.error_type})" if envelope.error_type else ")"
        if msg:
            return (
                f"{head}: {msg}\n"
                f"This is a terminal error — not retried. Full details "
                f"including the request ID are in the gateway logs.{incident}"
            )
        return (
            f"{head}. This is a terminal error — not retried. "
            f"Full details are in the gateway logs.{incident}"
        )

    if cls is ErrorClass.SERVER_ERROR:
        return (
            f"⚠️ The model provider returned a server error (HTTP {status}) "
            f"after retries.{_said(msg)} Check gateway logs for "
            f"diagnostics.{incident}"
        )

    if cls is ErrorClass.TRANSPORT:
        return (
            f"⚠️ Could not reach the model provider — the request failed "
            f"before any HTTP response was received.{_said(msg)} This is a "
            f"connectivity or timeout failure, not a rejected request.{incident}"
        )

    # UNCLASSIFIED. ``__post_init__`` guarantees both fields are present; the
    # local re-binding is what makes that invariant visible to a type checker
    # (and it fails loudly rather than rendering a vague sentence if a future
    # refactor ever weakens the constructor).
    incident_id = envelope.incident_id
    http_status = envelope.http_status
    if not incident_id or http_status is None:
        raise ValueError(
            "unclassified envelope reached the renderer without "
            "incident_id/http_status — constructor invariant was bypassed"
        )
    return render_unclassified(
        incident_id=incident_id,
        http_status=http_status,
    )
