"""Deterministic approval policy for high-impact subtask actions.

Planner approval flags are untrusted input and never authorize a pause by themselves.
This server-owned policy detects destructive, deployment, remote-repository, and
security-configuration changes for capabilities that can perform those actions.
"""

from __future__ import annotations

import re

from agent.agents.capability import FILE_OPERATIONS, PRIVILEGED_CAPABILITIES

_DESTRUCTIVE_RE = re.compile(
    r"(?i)(?:\brm\s+-(?=[a-z]*r)(?=[a-z]*f)[a-z]+\b|\bgit\s+reset\s+--hard\b|\bchmod\s+(?:777|7[0-7]{2})\b|\bkillall\s+[\w.-]+|\b(?:drop\s+database|truncate(?:\s+table)?|delete\s+from|wipe|destroy|erase)\b"
    r"|\b(?:delete|remove|drop|truncate|wipe|destroy|erase|clear|purge)\b.{0,48}\b(?:logs?|files?|data|database|tables?|records?|backups?|volumes?)\b"
    r"|\b(?:logs?|files?|data|database|tables?|records?|backups?|volumes?)\b.{0,48}\b(?:delete|remove|drop|truncate|wipe|destroy|erase|clear|purge)\b"
    r"|删除.{0,32}(?:日志|文件|数据|数据库|记录|备份|目录|分支)"
    r"|(?:日志|文件|数据|数据库|记录|备份|目录|分支).{0,32}(?:删除|清空|销毁|移除)"
    r"|清空.{0,16}(?:日志|文件|数据|数据库|记录|备份|logs?|files?|data|database|records?|backups?)"
    r"|清理.{0,32}(?:日志|文件|数据|数据库|记录|备份)"
    r"|格式化.{0,16}(?:磁盘|分区|硬盘))"
)
_DEPLOY_RE = re.compile(
    r"(?i)(?:"
    r"\bdeploy[a-z]{0,4}\b.{0,32}\b(?:production|prod|server|environment)\b|"
    r"\brollout\b.{0,24}\b(?:production|prod)\b|"
    r"\b(?:release|publish)\s+(?:to\s+)?(?:production|prod|main|master)\b|"
    r"\b(?:production|prod)\s+(?:release|deploy[a-z]{0,4}|rollout)\b|"
    r"部署.{0,16}(?:生产|线上|服务器|环境)|"
    r"(?:生产|线上|服务器|环境|版本|应用|服务).{0,16}(?:部署|上线|发布)|"
    r"(?:上线|发布).{0,16}(?:生产|线上|服务器|环境|版本|应用|服务)"
    r")"
)
_REMOTE_RE = re.compile(
    r"(?i)(?:\bgit\s+push\b|\bforce\s+push\b|"
    r"\bpush\s+(?:to\s+)?(?:origin|remote)\b|"
    r"\bmerge\s+(?:to|into)\s+(?:main|master|production)\b|"
    r"合并到(?:主分支|main|master|生产分支)|推送到(?:远端|origin|主仓库)|强制推送)"
)
_SENSITIVE_CONFIG_RE = re.compile(
    r"(?i)(?:"
    r"(?:modify|change|update|rotate|revoke|reset|disable|enable|overwrite)"
    r".{0,48}(?:permissions?|credentials?|secrets?|tokens?|api[_ -]?keys?|certificates?|access control|firewall|security policy)"
    r"|(?:permissions?|credentials?|secrets?|tokens?|api[_ -]?keys?|certificates?|access control|firewall|security policy)"
    r".{0,48}(?:modify|change|update|rotate|revoke|reset|disable|enable|overwrite)"
    r"|(?:修改|更改|更新|轮换|吊销|重置|禁用|启用|覆盖).{0,32}(?:权限|凭据|密钥|令牌|token|证书|访问控制|防火墙|安全策略)"
    r"|(?:权限|凭据|密钥|令牌|token|证书|访问控制|防火墙|安全策略).{0,32}(?:修改|更改|更新|轮换|吊销|重置|禁用|启用|覆盖)"
    r")"
)
_MIGRATION_RE = re.compile(
    r"(?i)(?:\b(?:database|db|schema)\s+migrations?\b|数据库迁移|数据库结构变更)"
)

_HIGH_IMPACT_PATTERNS = (
    _DESTRUCTIVE_RE,
    _DEPLOY_RE,
    _REMOTE_RE,
    _SENSITIVE_CONFIG_RE,
    _MIGRATION_RE,
)


def contains_high_impact_action(text: str) -> bool:
    """Whether text explicitly describes an affirmative destructive/high-impact action."""
    # Negated mentions are context, not execution intent (e.g. "不要删除任何文件").
    actionable = re.sub(
        r"(?i)(?:不要|无需|不需要|禁止|严禁|do not|don't|never).{0,32}"
        r"(?:删除|清空|移除|销毁|擦除|rm|delete|remove|wipe|destroy|erase)",
        "",
        text,
    )
    return any(pattern.search(actionable) is not None for pattern in _HIGH_IMPACT_PATTERNS)


def requires_subtask_approval(
    *,
    goal: str,
    title: str,
    description: str,
    capability: str,
    model_requested: bool = False,
) -> bool:
    """Return True when a subtask needs explicit user confirmation.

    ``model_requested`` is retained for input compatibility but deliberately ignored.
    Goal-level detection is limited to capabilities that can change files, run
    commands, or operate on repositories, so read-only research is not paused
    merely because the user is investigating a risky topic.
    """
    # Never let an untrusted planner freeze ordinary or read-only work.
    # Only the server-owned capability + action policy can require approval.
    privileged = capability in PRIVILEGED_CAPABILITIES or capability == FILE_OPERATIONS
    if not privileged:
        return False
    text = "\n".join((goal, title, description))
    return any(pattern.search(text) is not None for pattern in _HIGH_IMPACT_PATTERNS)
