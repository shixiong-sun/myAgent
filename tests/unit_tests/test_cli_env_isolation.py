"""CLI 子进程环境隔离回归测试。"""

from agent.agents.adapters.cli import _build_child_env


def test_child_env_does_not_inherit_server_secrets(monkeypatch) -> None:
    """Agent 子进程只拿到必要系统变量，不得继承服务端密钥。"""
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/Users/test")
    monkeypatch.setenv("LANG", "zh_CN.UTF-8")
    monkeypatch.setenv("LC_CTYPE", "zh_CN.UTF-8")
    monkeypatch.setenv("API_TOKEN", "server-api-secret")
    monkeypatch.setenv("DEVICE_TOKEN", "device-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "model-secret")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dashscope-secret")
    monkeypatch.setenv("CUSTOM_SECRET", "must-not-leak")
    monkeypatch.setenv("PYTHONPATH", "/attacker/injected")
    monkeypatch.setenv("NODE_OPTIONS", "--require /tmp/injected.js")

    child_env = _build_child_env({"CLAUDE_CONFIG_DIR": "/tmp/isolated-claude"})

    assert child_env["PATH"] == "/usr/bin:/bin"
    assert child_env["HOME"] == "/Users/test"
    assert child_env["LANG"] == "zh_CN.UTF-8"
    assert child_env["LC_CTYPE"] == "zh_CN.UTF-8"
    assert child_env["CLAUDE_CONFIG_DIR"] == "/tmp/isolated-claude"
    for secret_name in (
        "API_TOKEN", "DEVICE_TOKEN", "DEEPSEEK_API_KEY",
        "DASHSCOPE_API_KEY", "CUSTOM_SECRET", "PYTHONPATH", "NODE_OPTIONS",
    ):
        assert secret_name not in child_env


def test_child_env_is_explicitly_empty_when_no_safe_variables_exist(monkeypatch) -> None:
    """不把空环境重新解释成 env=None，避免 Python 自动继承父进程环境。"""
    for key in list(__import__("os").environ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("API_TOKEN", "server-api-secret")

    assert _build_child_env() == {}
