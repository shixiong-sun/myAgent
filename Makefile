.PHONY: all format lint test tests test_watch integration_tests docker_tests help extended_tests up serve executor ask devices check

# 执行 make 且不带参数时默认走的目标
all: help

# 测试文件路径变量
TEST_FILE ?= tests/unit_tests/

test:
	python -m pytest $(TEST_FILE)

integration_tests:
	python -m pytest tests/integration_tests 

test_watch:
	python -m ptw --snapshot-update --now . -- -vv tests/unit_tests

test_profile:
	python -m pytest -vv tests/unit_tests/ --profile-svg

extended_tests:
	python -m pytest --only-extended $(TEST_FILE)


######################
# 代码检查与格式化
######################

# Python 与 notebook 文件路径变量
PYTHON_FILES=src/
MYPY_CACHE=.mypy_cache
lint format: PYTHON_FILES=.
lint_diff format_diff: PYTHON_FILES=$(shell git diff --name-only --diff-filter=d main | grep -E '\\.py$$|\\.ipynb$$')
lint_package: PYTHON_FILES=src
lint_tests: PYTHON_FILES=tests
lint_tests: MYPY_CACHE=.mypy_cache_test

lint lint_diff lint_package lint_tests:
	python -m ruff check .
	[ "$(PYTHON_FILES)" = "" ] || python -m ruff format $(PYTHON_FILES) --diff
	[ "$(PYTHON_FILES)" = "" ] || python -m ruff check --select I $(PYTHON_FILES)
	[ "$(PYTHON_FILES)" = "" ] || python -m mypy --strict $(PYTHON_FILES)
	[ "$(PYTHON_FILES)" = "" ] || mkdir -p $(MYPY_CACHE) && python -m mypy --strict $(PYTHON_FILES) --cache-dir $(MYPY_CACHE)

format format_diff:
	ruff format $(PYTHON_FILES)
	ruff check --select I --fix $(PYTHON_FILES)

spell_check:
	codespell --toml pyproject.toml

spell_fix:
	codespell --toml pyproject.toml -w

######################
# 小小 运行（常用命令）
######################

# 一键启动：云端 + 执行器 + 会话（Ctrl+C 全关）
up:
	uv run xiaoxiao up

# 云端 API（前台运行，Ctrl+C 停止）
serve:
	uv run uvicorn agent.api.main:app --host 127.0.0.1 --port 8765 --reload

# 本地执行器（前台运行）
executor:
	xiaoxiao-executor

# 一条龙：问一句（示例，可改 MSG="你的话"）
MSG ?= 检查一下我的 Mac 系统状态
ask:
	xiaoxiao ask "$(MSG)"

# 看在线设备
devices:
	xiaoxiao devices

# 全量测试（单元 + 集成）
check: test integration_tests

######################
# 帮助
######################

help:
	@echo '----'
	@echo 'serve                        - 启动云端 API（127.0.0.1:8765）'
	@echo 'executor                     - 启动本地执行器（连接云端）'
	@echo 'ask MSG="..."                - 给 小小 发一句话'
	@echo 'devices                      - 查看在线执行器与能力'
	@echo 'check                        - 跑全部测试'
	@echo 'format                       - 运行代码格式化'
	@echo 'lint                         - 运行代码检查'
	@echo 'test                         - 运行单元测试'
	@echo 'tests                        - 运行单元测试'
	@echo 'test TEST_FILE=<test_file>   - 运行指定文件内的全部测试'
	@echo 'test_watch                   - watch 模式下跑单元测试'

