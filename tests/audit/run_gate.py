"""低延迟 SLO 门禁：编排测量 -> 对比 slo.json -> 打印对比表。

默认 report-only（只报告、退出码 0）；`--strict` 让 must-encode 与已启用的
env-gated 指标失败变成非零退出，`--forbid-skip` 禁止金融路径跳过测量。
所有基础设施错误（测量子进程失败、slo.json 与测量结果不一致）一律直接
报错退出 2，绝不静默降级。

示例:
  python3 tests/audit/run_gate.py --profile quick
  python3 tests/audit/run_gate.py --profile full --strict --repeat 3
  python3 tests/audit/run_gate.py --from /tmp/te_audit --out /tmp/gate.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from audit_common import env_info, write_json

AUDIT_DIR = Path(__file__).resolve().parent
SLO_PATH = AUDIT_DIR / "slo.json"

# suite 名 -> (脚本, 结果文件名)
SUITES: dict[str, tuple[str, str]] = {
    "low_latency": ("bench_low_latency.py", "low_latency.json"),
    "normal": ("bench_normal.py", "normal.json"),
    "boundaries": ("bench_boundaries.py", "boundaries.json"),
    "redis": ("bench_redis.py", "redis.json"),
}
NUMERIC_SUITES = ("low_latency", "normal", "redis")
DIRECTIONS = ("max", "min")
CLASSES = ("must-encode", "environment-sensitive", "env-gated")
REQUIRED_METRIC_FIELDS = (
    "id",
    "suite",
    "path",
    "unit",
    "direction",
    "baseline",
    "threshold",
    "class",
    "note",
)


@dataclass
class MetricResult:
    """单个指标一轮门禁的判定结果。"""

    metric_id: str
    suite: str
    unit: str
    direction: str
    klass: str
    baseline: float
    threshold: float
    value: float | None
    headroom: float | None
    jitter_pct: float | None
    jitter_exceeded: bool
    status: str
    detail: str


def load_slo(path: Path = SLO_PATH) -> dict[str, Any]:
    """读取并校验 slo.json；结构不合规直接抛 ValueError。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        raise ValueError(
            f"slo.json: 不支持的 schema_version={data.get('schema_version')}"
        )
    policy = data.get("policy")
    if not isinstance(policy, dict) or "jitter_limit_pct" not in policy:
        raise ValueError("slo.json: 缺少 policy.jitter_limit_pct")
    declared_classes = policy.get("classes")
    allowed_classes = (
        set(declared_classes)
        if isinstance(declared_classes, dict) and declared_classes
        else set(CLASSES)
    )
    metrics = data.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        raise ValueError("slo.json: metrics 必须是非空数组")
    seen: set[str] = set()
    for index, metric in enumerate(metrics):
        for field in REQUIRED_METRIC_FIELDS:
            if field not in metric:
                raise ValueError(f"slo.json: metrics[{index}] 缺少字段 {field}")
        metric_id = metric["id"]
        if metric_id in seen:
            raise ValueError(f"slo.json: 指标 id 重复: {metric_id}")
        seen.add(metric_id)
        if metric["suite"] not in SUITES:
            raise ValueError(f"slo.json: {metric_id} 的 suite 未知: {metric['suite']}")
        if metric["direction"] not in DIRECTIONS:
            raise ValueError(f"slo.json: {metric_id} direction 非法")
        if metric["class"] not in allowed_classes:
            raise ValueError(
                f"slo.json: {metric_id} class 未在 policy.classes 声明: "
                f"{metric['class']}"
            )
        for field in ("baseline", "threshold"):
            if not isinstance(metric[field], (int, float)) or metric[field] <= 0:
                raise ValueError(f"slo.json: {metric_id} {field} 必须是正数")
        if not isinstance(metric["path"], str) or "." not in metric["path"]:
            raise ValueError(f"slo.json: {metric_id} path 必须是点分路径")
        profiles = metric.get("profiles")
        if profiles is not None:
            if not isinstance(profiles, list) or not profiles:
                raise ValueError(f"slo.json: {metric_id} profiles 必须是非空数组")
            unknown = [item for item in profiles if item not in ("full", "quick")]
            if unknown:
                raise ValueError(
                    f"slo.json: {metric_id} profiles 含未知档位: {unknown}"
                )
        tolerance = metric.get("jitter_abs_tolerance")
        if tolerance is not None and (
            isinstance(tolerance, bool)
            or not isinstance(tolerance, (int, float))
            or tolerance < 0
        ):
            raise ValueError(f"slo.json: {metric_id} jitter_abs_tolerance 必须是非负数")
    return data


def write_baseline(
    slo: dict[str, Any], gate_payload: dict[str, Any], slo_path: Path
) -> list[tuple[str, float, float]]:
    """用一次门禁输出回填 baseline，threshold 保持不变。

    拒绝写入是刻意的：任何 SKIP / 缺值都说明本次测量不可作为基线，
    宁可失败也不能把「没测到」写成 0 或沿用旧值。
    """
    by_id = {metric["id"]: metric for metric in slo["metrics"]}
    measured = gate_payload.get("metrics")
    if not isinstance(measured, list) or not measured:
        raise ValueError("门禁输出缺少 metrics 数组，无法回填基线")
    changes: list[tuple[str, float, float]] = []
    seen: set[str] = set()
    for item in measured:
        metric_id = item.get("metric_id")
        if metric_id not in by_id:
            raise ValueError(
                f"门禁输出含 slo.json 未定义的指标: {metric_id}（配方已漂移）"
            )
        value = item.get("value")
        if value is None:
            reason = item.get("detail") or item.get("status")
            raise ValueError(f"{metric_id} 没有实测值（{reason}），拒绝写入基线")
        old = float(by_id[metric_id]["baseline"])
        new = float(value)
        by_id[metric_id]["baseline"] = new
        changes.append((metric_id, old, new))
        seen.add(metric_id)
    missing = sorted(
        metric_id
        for metric_id in set(by_id) - seen
        # env-gated 指标在未启用外部依赖时本就不会被测到，允许保留旧值
        if by_id[metric_id]["class"] != "env-gated"
    )
    if missing:
        raise ValueError(f"门禁输出缺少指标，拒绝写入: {missing}")

    context = gate_payload.get("context") or {}
    measured_at = time.strftime("%Y-%m-%d")
    slo["updated"] = measured_at
    slo["baseline_measured_at"] = measured_at
    slo["baseline_protocol"] = {
        "profile": context.get("profile"),
        "repeat": context.get("repeat"),
    }
    slo["baseline_env"] = gate_payload.get("env") or {}
    slo_path.write_text(
        json.dumps(slo, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return changes


def measurement_errors(repeats: list[dict[str, dict[str, Any]]]) -> list[str]:
    """收集测量脚本自报的采样异常（如 SSE 订阅失败）。"""
    problems: list[str] = []
    for round_index, round_data in enumerate(repeats, 1):
        for suite, payload in round_data.items():
            if not isinstance(payload, dict):
                continue
            for key in ("sse_errors", "interference_errors", "load_errors"):
                for item in payload.get(key) or []:
                    problems.append(f"round{round_index} {suite}.{key}: {item}")
    return problems


def resolve_path(data: Any, dotted: str) -> float:
    """按点分路径取值并确保是数值；缺失或类型不符都直接报错。"""
    current = data
    walked: list[str] = []
    for part in dotted.split("."):
        walked.append(part)
        if not isinstance(current, dict) or part not in current:
            raise KeyError(f"测量结果缺少路径 {'.'.join(walked)}")
        current = current[part]
    if isinstance(current, bool) or not isinstance(current, (int, float)):
        raise TypeError(f"路径 {dotted} 不是数值: {current!r}")
    return float(current)


def run_suite(
    suite: str,
    profile: str,
    destination: Path,
    timeout: float,
) -> None:
    """以子进程运行一个测量脚本；失败时带 stderr 抛错（保留完整输出）。"""
    script, _ = SUITES[suite]
    command = [
        sys.executable,
        str(AUDIT_DIR / script),
        "--profile",
        profile,
        "--out",
        str(destination),
    ]
    completed = subprocess.run(
        command,
        cwd=str(AUDIT_DIR),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"{suite} 测量失败（exit={completed.returncode}）\n"
            f"command: {' '.join(command)}\n"
            f"stdout tail:\n{completed.stdout[-2000:]}\n"
            f"stderr tail:\n{completed.stderr[-2000:]}"
        )
    if not destination.exists():
        raise RuntimeError(f"{suite} 未产出结果文件: {destination}")


def load_suite(suite: str, directory: Path) -> dict[str, Any]:
    """从目录加载既有测量结果；文件缺失直接报错。"""
    _, filename = SUITES[suite]
    path = directory / filename
    if not path.exists():
        raise FileNotFoundError(f"缺少 {suite} 测量结果: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"{path} 顶层必须是对象")
    return data


def evaluate_metrics(
    slo: dict[str, Any],
    repeats: list[dict[str, dict[str, Any]]],
    profile: str,
    jitter_limit: float,
) -> list[MetricResult]:
    """把每轮测量结果折算成指标判定；取多轮中位数作为代表值。"""
    results: list[MetricResult] = []
    for metric in slo["metrics"]:
        profiles = metric.get("profiles")
        if profiles is not None and profile not in profiles:
            continue
        suite = metric["suite"]
        if suite not in NUMERIC_SUITES:
            continue
        if repeats and suite not in repeats[0]:
            continue  # 该 suite 本轮未启用（如未加 --with-redis）
        values: list[float] = []
        skip_reason: str | None = None
        drift: str | None = None
        for round_data in repeats:
            data = round_data.get(suite)
            if data is None:
                drift = f"缺少 {suite} 测量结果"
                break
            if data.get("skipped") is True:
                skip_reason = str(data.get("reason", "测量被跳过"))
                break
            try:
                values.append(resolve_path(data, metric["path"]))
            except (KeyError, TypeError) as exc:
                drift = str(exc)
                break
        if skip_reason is not None:
            results.append(
                _result(metric, None, None, None, False, "SKIP", skip_reason)
            )
            continue
        if drift is not None:
            # 路径对不上说明脚本与 slo.json 已经脱节，必须暴露而不是当作通过
            results.append(
                _result(metric, None, None, None, False, "FAIL", f"指标缺失: {drift}")
            )
            continue
        value = statistics.median(values)
        jitter = None
        jitter_exceeded = False
        if len(values) > 1 and value > 0:
            deviation = max(abs(item - value) for item in values)
            jitter = round(deviation / value * 100.0, 1)
            # 亚微秒指标的相对抖动会被时钟粒度放大，允许指标声明绝对噪声底
            raw_tolerance = metric.get("jitter_abs_tolerance")
            abs_tolerance = 0.0 if raw_tolerance is None else float(raw_tolerance)
            jitter_exceeded = deviation > max(
                value * jitter_limit / 100.0, abs_tolerance
            )
        if metric["direction"] == "max":
            passed = value <= metric["threshold"]
            headroom = metric["threshold"] / value if value > 0 else None
            status = "PASS" if passed else "FAIL"
            detail = ""
            if value <= 0:
                status = "FAIL"
                detail = "测量值为 0，疑似未采到样本"
        else:
            passed = value >= metric["threshold"]
            headroom = value / metric["threshold"] if value > 0 else 0.0
            status = "PASS" if passed else "FAIL"
            detail = ""
        if jitter is not None and jitter > jitter_limit and not jitter_exceeded:
            detail = f"{detail}；抖动在绝对噪声底内" if detail else "抖动在绝对噪声底内"
        results.append(
            _result(metric, value, headroom, jitter, jitter_exceeded, status, detail)
        )
    return results


def _result(
    metric: dict[str, Any],
    value: float | None,
    headroom: float | None,
    jitter: float | None,
    jitter_exceeded: bool,
    status: str,
    detail: str,
) -> MetricResult:
    return MetricResult(
        metric_id=metric["id"],
        suite=metric["suite"],
        unit=metric["unit"],
        direction=metric["direction"],
        klass=metric["class"],
        baseline=float(metric["baseline"]),
        threshold=float(metric["threshold"]),
        value=None if value is None else round(value, 4),
        headroom=None if headroom is None else round(headroom, 2),
        jitter_pct=jitter,
        jitter_exceeded=jitter_exceeded,
        status=status,
        detail=detail,
    )


def summarize(results: list[MetricResult]) -> dict[str, Any]:
    """统计各状态数量，并分别给出「阈值失败」与「抖动超限」清单。

    两者是不同失效模式：阈值失败说明性能退化，抖动超限说明本轮机器不够安静。
    分开汇报，才能让默认的 report-only 与 --strict / --strict-jitter 各取所需。
    """
    counts: dict[str, int] = {"PASS": 0, "FAIL": 0, "SKIP": 0}
    strict_failures: list[str] = []
    jitter_failures: list[str] = []
    skipped_metrics: list[str] = []
    for item in results:
        counts[item.status] = counts.get(item.status, 0) + 1
        if item.status == "FAIL" and item.klass in {"must-encode", "env-gated"}:
            strict_failures.append(item.metric_id)
        if item.status == "SKIP":
            skipped_metrics.append(item.metric_id)
        if item.jitter_exceeded and item.klass == "must-encode":
            jitter_failures.append(f"{item.metric_id}(抖动 {item.jitter_pct}%)")
    return {
        "counts": counts,
        "strict_failures": strict_failures,
        "jitter_failures": jitter_failures,
        "skipped_metrics": skipped_metrics,
    }


def boundary_failures(boundaries: dict[str, Any]) -> list[str]:
    """边界用例执行异常才算基线破坏；已知缺陷行为不参与判定。"""
    broken: list[str] = []
    for name, payload in boundaries.items():
        if isinstance(payload, dict) and "error" in payload:
            broken.append(f"{name}: {payload['error']}")
    return broken


def _fmt(value: float | None, digits: int = 4) -> str:
    if value is None:
        return "-"
    return f"{value:.{digits}f}".rstrip("0").rstrip(".") or "0"


def print_table(results: list[MetricResult], context: dict[str, Any]) -> None:
    print(
        "低延迟 SLO 门禁 "
        f"(profile={context['profile']}, repeat={context['repeat']}, "
        f"mode={context['mode']})"
    )
    header = (
        f"{'指标':<38} {'类别':<21} {'基线':>10} {'阈值':>10} "
        f"{'实测':>10} {'余量':>7} {'抖动%':>7} 结果"
    )
    print(header)
    print("-" * len(header))
    for item in results:
        jitter = "-" if item.jitter_pct is None else f"{item.jitter_pct:.1f}"
        headroom = "-" if item.headroom is None else f"x{item.headroom:.2f}"
        print(
            f"{item.metric_id:<38} {item.klass:<21} "
            f"{_fmt(item.baseline):>10} {_fmt(item.threshold):>10} "
            f"{_fmt(item.value):>10} {headroom:>7} {jitter:>7} {item.status}"
            + (f"  {item.detail}" if item.detail else "")
        )


def print_boundaries(boundaries: dict[str, Any]) -> None:
    print("\n边界行为记录（只记录，不作为告警判据）：")
    for name, payload in boundaries.items():
        if not isinstance(payload, dict):
            print(f"  - {name}: {payload!r}")
            continue
        if "error" in payload:
            print(f"  - {name}: 执行异常 {payload['error']}")
            continue
        note = payload.get("note", "")
        print(f"  - {name}: {note}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="task_engine 低延迟 SLO 门禁")
    parser.add_argument("--profile", choices=("quick", "full"), default="quick")
    parser.add_argument(
        "--strict", action="store_true", help="must-encode 阈值失败时非零退出"
    )
    parser.add_argument(
        "--strict-jitter",
        action="store_true",
        help="p99 抖动超过阈值时非零退出（需安静/独占 runner）",
    )
    parser.add_argument(
        "--repeat", type=int, default=1, help="重复测量轮数（抖动评估）"
    )
    parser.add_argument("--out", default="", help="把对比表写入 JSON")
    parser.add_argument("--from", dest="from_dir", default="", help="复用既有测量目录")
    parser.add_argument("--with-redis", action="store_true", help="附带真实 Redis 测量")
    parser.add_argument(
        "--forbid-skip",
        action="store_true",
        help="任何已声明指标被跳过时非零退出（金融验证路径）",
    )
    parser.add_argument("--jitter-limit", type=float, default=None)
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--slo", default=str(SLO_PATH), help="阈值文件路径")
    parser.add_argument(
        "--write-baseline",
        metavar="GATE_JSON",
        default="",
        help="用既有门禁输出回填 baseline（threshold 不变）后退出",
    )
    args = parser.parse_args(argv)

    if args.repeat < 1:
        parser.error("--repeat 必须 >= 1")
    if args.from_dir and args.repeat > 1:
        parser.error("--from 与 --repeat 不能同时使用")

    slo = load_slo(Path(args.slo))
    if args.write_baseline:
        payload = json.loads(Path(args.write_baseline).read_text(encoding="utf-8"))
        try:
            changes = write_baseline(slo, payload, Path(args.slo))
        except (ValueError, KeyError, TypeError) as exc:
            print(f"基线回填失败: {exc}", file=sys.stderr)
            return 2
        for metric_id, old, new in changes:
            print(f"{metric_id:<38} {old:>12} -> {new:>12}")
        print(f"已回填 {len(changes)} 个基线到 {args.slo}（threshold 未改动）")
        return 0
    jitter_limit = (
        args.jitter_limit
        if args.jitter_limit is not None
        else float(slo["policy"]["jitter_limit_pct"])
    )
    suites = list(NUMERIC_SUITES)
    if not args.with_redis:
        suites.remove("redis")

    workdir = Path(tempfile.mkdtemp(prefix="te_gate_"))
    repeats: list[dict[str, dict[str, Any]]] = []
    boundaries: dict[str, Any] = {}
    try:
        if args.from_dir:
            source = Path(args.from_dir)
            repeats.append({name: load_suite(name, source) for name in suites})
            boundaries = load_suite("boundaries", source)
        else:
            for index in range(args.repeat):
                round_result: dict[str, dict[str, Any]] = {}
                for suite in suites:
                    _, filename = SUITES[suite]
                    destination = workdir / f"{index}_{filename}"
                    print(
                        f"[{index + 1}/{args.repeat}] running {suite} ...",
                        file=sys.stderr,
                        flush=True,
                    )
                    run_suite(suite, args.profile, destination, args.timeout)
                    round_result[suite] = json.loads(
                        destination.read_text(encoding="utf-8")
                    )
                repeats.append(round_result)
            boundary_path = workdir / SUITES["boundaries"][1]
            print("running boundaries ...", file=sys.stderr, flush=True)
            run_suite("boundaries", args.profile, boundary_path, args.timeout)
            boundaries = json.loads(boundary_path.read_text(encoding="utf-8"))
    except (RuntimeError, FileNotFoundError, ValueError, KeyError, TypeError) as exc:
        print(f"门禁基础设施错误: {exc}", file=sys.stderr)
        return 2

    results = evaluate_metrics(slo, repeats, args.profile, jitter_limit)
    summary = summarize(results)
    broken = boundary_failures(boundaries)
    sample_problems = measurement_errors(repeats)

    context = {
        "profile": args.profile,
        "repeat": args.repeat,
        "mode": "strict" if args.strict else "report-only",
        "strict_jitter": args.strict_jitter,
        "forbid_skip": args.forbid_skip,
        "jitter_limit_pct": jitter_limit,
        "measured_at": time.strftime("%Y-%m-%d"),
    }
    print_table(results, context)
    print_boundaries(boundaries)
    print(
        f"\n汇总: PASS={summary['counts'].get('PASS', 0)} "
        f"FAIL={summary['counts'].get('FAIL', 0)} "
        f"SKIP={summary['counts'].get('SKIP', 0)} "
        f"| 边界用例={len(boundaries)} 条（异常 {len(broken)} 条）"
    )
    if broken:
        for item in broken:
            print(f"  边界用例执行异常: {item}", file=sys.stderr)
    if sample_problems:
        for item in sample_problems:
            print(f"  采样异常: {item}", file=sys.stderr)

    if args.out:
        write_json(
            args.out,
            {
                "context": context,
                "env": env_info(),
                "summary": summary,
                "metrics": [asdict(item) for item in results],
                "boundaries": boundaries,
                "boundary_errors": broken,
                "measurement_errors": sample_problems,
            },
        )
        print(f"对比表已写入 {args.out}")

    if broken:
        print("门禁基础设施错误: 边界用例崩溃，基线不可信", file=sys.stderr)
        return 2
    failed = False
    if args.strict and summary["strict_failures"]:
        print(
            "strict 阈值失败: " + ", ".join(summary["strict_failures"]),
            file=sys.stderr,
        )
        failed = True
    if args.forbid_skip and summary["skipped_metrics"]:
        print(
            "金融验证路径禁止 SKIP: " + ", ".join(summary["skipped_metrics"]),
            file=sys.stderr,
        )
        failed = True
    if args.strict_jitter and summary["jitter_failures"]:
        print(
            "抖动超限（建议在独占/绑核 runner 上复测）: "
            + ", ".join(summary["jitter_failures"]),
            file=sys.stderr,
        )
        failed = True
    if failed:
        return 1
    if summary["jitter_failures"]:
        print("提示: 本轮有抖动超限指标，但未加 --strict-jitter，不影响退出码。")
    if args.strict:
        print("strict 阈值判定通过")
    else:
        print("report-only：不阻塞合并；--strict 管阈值，--strict-jitter 管抖动。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
