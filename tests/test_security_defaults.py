"""BATCH-41 R11-F11/R11-N1：生产模板最小权限与 systemd 崩溃循环防护。"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_production_template_defaults_engine_control_disabled() -> None:
    cfg = json.loads((ROOT / "config" / "engine.production.json").read_text("utf-8"))
    assert cfg["panel"]["allow_engine_control"] is False


def test_k8s_template_embedded_engine_control_disabled() -> None:
    tpl = json.loads(
        (ROOT / "scripts/deploy/k8s/task-engine.statefulset.template.json").read_text(
            "utf-8"
        )
    )
    engine_json = tpl["items"][0]["data"]["engine.json"]
    cfg = json.loads(engine_json)
    assert cfg["panel"]["allow_engine_control"] is False


def test_development_engine_json_unchanged_for_code_default_parity() -> None:
    cfg = json.loads((ROOT / "config" / "engine.json").read_text("utf-8"))
    assert cfg["panel"]["allow_engine_control"] is True


def test_systemd_template_has_start_limit_guards() -> None:
    text = (ROOT / "scripts/deploy/task-engine.service.example").read_text("utf-8")
    unit = text.split("[Service]", 1)[0]
    service = text.split("[Service]", 1)[1]
    assert "[Unit]" in unit
    assert "StartLimitIntervalSec=60" in unit
    assert "StartLimitBurst=5" in unit
    # StartLimit* 必须在 [Unit] 段（systemd 229+ 语义）
    assert "StartLimitIntervalSec" not in service
    assert "StartLimitBurst" not in service
