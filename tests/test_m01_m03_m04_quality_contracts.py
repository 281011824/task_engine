"""BATCH-48：M01/M03/M04 公共 API 契约、静默异常清零与 CLI 拆分回归。"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from task_engine import cli

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_SCOPE = ("core", "network", "tasks", "config")
RUNTIME_SCOPE = ("core", "network", "tasks", "config", "run.py", "cli.py")


def _iter_py(targets: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    for name in targets:
        path = ROOT / name
        if path.is_file():
            files.append(path)
            continue
        if path.is_dir():
            files.extend(
                sorted(
                    item
                    for item in path.rglob("*.py")
                    if "__pycache__" not in item.parts
                )
            )
    return files


def test_public_module_api_contract() -> None:
    missing: list[str] = []
    total = 0
    for path in _iter_py(PUBLIC_SCOPE):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                continue
            if node.name.startswith("_"):
                continue
            total += 1
            if not ast.get_docstring(node):
                missing.append(f"{path.relative_to(ROOT)}:{node.name}:docstring")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = [
                    item
                    for item in node.args.args + node.args.kwonlyargs
                    if item.arg not in ("self", "cls")
                ]
                if node.returns is None or any(
                    item.annotation is None for item in args
                ):
                    missing.append(f"{path.relative_to(ROOT)}:{node.name}:type")
    assert total >= 231
    assert missing == []


def _silent_handlers(targets: tuple[str, ...]) -> list[str]:
    silent: list[str] = []
    for path in _iter_py(targets):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler) or not node.body:
                continue
            bodies: list[ast.stmt] = []
            for statement in node.body:
                if isinstance(statement, (ast.Pass, ast.Continue)):
                    bodies.append(statement)
                elif isinstance(statement, ast.Return) and (
                    statement.value is None
                    or (
                        isinstance(statement.value, ast.Constant)
                        and statement.value.value is None
                    )
                ):
                    bodies.append(statement)
            if len(bodies) == len(node.body):
                silent.append(
                    f"{path.relative_to(ROOT)}:{node.lineno}:"
                    f"{type(node.type).__name__ if node.type else '-'}"
                )
    return silent


def test_no_silent_except_handlers_in_runtime_scope() -> None:
    assert _silent_handlers(RUNTIME_SCOPE) == []
    audit_doc = ROOT / "docs" / "exception-audit.md"
    assert audit_doc.is_file()
    text = audit_doc.read_text(encoding="utf-8")
    assert "AST 裸静默分支 **0 处**" in text
    assert "logger.debug" in text


def test_cli_main_help_returns_zero_and_keeps_parser(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli.main([])
    assert code == 0
    captured = capsys.readouterr()
    assert "task_engine.cli" in captured.out
    assert "create project" in captured.out
    assert "hello_world watch" in captured.out


def test_cli_deprecated_new_project_maps_to_exit_two(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli.main(["new-project", "--name", "demo"])
    assert code == 2
    captured = capsys.readouterr()
    assert "已废弃" in captured.err
    assert "create project" in captured.err


def test_exception_audit_and_public_api_docs_exist() -> None:
    exception_doc = ROOT / "docs" / "exception-audit.md"
    public_doc = ROOT / "docs" / "public-api-audit.md"
    assert exception_doc.is_file()
    assert public_doc.is_file()
    assert "100%" in public_doc.read_text(encoding="utf-8")
