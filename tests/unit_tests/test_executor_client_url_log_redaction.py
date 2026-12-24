"""ExecutorClient URL 日志脱敏单元测试。

覆盖：URL 脱敏 helper（userinfo/query/fragment/IPv6/编码/非法输入/注入字符）、
实际日志调用（_connect_once 连接日志、run_forever 连接失败日志）、连接失败异常描述。
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
from typing import Any

import pytest
from websockets.exceptions import InvalidURI

import agent.executor.client as client_module
from agent.config.settings import get_settings
from agent.executor.client import (
    ExecutorClient,
    _describe_connection_error_for_log,
    _redact_websocket_url_for_log,
)

URL_USER_SECRET = "URL_USER_SECRET_31a7"
URL_PASS_SECRET = "URL_PASS_SECRET_42b8"
URL_QUERY_TOKEN = "URL_QUERY_TOKEN_53c9"
URL_API_KEY = "URL_API_KEY_64d0"
URL_FRAGMENT_SECRET = "URL_FRAGMENT_SECRET_75e1"
ALL_MARKERS = [
    URL_USER_SECRET,
    URL_PASS_SECRET,
    URL_QUERY_TOKEN,
    URL_API_KEY,
    URL_FRAGMENT_SECRET,
]
INVALID_PLACEHOLDER = "<invalid-websocket-url>"


def _assert_no_markers(text: str) -> None:
    for marker in ALL_MARKERS:
        assert marker not in text, f"输出泄漏了 {marker!r}: {text}"
    # URL 编码形式的 marked 值同样不得出现
    for marker in ALL_MARKERS:
        assert marker.encode().hex() not in text.lower()


def test_plain_ws_and_wss_urls_are_preserved() -> None:
    assert (
        _redact_websocket_url_for_log("ws://127.0.0.1:8080/ws/executor")
        == "ws://127.0.0.1:8080/ws/executor"
    )
    assert (
        _redact_websocket_url_for_log("wss://cloud.example.com:443/ws/executor")
        == "wss://cloud.example.com:443/ws/executor"
    )
    assert (
        _redact_websocket_url_for_log("ws://host/ws/executor") == "ws://host/ws/executor"
    )


def test_userinfo_removed_while_host_port_path_kept() -> None:
    result = _redact_websocket_url_for_log(
        f"ws://{URL_USER_SECRET}:{URL_PASS_SECRET}@host:8080/ws/executor"
    )
    assert result == "ws://host:8080/ws/executor"
    _assert_no_markers(result)


def test_percent_encoded_userinfo_removed() -> None:
    encoded = (
        "ws://URL%5FUSER%5FSECRET_31a7:URL%5FPASS%5FSECRET_42b8@host:8080/ws/executor"
    )
    result = _redact_websocket_url_for_log(encoded)
    assert result == "ws://host:8080/ws/executor"
    _assert_no_markers(result)
    assert "URL%5FUSER%5FSECRET_31a7" not in result
    assert "URL%5FPASS%5FSECRET_42b8" not in result


@pytest.mark.parametrize(
    "query",
    [
        f"token={URL_QUERY_TOKEN}",
        f"access_token={URL_QUERY_TOKEN}",
        f"api_key={URL_API_KEY}",
        f"signature={URL_QUERY_TOKEN}&auth={URL_PASS_SECRET}&secret={URL_API_KEY}",
    ],
)
def test_entire_query_string_removed_regardless_of_param_name(query: str) -> None:
    result = _redact_websocket_url_for_log(f"ws://host:8080/ws/executor?{query}")
    assert result == "ws://host:8080/ws/executor"
    assert "?" not in result
    _assert_no_markers(result)
    assert "token" not in result.lower()
    assert "api_key" not in result.lower()
    assert "signature" not in result.lower()


def test_userinfo_query_and_fragment_all_removed_together() -> None:
    result = _redact_websocket_url_for_log(
        f"wss://{URL_USER_SECRET}:{URL_PASS_SECRET}@host:8443/ws/executor"
        f"?token={URL_QUERY_TOKEN}&api_key={URL_API_KEY}#{URL_FRAGMENT_SECRET}"
    )
    assert result == "wss://host:8443/ws/executor"
    assert "?" not in result and "#" not in result and "@" not in result
    _assert_no_markers(result)


def test_ipv6_host_and_port_preserved() -> None:
    assert (
        _redact_websocket_url_for_log(
            f"wss://[2001:db8::1]:8443/ws/executor?token={URL_QUERY_TOKEN}#{URL_FRAGMENT_SECRET}"
        )
        == "wss://[2001:db8::1]:8443/ws/executor"
    )
    assert (
        _redact_websocket_url_for_log(f"ws://{URL_USER_SECRET}:{URL_PASS_SECRET}@[::1]:8080/ws/executor")
        == "ws://[::1]:8080/ws/executor"
    )
    assert _redact_websocket_url_for_log("ws://[::1]/ws/executor") == "ws://[::1]/ws/executor"


def test_empty_url_returns_fixed_placeholder() -> None:
    assert _redact_websocket_url_for_log("") == INVALID_PLACEHOLDER
    assert _redact_websocket_url_for_log("   ") == INVALID_PLACEHOLDER


@pytest.mark.parametrize(
    "bad_url",
    [
        "not a url",
        f"{URL_USER_SECRET}",
        "http://host:8080/ws/executor",
        "wss://[::1",
        "ws://host:99999/ws/executor",
        "ws://host:-1/ws/executor",
        "ws://user:pass@/ws/executor",
        "://",
        f"ws://user:{URL_PASS_SECRET}@ho\x00st:8080/ws/executor",
        f'ws://user:{URL_PASS_SECRET}@ho"st/ws/executor',
        f"ws://user:{URL_PASS_SECRET}@ho st/ws/executor",
    ],
)
def test_invalid_url_returns_fixed_placeholder_without_echoing_input(bad_url: str) -> None:
    result = _redact_websocket_url_for_log(bad_url)
    assert result == INVALID_PLACEHOLDER
    _assert_no_markers(result)
    assert bad_url not in result


@pytest.mark.parametrize(
    "malicious_url",
    [
        f"ws://host/ws/executor\nEVIL?token={URL_QUERY_TOKEN}",
        f"ws://host/ws/executor\r\nX-Injected: 1?api_key={URL_API_KEY}#{URL_FRAGMENT_SECRET}",
        f"ws://host/ws/executor\tEVIL?token={URL_QUERY_TOKEN}",
        f"ws://{URL_USER_SECRET}:{URL_PASS_SECRET}@host/ws/executor?token={URL_QUERY_TOKEN}&api_key={URL_API_KEY}#{URL_FRAGMENT_SECRET}",
    ],
)
def test_malicious_special_chars_do_not_inject_lines_or_leak(malicious_url: str) -> None:
    result = _redact_websocket_url_for_log(malicious_url)
    assert result.startswith(("ws://", "wss://", INVALID_PLACEHOLDER))
    assert "\n" not in result and "\r" not in result and "\t" not in result
    assert "\x00" not in result
    assert len(result) < 300
    _assert_no_markers(result)
    # 脱敏后的串只用于日志，不允许把原始带凭据 URL 原样带回
    assert malicious_url not in result


def test_describe_connection_error_never_returns_exception_text() -> None:
    class _LeakyError(Exception):
        pass

    leaky = _LeakyError(
        f"connect failed ws://{URL_USER_SECRET}:{URL_PASS_SECRET}@host/ws/executor"
        f"?token={URL_QUERY_TOKEN}&api_key={URL_API_KEY}#{URL_FRAGMENT_SECRET}"
    )
    desc = _describe_connection_error_for_log(leaky)
    assert desc == "_LeakyError"
    _assert_no_markers(desc)

    refused = _describe_connection_error_for_log(
        OSError(errno.ECONNREFUSED, "Connection refused")
    )
    # OSError(ECONNREFUSED, ...) 会实例化为 ConnectionRefusedError 子类
    assert "ConnectionRefusedError" in refused
    assert f"errno={errno.ECONNREFUSED}" in refused
    assert "Connection refused" in refused
    _assert_no_markers(refused)

    class _Resp:
        status_code = 403
        headers = {"Authorization": f"Basic {URL_PASS_SECRET}"}
        body = f"token={URL_QUERY_TOKEN}"

    class _InvalidStatus(Exception):
        response = _Resp()

    status_desc = _describe_connection_error_for_log(_InvalidStatus())
    assert status_desc == "_InvalidStatus（http_status=403）"
    _assert_no_markers(status_desc)


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    def __aiter__(self) -> Any:
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration


class _FakeConnect:
    urls: list[str] = []

    def __init__(self, url: str, *args: Any, **kwargs: Any) -> None:
        type(self).urls.append(url)
        self.ws = _FakeWS()

    async def __aenter__(self) -> _FakeWS:
        return self.ws

    async def __aexit__(self, *args: Any) -> bool:
        return False


@pytest.mark.anyio
async def test_connect_log_uses_redacted_url_and_keeps_real_connect_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """实际 _connect_once 日志调用：日志脱敏，但 ws_connect 仍使用带凭据的原始 URL。"""
    monkeypatch.setenv("EXECUTOR_IDEMPOTENCY_DB", str(tmp_path / "idem.db"))
    get_settings.cache_clear()
    original_url = (
        f"ws://{URL_USER_SECRET}:{URL_PASS_SECRET}@127.0.0.1:8080/ws/executor"
        f"?token={URL_QUERY_TOKEN}&api_key={URL_API_KEY}#{URL_FRAGMENT_SECRET}"
    )
    _FakeConnect.urls = []
    monkeypatch.setattr(client_module, "ws_connect", _FakeConnect)
    client = ExecutorClient(
        url=original_url,
        token="device-token",
        device_id="dev_url_unit",
        name="url-unit",
    )
    try:
        with caplog.at_level(logging.DEBUG, logger="agent.executor.client"):
            await client._connect_once()
    finally:
        get_settings.cache_clear()

    # 实际连接参数仍是原始 URL，未被脱敏函数替换
    assert _FakeConnect.urls == [original_url]
    assert client.url == original_url
    assert "正在连接云端：ws://127.0.0.1:8080/ws/executor（设备 dev_url_unit）" in caplog.text
    assert "?" not in caplog.text.split("正在连接云端：", 1)[1].splitlines()[0]
    assert "#" not in caplog.text
    assert "@" not in caplog.text
    _assert_no_markers(caplog.text)


@pytest.mark.anyio
async def test_run_forever_failure_log_redacts_url_bearing_exception(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """实际 run_forever 日志调用：异常字符串含完整 URL/凭据时日志只输出安全类型+重试秒数。"""
    monkeypatch.setenv("EXECUTOR_IDEMPOTENCY_DB", str(tmp_path / "idem.db"))
    get_settings.cache_clear()
    original_url = (
        f"ws://{URL_USER_SECRET}:{URL_PASS_SECRET}@127.0.0.1:8080/ws/executor"
        f"?token={URL_QUERY_TOKEN}&api_key={URL_API_KEY}#{URL_FRAGMENT_SECRET}"
    )
    real_exc = InvalidURI(original_url, "fragment identifier is meaningless")
    # 证明该异常对象字符串确实带敏感内容（否则这个测试没有意义）
    assert URL_USER_SECRET in str(real_exc)
    assert URL_QUERY_TOKEN in str(real_exc)
    assert URL_FRAGMENT_SECRET in str(real_exc)

    class _RaisingConnect:
        def __init__(self, url: str, *args: Any, **kwargs: Any) -> None:
            self.url = url

        async def __aenter__(self) -> Any:
            raise real_exc

        async def __aexit__(self, *args: Any) -> bool:
            return False

    monkeypatch.setattr(client_module, "ws_connect", _RaisingConnect)
    client = ExecutorClient(
        url=original_url,
        token="device-token",
        device_id="dev_url_unit",
        name="url-unit",
    )
    with caplog.at_level(logging.DEBUG, logger="agent.executor.client"):
        task = asyncio.create_task(client.run_forever())
        try:
            for _ in range(100):
                if "连接云端失败" in caplog.text:
                    break
                await asyncio.sleep(0.02)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            get_settings.cache_clear()

    assert "连接云端失败（InvalidURI），2 秒后重试" in caplog.text
    # 连接信息行是脱敏后的 URL（无凭据），失败行只含异常类型
    assert "正在连接云端：ws://127.0.0.1:8080/ws/executor（设备 dev_url_unit）" in caplog.text
    _assert_no_markers(caplog.text)
    assert "?" not in caplog.text and "@" not in caplog.text and "#" not in caplog.text
    assert "Traceback" not in caplog.text
