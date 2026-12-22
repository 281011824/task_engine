"""规则状态持久化：单文件 JSON + 原子替换，够小而无需数据库。"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

from task_engine.core.events import utc_ms_now

from .models import Rule

log = logging.getLogger(__name__)

_VERSION = 1


class RuleStore:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser().resolve()
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> list[Rule]:
        if not self._path.exists():
            return []
        with self._lock:
            raw = self._path.read_text(encoding="utf-8")
        data = json.loads(raw)
        rules = data.get("rules") if isinstance(data, dict) else None
        if not isinstance(rules, list):
            raise ValueError(f"invalid trading state file: {self._path}")  # noqa: TRY004 — 文件格式错误
        return [Rule.from_dict(item) for item in rules]

    def save(self, rules: list[Rule]) -> None:
        payload = {
            "version": _VERSION,
            "saved_at": utc_ms_now(),
            "rules": [rule.to_dict() for rule in rules],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._path)
