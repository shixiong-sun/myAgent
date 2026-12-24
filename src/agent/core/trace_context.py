"""W3C trace-context propagation across the cloud/Host WebSocket boundary.

OpenTelemetry is optional: normal installs keep working without its API/SDK.
Only traceparent and tracestate are forwarded; baggage is deliberately excluded
because it can carry arbitrary user data.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

_TRACE_FIELDS = ("traceparent", "tracestate")
_MAX_FIELD_LENGTH = 512


def _safe_carrier(raw: Any) -> dict[str, str]:
    """Accept only bounded W3C trace headers from an untrusted message payload."""
    if not isinstance(raw, Mapping):
        return {}
    carrier: dict[str, str] = {}
    for key in _TRACE_FIELDS:
        value = raw.get(key)
        if (
            isinstance(value, str)
            and 0 < len(value) <= _MAX_FIELD_LENGTH
            and "\r" not in value
            and "\n" not in value
        ):
            carrier[key] = value
    return carrier


def inject_trace_context() -> dict[str, str]:
    """Inject the active OpenTelemetry context into a JSON-safe W3C carrier."""
    try:
        from opentelemetry.propagate import inject
    except ImportError:
        return {}

    carrier: dict[str, str] = {}
    try:
        inject(carrier)
    except Exception:  # noqa: BLE001 - telemetry must not block task dispatch
        return {}
    return _safe_carrier(carrier)


def attach_trace_context(raw: Any) -> Any | None:
    """Attach a validated remote context; return its token for later detachment."""
    carrier = _safe_carrier(raw)
    if not carrier:
        return None
    try:
        from opentelemetry import context, propagate
    except ImportError:
        return None

    try:
        return context.attach(propagate.extract(carrier))
    except Exception:  # noqa: BLE001 - malformed telemetry must never block a task
        return None


def detach_trace_context(token: Any | None) -> None:
    """Restore the previous context after the remote Agent run."""
    if token is None:
        return
    try:
        from opentelemetry import context
    except ImportError:
        return
    try:
        context.detach(token)
    except Exception:  # noqa: BLE001 - telemetry cleanup must not affect execution
        return


@contextmanager
def agent_run_span(name: str, attributes: Mapping[str, str]) -> Iterator[None]:
    """Create a span when an SDK is configured; otherwise behave as a no-op."""
    try:
        from opentelemetry import trace
    except ImportError:
        yield
        return

    try:
        span_context = trace.get_tracer("myagent.agent").start_as_current_span(
            name, attributes=dict(attributes)
        )
        span_context.__enter__()
    except Exception:  # noqa: BLE001 - telemetry setup must not block Agent work
        yield
        return

    import sys

    try:
        yield
    except BaseException:
        try:
            span_context.__exit__(*sys.exc_info())
        except Exception:  # noqa: BLE001 - telemetry cleanup must not mask task errors
            pass
        raise
    else:
        try:
            span_context.__exit__(None, None, None)
        except Exception:  # noqa: BLE001 - telemetry cleanup must not block task result
            pass
