# OpenWoPan 开发任务入口。
#
# 只是 uv 命令的薄包装，不引入任何新工具：所有目标最终都走 uv run，
# 参数与 .github/workflows 里的 CI 保持一致，避免本地过、CI 挂。
#
# 依赖：uv（https://docs.astral.sh/uv/）+ GNU Make。
# Windows 若没有 make，等价命令见 README「开发命令」。
#
#   make dev    源码启动，DEBUG 日志
#   make help   查看全部目标

.DEFAULT_GOAL := help

APP := uv run openwopan
PYTEST := uv run pytest
RUFF := uv run ruff
MYPY := uv run mypy

# CI 用 xvfb 把界面测试和逻辑测试分开跑，本地不拆窗口系统，但目标保留同名分组。
UI_TESTS := tests/test_main_window.py tests/test_login_window.py tests/test_app_controller.py

.PHONY: help sync run dev smoke test test-ui lint fmt check cov clean

help: ## 显示可用目标
	@echo "OpenWoPan 开发命令："
	@echo
	@grep -E '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*## "}; {printf "  make %-10s %s\n", $$1, $$2}'
	@echo
	@echo "提示：make dev 会以 DEBUG 日志启动，不修改 settings.json。"

sync: ## 按 uv.lock 同步依赖（含 dev 组，与 CI 一致）
	uv sync --frozen --dev

run: ## 源码启动应用
	$(APP)

dev: ## 源码启动应用，DEBUG 日志（OPENWOPAN_LOG_LEVEL=DEBUG）
	OPENWOPAN_LOG_LEVEL=DEBUG $(APP)

smoke: ## 冒烟启动：初始化全部依赖后立刻退出，验证环境可用
	OPENWOPAN_SMOKE_TEST=1 $(APP)

test: ## 跑全部测试
	$(PYTEST)

test-ui: ## 只跑界面相关测试（对齐 CI 的 ui-tests 分组）
	$(PYTEST) $(UI_TESTS)

lint: ## 静态检查：ruff + mypy（与 CI 同参数）
	$(RUFF) check src tests
	$(MYPY) src

fmt: ## 自动修复 ruff 可修复项（只动 check，不跑 format）
	$(RUFF) check --fix src tests

check: lint test ## 提交前全量自检：lint + test

cov: ## 覆盖率报告；低于 pyproject 里 fail_under=95 会直接失败
	$(PYTEST) --cov=src/openwopan --cov-branch --cov-report=term-missing

clean: ## 清理本地缓存与构建产物（只动项目内路径）
	rm -rf .pytest_cache .ruff_cache .mypy_cache build .coverage .coverage-ui .coverage-logic
	find src tests -name '__pycache__' -type d -prune -exec rm -rf {} +
