"""Admin console SSE integration contract checks."""

from pathlib import Path


def _admin_html() -> str:
    return (
        Path(__file__).resolve().parents[2]
        / "src"
        / "agent"
        / "web"
        / "admin.html"
    ).read_text(encoding="utf-8")


def test_admin_console_uses_authenticated_fetch_sse() -> None:
    """Native EventSource cannot send X-API-Token; the console must use fetch."""
    html = _admin_html()
    assert 'fetch("/api/events"' in html
    assert "headers: requestHeaders" in html
    assert 'requestHeaders["Last-Event-ID"]' in html
    assert 'headers({ Accept: "text/event-stream" })' in html


def test_admin_console_reconnects_and_handles_page_visibility() -> None:
    """Reconnect and visibility transitions must not create parallel streams."""
    html = _admin_html()
    assert "function stopEventStream()" in html
    assert "function startEventStream()" in html
    assert 'document.addEventListener("visibilitychange"' in html
    assert "state.eventRetryDelay = Math.min(state.eventRetryDelay * 2, 30000)" in html
    assert "state.eventController || state.eventRetryTimer" in html


def test_task_detail_refreshes_logs_runs_subtasks_and_report() -> None:
    """The event refresh path must re-fetch all task detail resources."""
    html = _admin_html()
    assert '"/logs?limit=200"' in html
    assert '"/runs"' in html
    assert '"/subtasks"' in html
    assert '"/report"' in html
    assert "state.detailTaskId" in html
    assert 'fetch("/api/tasks/" + encodeURIComponent(taskId) + "/events"' in html
    assert 'requestHeaders["Last-Event-ID"] = state.detailEventLastId' in html
    assert "state.detailEventFinished" in html
    assert "if (sameTask && state.detailEventFinished) { return; }" in html
    assert "eventRefreshMaxTimer" in html
    assert "setTimeout(flushScheduledEventRefresh, 2000)" in html
    assert 'if (state.detailTaskId) { startDetailEventStream(state.detailTaskId); }' in html
