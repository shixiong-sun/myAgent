"""Deterministic high-impact action approval policy tests."""

from __future__ import annotations

import pytest

from agent.workflow.risk_policy import (
    contains_high_impact_action,
    requires_subtask_approval,
)


@pytest.mark.parametrize(
    ("goal", "title", "description", "capability"),
    [
        ("", "清理日志", "删除旧日志文件", "file_operations"),
        ("", "发布版本", "部署到生产环境", "repo_operations"),
        ("", "部署方案", "production deployment", "repo_operations"),
        ("", "部署方案", "production rollout", "repo_operations"),
        ("", "清理日志", "clear old log files", "file_operations"),
        ("", "仓库同步", "git push origin main", "repo_operations"),
        ("", "更新安全设置", "修改 API_TOKEN 和访问权限", "code_edit"),
        ("", "升级数据库", "执行数据库迁移", "code_edit"),
    ],
)
def test_high_impact_actions_require_approval(
    goal: str, title: str, description: str, capability: str
) -> None:
    assert requires_subtask_approval(
        goal=goal,
        title=title,
        description=description,
        capability=capability,
    )


def test_goal_level_risk_catches_vague_privileged_subtask() -> None:
    assert requires_subtask_approval(
        goal="删除旧日志文件",
        title="执行用户请求",
        description="按总目标完成操作",
        capability="file_operations",
    )


def test_read_only_research_is_not_paused_for_risky_topic() -> None:
    assert not requires_subtask_approval(
        goal="研究生产环境部署方案",
        title="分析部署流程",
        description="整理部署风险与回滚策略",
        capability="research",
    )


def test_ordinary_code_edit_does_not_require_approval() -> None:
    assert not requires_subtask_approval(
        goal="修复登录页按钮样式",
        title="修改前端样式",
        description="调整 CSS 并补充快照测试",
        capability="code_edit",
    )


def test_planner_cannot_request_approval_for_ordinary_read_only_work() -> None:
    assert not requires_subtask_approval(
        goal="",
        title="普通任务",
        description="",
        capability="code_analysis",
        model_requested=True,
    )


def test_planner_flag_does_not_override_server_risk_detection() -> None:
    assert requires_subtask_approval(
        goal="",
        title="删除旧日志",
        description="删除旧日志文件",
        capability="file_operations",
        model_requested=False,
    )



def test_ordinary_test_cleanup_does_not_trigger_approval() -> None:
    assert not requires_subtask_approval(
        goal="运行 pytest 并清理 build 目录",
        title="执行测试",
        description="运行测试后清理 build 目录",
        capability="code_testing",
    )


@pytest.mark.parametrize(
    "description",
    [
        "rm -fr /tmp/old",
        "git reset --hard origin/main",
        "chmod 777 /etc/example.conf",
        "killall node",
        "清空 logs 目录",
    ],
)
def test_common_destructive_command_variants_require_approval(description: str) -> None:
    assert requires_subtask_approval(
        goal="",
        title="执行维护命令",
        description=description,
        capability="repo_operations",
    )



@pytest.mark.parametrize(
    "text",
    [
        "帮我查看 release 分支的提交记录",
        "写一篇公众号文章并发布",
        "分析这份日志，不要删除任何文件",
        "把 demo 部署文档翻译成英文",
    ],
)
def test_non_operational_mentions_do_not_trigger_high_impact_detection(text: str) -> None:
    assert not contains_high_impact_action(text)


@pytest.mark.parametrize(
    "text",
    [
        "将服务部署到生产环境",
        "发布版本到 production",
        "git push origin main",
    ],
)
def test_explicit_high_impact_operations_are_detected(text: str) -> None:
    assert contains_high_impact_action(text)


@pytest.mark.parametrize(
    "text",
    [
        "帮我查看 release 分支的提交记录",
        "写一篇公众号文章并发布",
        "分析这份日志，不要删除任何文件",
        "把 demo deploy 文档翻译成英文",
    ],
)
def test_legacy_task_text_mentions_do_not_trigger_approval(text: str) -> None:
    assert not contains_high_impact_action(text)
