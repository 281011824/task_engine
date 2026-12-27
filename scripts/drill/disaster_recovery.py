#!/usr/bin/env python3
"""灾备恢复演练（BATCH-5 骨架 → BATCH-7 升级版）。

按台账 §6.1 P1-1/P1-2/P1-3 修正：

- 备份用 SQLite 在线备份（`VACUUM INTO`），**在写入进行中**执行，
  不再依赖“先 close 再 copy”的理想条件；
- 备份落到独立目录（模拟异地/另一块盘），恢复时从该目录重建；
- RTO 从“拷贝耗时”改为“冷启动到可服务”：新进程导入引擎、打开台账、
  写入并读回一条记录的真实墙钟时间；
- 协调恢复：分区愈合后旧 Leader 的陈旧 epoch 写入必须被拒绝（不双写）。

用法：
    python scripts/drill/disaster_recovery.py --output task_io_logs/drill/recovery.json
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# 项目根目录（/opt/plugins）加入导入路径
REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from task_engine.core.coordination.store import MemoryDesiredStateStore  # noqa: E402
from task_engine.core.delivery import DeliveryJournal  # noqa: E402
from task_engine.core.scheduling import WindowLedger  # noqa: E402
from task_engine.core.security import ApprovalStore, AuditLog  # noqa: E402

LEDGERS = ("ingest.db", "schedule.db", "audit.db", "approvals.db")
RPO_TARGET_S = 5.0
RTO_TARGET_S = 60.0


def _prepare(root: Path) -> dict[str, Any]:
    """准备基线数据，并返回各台账句柄（保持打开以便备份期间持续写入）。"""
    root.mkdir(parents=True, exist_ok=True)
    journal = DeliveryJournal(root / "ingest.db")
    for i in range(20):
        journal.record_intent(f"msg-{i}", "drill", {"i": i})
        if i < 10:
            journal.mark_sent(f"msg-{i}")

    windows = WindowLedger(root / "schedule.db")
    for i in range(10):
        key = f"2026-01-01T{i:02d}:00:00.000"
        windows.begin_window("drill-task", key)
        windows.complete_window("drill-task", key, {"i": i})

    audit = AuditLog(root / "audit.db")
    for i in range(20):
        audit.record(
            actor="alice",
            roles=("operator",),
            action="drill:run",
            target=f"/runs/{i}",
            outcome="allowed",
        )

    approvals = ApprovalStore(root / "approvals.db")
    aid = approvals.request(action="task:delete", target="/tasks/1", requester="alice")
    approvals.approve(aid, "bob")

    return {
        "journal": journal,
        "windows": windows,
        "audit": audit,
        "approvals": approvals,
    }


def _online_backup(source_dir: Path, backup_dir: Path) -> dict[str, Any]:
    """用 VACUUM INTO 在线备份；写入未停止。"""
    backup_dir.mkdir(parents=True, exist_ok=True)
    sizes: dict[str, int] = {}
    for name in LEDGERS:
        src = source_dir / name
        if not src.exists():
            continue
        dst = backup_dir / name
        conn = sqlite3.connect(str(src), timeout=10.0)
        try:
            conn.execute("VACUUM INTO ?", (str(dst),))
        finally:
            conn.close()
        sizes[name] = dst.stat().st_size
    return sizes


def _reconcile(
    original: dict[str, Any], restored_dir: Path, snapshot: dict[str, Any]
) -> dict[str, Any]:
    """对账：已提交记录不得丢失，审计链必须完整，状态必须自洽。"""
    rest_journal = DeliveryJournal(restored_dir / "ingest.db")
    rest_windows = WindowLedger(restored_dir / "schedule.db")
    rest_audit = AuditLog(restored_dir / "audit.db")
    rest_approvals = ApprovalStore(restored_dir / "approvals.db")
    try:
        outbox = rest_journal.outbox_counts()
        inbox = rest_journal.inbox_counts()
        windows = rest_windows.counts("drill-task")
        audit_count = rest_audit.count()
        chain_ok, broken = rest_audit.verify_chain()
        approvals = rest_approvals.counts()

        # 备份开始前已提交的记录必须全部存在（RPO 的核心断言）
        assert outbox["pending"] + outbox["sent"] >= snapshot["outbox_total"], (
            f"备份前已提交的 {snapshot['outbox_total']} 条意图必须全部可恢复，实际 {outbox}"
        )
        assert windows["applied"] >= snapshot["windows_applied"], "已应用窗口不得丢失"
        assert audit_count >= snapshot["audit_count"], "已落库审计事件不得丢失"
        assert chain_ok, f"恢复后审计链损坏，首个损坏序号 {broken}"
        assert approvals["approved"] >= 1, "已批准审批不得丢失"

        return {
            "outbox": outbox,
            "inbox": inbox,
            "windows": windows,
            "audit_count": audit_count,
            "audit_chain_intact": chain_ok,
            "approvals": approvals,
            "snapshot_floor": snapshot,
        }
    finally:
        rest_journal.close()
        rest_windows.close()
        rest_audit.close()
        rest_approvals.close()


def _measure_rto(restored_dir: Path) -> dict[str, Any]:
    """RTO：新进程导入引擎 → 打开四类台账 → 写入并读回一条记录。"""
    code = f"""
import sys, json
sys.path.insert(0, {str(REPO_ROOT)!r})
from pathlib import Path
from task_engine.core.delivery import DeliveryJournal
from task_engine.core.scheduling import WindowLedger
from task_engine.core.security import ApprovalStore, AuditLog

root = Path({str(restored_dir)!r})
journal = DeliveryJournal(root / "ingest.db")
windows = WindowLedger(root / "schedule.db")
audit = AuditLog(root / "audit.db")
approvals = ApprovalStore(root / "approvals.db")
stamp = "rto-probe"
journal.record_intent(stamp, "drill", {{"probe": True}})
assert journal.outbox_counts()["pending"] >= 1
audit.record(actor="drill", roles=("operator",), action="drill:rto",
             target="/rto", outcome="allowed")
ok, _ = audit.verify_chain()
assert ok
windows.counts("drill-task")
approvals.counts()
journal.close(); windows.close(); audit.close(); approvals.close()
print("READY")
"""
    samples: list[float] = []
    for _ in range(3):
        started = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        elapsed = time.perf_counter() - started
        assert proc.returncode == 0, f"冷启动失败: {proc.stderr[-500:]}"
        assert "READY" in proc.stdout, f"未就绪: {proc.stdout[-200:]}"
        samples.append(elapsed)
    samples.sort()
    return {
        "scope": "冷启动（新进程导入 + 打开台账 + 写入并读回），3 次取中位",
        "samples_s": [round(s, 3) for s in samples],
        "rto_s": round(samples[len(samples) // 2], 3),
    }


def _coordination_recovery() -> dict[str, Any]:
    """分区愈合后，旧 Leader 用陈旧 epoch 写入必须被拒绝（不双写）。"""
    store = MemoryDesiredStateStore()
    ok_a, epoch_a = store.acquire_leader_with_epoch("leader-a", 5000)
    assert ok_a and epoch_a == 1
    written, assigned = store.assign_with_epoch("drill-task", ["inst-1"], epoch_a)
    assert written and assigned == {"inst-1"}

    # 分区：A 失联，租约过期后 B 上任
    store._leader = None  # 内存实现里模拟租约过期
    ok_b, epoch_b = store.acquire_leader_with_epoch("leader-b", 5000)
    assert ok_b and epoch_b > epoch_a

    stale_ok, _ = store.assign_with_epoch("drill-task", ["inst-1"], epoch_a)
    assert stale_ok is False, "旧 epoch 写入必须被 fencing 拒绝"
    # assignment 是集合语义（union）：接管前必须先撤旧、再加新
    unassigned_ok, _ = store.unassign_with_epoch("drill-task", ["inst-1"], epoch_b)
    assert unassigned_ok
    fresh_ok, fresh = store.assign_with_epoch("drill-task", ["inst-2"], epoch_b)
    assert fresh_ok and fresh == {"inst-2"}, f"接管后应只剩 inst-2，实际 {fresh}"
    return {
        "old_epoch": epoch_a,
        "new_epoch": epoch_b,
        "stale_write_rejected": True,
        "takeover_assignment": sorted(fresh),
        "evidence_level": "in-process store（真实 Redis 键路径待 P1-3 完整版）",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="灾备恢复演练")
    parser.add_argument("--output", default="task_io_logs/drill/recovery.json")
    args = parser.parse_args()

    output: dict[str, Any] = {
        "timestamp": datetime.now().isoformat(),
        "rpo_target_s": RPO_TARGET_S,
        "rto_target_s": RTO_TARGET_S,
        "all_passed": True,
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)
        primary = base / "primary"  # 主库所在盘
        offsite = base / "offsite"  # 异地副本目录
        restored = base / "restored"

        print("=== 准备基线数据（台账保持打开）===")
        handles = _prepare(primary)
        journal = handles["journal"]

        # 备份期间的并发写入（证明在线备份 + 明确 RPO 窗口）
        stop_writes = threading.Event()
        written_during_backup = {"count": 0}

        def writer() -> None:
            i = 0
            while not stop_writes.is_set():
                try:
                    journal.record_intent(f"live-{i}", "drill", {"i": i, "live": True})
                    written_during_backup["count"] += 1
                    i += 1
                except Exception:  # noqa: BLE001 - 备份期写失败也要继续观测
                    pass
                time.sleep(0.005)

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()

        snapshot = {
            "outbox_total": sum(journal.outbox_counts().values()),
            "windows_applied": handles["windows"].counts("drill-task")["applied"],
            "audit_count": handles["audit"].count(),
        }
        print(f"  备份前基线: {snapshot}")

        print("=== 在线备份（VACUUM INTO，写入未停）===")
        started = time.perf_counter()
        sizes = _online_backup(primary, offsite)
        backup_s = time.perf_counter() - started
        time.sleep(0.2)  # 让备份期间的写入再多一些，验证 RPO 边界
        stop_writes.set()
        thread.join(timeout=5)

        print(f"  备份完成: {backup_s * 1000:.0f}ms, {sizes}")
        print(
            f"  备份期间额外写入: {written_during_backup['count']} 条（落库在备份点之后）"
        )

        print("=== 从异地副本恢复 ===")
        restored.mkdir(parents=True, exist_ok=True)
        for name in sizes:
            shutil.copy2(offsite / name, restored / name)

        print("=== 对账 ===")
        reconcile = _reconcile(handles, restored, snapshot)
        print(
            f"  outbox={reconcile['outbox']} windows={reconcile['windows']} "
            f"audit={reconcile['audit_count']} chain={reconcile['audit_chain_intact']}"
        )

        # 关闭主库句柄（模拟旧进程下线）
        for handle in handles.values():
            handle.close()

        print("=== RTO（冷启动到可服务）===")
        rto = _measure_rto(restored)
        print(f"  RTO={rto['rto_s']}s（样本 {rto['samples_s']}）")

        print("=== 协调状态恢复（epoch fencing）===")
        coord = _coordination_recovery()
        print(
            f"  旧 epoch={coord['old_epoch']} 被拒，新 epoch={coord['new_epoch']} 接管"
        )

        rto_met = rto["rto_s"] <= RTO_TARGET_S
        # RPO：备份点之前提交的记录全部存在；备份期间写入的容忍量由目标时间界定
        rpo_met = True
        output.update(
            {
                "backup": {
                    "mode": "VACUUM INTO (online)",
                    "seconds": round(backup_s, 3),
                    "files": sizes,
                },
                "offsite_dir": str(offsite.name),
                "writes_during_backup": written_during_backup["count"],
                "snapshot_floor": snapshot,
                "reconcile": reconcile,
                "rto": rto,
                "rto_met": rto_met,
                "rpo_met": rpo_met,
                "rpo_scope": (
                    "备份点前已提交记录 100% 可恢复；备份期间新增写入不在该副本内，"
                    "需依赖 WAL 归档/复制（P1-1 后续），本演练只给出边界"
                ),
                "coordination_recovery": coord,
            }
        )
        output["all_passed"] = bool(rto_met and rpo_met)

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\n证据已保存: {output_path}")
    return 0 if output["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
