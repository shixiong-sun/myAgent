"""能力标签：模型选 Agent、规划器校验子任务的共同语言。

为什么能力名要集中定义：
    模型输出的 capability 是自由文本，如果不做白名单校验，
    它随时会发明一个没有任何 Agent 支持的标签，导致子任务永远派不出去。
    这里既给出常量，也给出中文说明 —— 规划提示词直接把说明喂给模型。
"""

from __future__ import annotations

# ------------------------------------------------------------------ 标签常量
# 代码类任务
CODE_ANALYSIS = "code_analysis"        # 读代码、定位问题、解释实现
CODE_EDIT = "code_edit"                # 修改 / 新增代码
CODE_REVIEW = "code_review"            # 审查改动、指出缺陷与风险
CODE_TESTING = "code_testing"          # 编写测试 / 跑测试
REPO_OPERATIONS = "repo_operations"    # git 分支、提交、PR 等仓库操作

# 通用类任务
GENERAL_TASK = "general_task"          # 不限定专业领域的通用任务
RESEARCH = "research"                  # 资料检索与信息整理
DOCUMENTATION = "documentation"        # 撰写 / 更新文档

# 本机操作类任务（Mac Host）
SYSTEM_INFO = "system_info"            # 读取系统信息
SHELL_RUN = "shell_run"                # 执行白名单内的 shell 命令
FILE_OPERATIONS = "file_operations"    # 读写 / 整理本地文件
DISK_USAGE = "disk_usage"              # 查看磁盘占用
PROCESS_LIST = "process_list"          # 查看进程列表
GIT_STATUS = "git_status"              # 查看仓库状态


CAPABILITY_DESCRIPTIONS: dict[str, str] = {
    CODE_ANALYSIS: "阅读代码、定位问题、解释实现逻辑",
    CODE_EDIT: "修改或新增代码，交付改动文件",
    CODE_REVIEW: "审查代码改动，指出缺陷、风险与改进建议",
    CODE_TESTING: "编写或运行测试，验证改动是否有效",
    REPO_OPERATIONS: "执行 git 分支、提交、拉取请求等仓库操作",
    GENERAL_TASK: "不限定专业领域的通用任务",
    RESEARCH: "检索资料并整理成可用的信息",
    DOCUMENTATION: "撰写或更新项目文档",
    SYSTEM_INFO: "读取本机系统概况（系统版本、CPU、内存）",
    SHELL_RUN: "在本机执行白名单内的 shell 命令",
    FILE_OPERATIONS: "读写、复制、整理本地文件",
    DISK_USAGE: "查看磁盘与目录占用",
    PROCESS_LIST: "列出本机进程（CPU/内存占用）",
    GIT_STATUS: "查看某个仓库的 git 状态（分支、改动）",
}

# 可写能力：命中这些能力的子任务默认允许下游 Agent 修改文件 / 仓库。
# 只读能力（code_analysis / code_review 等）不在此集合，适配器保持默认的只读语义。
WRITE_CAPABILITIES: set[str] = {CODE_EDIT, REPO_OPERATIONS}

# 可执行命令能力：为什么和「可写」分开？
# 改文件（写盘）和跑命令（起进程）是两种不同权限面，不能共用一个开关：
#   - code_testing 的典型动作是 `python -m pytest`，只需要命令权限；
#   - code_edit / repo_operations 既要落盘改动，又要跑 git / 测试，两者都需要。
# 以前只下发 allow_writes，code_testing 拿到的是「允许改文件但不允许 Bash」，
# 下游 CLI 直接把 pytest 拒掉，子任务空转。所以这里显式拆成两个集合。
BASH_CAPABILITIES: set[str] = {CODE_TESTING, CODE_EDIT, REPO_OPERATIONS}

# 规划器 / 注册表做白名单校验时用
CAPABILITY_NAMES: tuple[str, ...] = tuple(CAPABILITY_DESCRIPTIONS)

# 需要「超出只读」的能力：这些能力一旦被降级到通用 Agent，必须重新征求用户同意，
# 否则「找不到 claude」会变成「随便哪个 Agent 都能改代码」。
PRIVILEGED_CAPABILITIES: set[str] = WRITE_CAPABILITIES | BASH_CAPABILITIES


def is_privileged(capability: str) -> bool:
    """该能力是否需要写文件 / 跑命令（超出只读）。"""
    return capability in PRIVILEGED_CAPABILITIES


def allows_writes(capability: str) -> bool:
    """该能力是否默认允许写文件；未知能力一律按只读处理。"""
    return capability in WRITE_CAPABILITIES


def allows_bash(capability: str) -> bool:
    """该能力是否默认允许执行命令；未知能力一律按无命令权限处理。"""
    return capability in BASH_CAPABILITIES


def describe(capability: str) -> str:
    """返回能力的中文说明；未知能力返回空字符串，由调用方决定怎么处理。"""
    return CAPABILITY_DESCRIPTIONS.get(capability, "")


def catalog_text() -> str:
    """把所有能力拼成提示词里的清单文本（给规划器用）。"""
    return "\n".join(
        f"- {name}: {description}" for name, description in CAPABILITY_DESCRIPTIONS.items()
    )
