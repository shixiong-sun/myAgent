"""FastAPI native OpenTelemetry configuration tests."""

from __future__ import annotations

import pytest
from fastapi import FastAPI

from agent.api.main import create_app


def test_create_app_enables_safe_native_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP/WebSocket traces and metrics are enabled without exporting exception logs."""
    monkeypatch.delenv("FASTAPI_OTEL_AUTO_CONFIGURE", raising=False)

    app = create_app()

    assert isinstance(app, FastAPI)
    assert app._telemetry["tracing"] is True
    assert app._telemetry["metrics"] is True
    assert app._telemetry["logs"] is False
    assert app._telemetry["auto_configure"] is False
