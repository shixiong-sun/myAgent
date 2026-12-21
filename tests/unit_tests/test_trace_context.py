"""Tests for optional W3C trace-context propagation."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from types import ModuleType
from typing import Any

from agent.core.trace_context import (
    agent_run_span,
    attach_trace_context,
    detach_trace_context,
    inject_trace_context,
)


def test_inject_trace_context_uses_only_w3c_trace_headers(monkeypatch: Any) -> None:
    """Do not forward baggage or arbitrary values from the active context."""
    package = ModuleType("opentelemetry")
    propagate = ModuleType("opentelemetry.propagate")

    def fake_inject(carrier: dict[str, str]) -> None:
        carrier.update(
            {
                "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
                "tracestate": "vendor=value",
                "baggage": "user.email=private@example.com",
            }
        )

    propagate.inject = fake_inject  # type: ignore[attr-defined]
    package.propagate = propagate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "opentelemetry", package)
    monkeypatch.setitem(sys.modules, "opentelemetry.propagate", propagate)

    carrier = inject_trace_context()

    assert set(carrier) == {"traceparent", "tracestate"}
    assert carrier["tracestate"] == "vendor=value"


def test_attach_and_detach_remote_context(monkeypatch: Any) -> None:
    """Attach a validated carrier and restore the previous context afterward."""
    package = ModuleType("opentelemetry")
    context = ModuleType("opentelemetry.context")
    propagate = ModuleType("opentelemetry.propagate")
    calls: list[tuple[str, Any]] = []

    context.attach = lambda value: calls.append(("attach", value)) or "token"  # type: ignore[attr-defined]
    context.detach = lambda value: calls.append(("detach", value))  # type: ignore[attr-defined]
    propagate.extract = lambda carrier: ("extracted", carrier)  # type: ignore[attr-defined]
    package.context = context  # type: ignore[attr-defined]
    package.propagate = propagate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "opentelemetry", package)
    monkeypatch.setitem(sys.modules, "opentelemetry.context", context)
    monkeypatch.setitem(sys.modules, "opentelemetry.propagate", propagate)

    token = attach_trace_context(
        {
            "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
            "baggage": "must-not-be-forwarded",
        }
    )
    detach_trace_context(token)

    assert token == "token"
    assert calls == [
        (
            "attach",
            (
                "extracted",
                {
                    "traceparent": (
                        "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
                    )
                },
            ),
        ),
        ("detach", "token"),
    ]


def test_invalid_trace_carrier_is_ignored() -> None:
    """Malformed, oversized and non-string headers never reach the OTel propagator."""
    assert attach_trace_context(None) is None
    assert attach_trace_context({"traceparent": "x" * 513}) is None
    assert attach_trace_context({"traceparent": "bad\\r\\nheader"}) is None


def test_agent_run_span_is_safe_without_opentelemetry_sdk() -> None:
    """The optional tracing integration must not break a normal installation."""
    with agent_run_span("myagent.agent.execute", {"myagent.run_id": "run_test"}):
        assert True
