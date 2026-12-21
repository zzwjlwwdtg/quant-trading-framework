"""backtest_verdicts.py — 回测 verdict **单一源** (机器可读, 系统可消费)

设计目的:
    每个 _backtest_*.py 跑完的 verdict (pass/edge/reject + 参数 + 阈值) 之前只印到
    stdout, 用户看完就散. 系统下次不会知道 "上次 stop backtest 说 trail_8 是最优".
    本模块让 verdict 落盘为 json, 谁需要就 read_verdict(name), 天然闭环.

结构 (signals/backtest_verdicts/<name>.json):
    {
      "name": "stop_distance",
      "verdict": "keep_baseline",     # pass / edge / reject / keep_baseline
      "run_at": "2026-09-02T12:00:00+00:00",
      "params": {"universe": "trade_log", "n": 24, "horizons": [30]},
      "metrics": {"baseline_avg": -2.21, "best_alt": "trail_5", "best_alt_delta_pp": 0.04},
      "conclusion": "trail_8 已本地最优, 收窄扩宽都无改善",
      "next_review_days": 60,          # 60 天后再跑
      "should_integrate": false,        # verdict 是否值得改代码
      "recommendation": "keep TRAILING_STOP_BASE_PCT=0.08"
    }

API:
    write_verdict(name, verdict, **fields) -> Path
    read_verdict(name) -> dict | None
    list_verdicts_needing_review() -> list[dict]  # next_review 到期的
    all_verdicts() -> list[dict]                  # 全部 (dashboard 用)
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from config import SIGNALS_DIR
from atomic_io import atomic_write_json

_VERDICTS_DIR = Path(SIGNALS_DIR) / "backtest_verdicts"

# EVO-20261130-1: "failed" = 预注册 OOS 未通过且该批 OOS 数据作废, 永不再评同一假设
_VALID_VERDICTS = {"pass", "edge", "reject", "keep_baseline", "inconclusive", "failed"}


def _path(name: str) -> Path:
    """安全化 name → 允许 [a-z0-9_-]."""
    safe = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in name.lower())
    return _VERDICTS_DIR / f"{safe}.json"


def write_verdict(name: str, verdict: str, *,
                   conclusion: str = "",
                   metrics: Optional[dict] = None,
                   params: Optional[dict] = None,
                   next_review_days: int = 60,
                   should_integrate: bool = False,
                   recommendation: str = "") -> Path:
    """写 verdict. atomic, 覆盖同 name 的老版本. 返写入 path."""
    if verdict not in _VALID_VERDICTS:
        raise ValueError(f"invalid verdict {verdict!r}, must be one of {_VALID_VERDICTS}")
    _VERDICTS_DIR.mkdir(parents=True, exist_ok=True)
    p = _path(name)
    payload = {
        "name":              name,
        "verdict":           verdict,
        "run_at":            datetime.now(timezone.utc).isoformat(),
        "conclusion":        conclusion,
        "metrics":           metrics or {},
        "params":            params or {},
        "next_review_days":  int(next_review_days),
        "should_integrate":  bool(should_integrate),
        "recommendation":    recommendation,
    }
    atomic_write_json(p, payload)
    return p


def read_verdict(name: str) -> Optional[dict]:
    p = _path(name)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def all_verdicts() -> list[dict]:
    if not _VERDICTS_DIR.exists():
        return []
    out = []
    for p in sorted(_VERDICTS_DIR.glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def list_verdicts_needing_review() -> list[dict]:
    """返 next_review_days 已过期的 verdict, dashboard/weekly 用作提醒."""
    now = datetime.now(timezone.utc)
    stale = []
    for v in all_verdicts():
        try:
            run_at = datetime.fromisoformat(v["run_at"].replace("Z", "+00:00"))
            interval = timedelta(days=int(v.get("next_review_days", 60)))
            if now - run_at > interval:
                age_days = (now - run_at).days
                stale.append({**v, "age_days": age_days})
        except Exception:
            continue
    return stale


# ── EVO-20261129-1: 超卖/反弹 narrative → verdict banner 匹配工具 ──────────────

# 超卖/反弹/过热/反转/涉及指标关键词，用于 narrative 侧 & verdict 侧双向匹配
_OVERSOLD_TOPIC_RE = re.compile(
    r"\b(?:oversold|bounce|overheated|overbought|reversal)\b"
    r"|超卖|反弹|过热|反转|消息反转|共振|★{2,}"
    r"|\bRSI\b|\bCCI\b|\bBIAS\b|%B\b|\bBollinger\b",
    re.I,
)

# 从文本里提取 EVO-id (EVO-YYYYMMDD-N 格式)
_EVO_ID_RE = re.compile(r"EVO-\d{8}-\d+")


def _verdict_passed_state(verdict_str: str) -> str:
    """把 verdict 枚举映射为 banner 展示用的 passed / failed / inconclusive."""
    if verdict_str == "pass":
        return "passed"
    if verdict_str in ("reject", "edge", "failed"):
        return "failed"
    return "inconclusive"


def _extract_evo_id(verdict: dict) -> Optional[str]:
    """从 verdict 的文本字段里提取 EVO-id; 找不到返回 None."""
    for field in ("conclusion", "recommendation", "name"):
        m = _EVO_ID_RE.search(str(verdict.get(field) or ""))
        if m:
            return m.group(0)
    # 也检查 params 值
    for val in (verdict.get("params") or {}).values():
        m = _EVO_ID_RE.search(str(val))
        if m:
            return m.group(0)
    return None


def _extract_oos_n(verdict: dict) -> Optional[int]:
    """从 verdict metrics 提取 OOS 样本数 (尝试多个常见字段名)."""
    metrics = verdict.get("metrics") or {}
    for key in ("n_oos", "oos_n", "n_independent", "n_valid", "n_trades", "sample_n", "n"):
        val = metrics.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return int(val)
    return None


def find_oversold_related_verdicts(narrative_text: str) -> list[dict]:
    """扫描 narrative 文本里的超卖/反弹/指标关键词, 返回主题匹配的 verdict 列表.

    两端同时含关键词才算匹配: narrative 侧 AND verdict name/conclusion 侧.
    没有匹配时返回空列表; 调用方应判断 narrative 是否含触发词再决定是否标 inconclusive.
    纯只读, 不改 verdict 文件.
    """
    if not _OVERSOLD_TOPIC_RE.search(narrative_text):
        return []
    matched = []
    for v in all_verdicts():
        # name 里的下划线是词字符, \b 边界匹配失效; 替换为空格让词边界正常工作
        searchable = " ".join([
            str(v.get("name") or "").replace("_", " "),
            str(v.get("conclusion") or ""),
            str(v.get("recommendation") or ""),
        ])
        if _OVERSOLD_TOPIC_RE.search(searchable):
            matched.append(v)
    return matched


def format_verdict_banner(verdict: dict) -> dict:
    """把单个 verdict 格式化为 postmortem 展示用的 banner dict.

    纯只读, 不改 verdict 文件.
    """
    name        = verdict.get("name", "unknown")
    verdict_str = verdict.get("verdict", "inconclusive")
    passed_st   = _verdict_passed_state(verdict_str)
    evo_id      = _extract_evo_id(verdict) or "(no EVO-id)"
    oos_n       = _extract_oos_n(verdict)
    n_part      = f" OOS N={oos_n}" if oos_n is not None else ""
    policy      = (
        "该叙述有 OOS 支撑, 但均值差不证明个别卖出可避免"
        if passed_st == "passed"
        else "该叙述当前不构成止损例外理由"
    )
    banner_text = (
        f"[research state] {evo_id} {name} = {passed_st}"
        f" ({verdict_str}{n_part}), {policy}"
    )
    return {
        "proposal":        "EVO-20261129-1",
        "read_only":       True,
        "verdict_name":    name,
        "evo_id":          evo_id,
        "verdict":         verdict_str,
        "passed_state":    passed_st,
        "oos_n":           oos_n,
        "conclusion":      verdict.get("conclusion", ""),
        "banner_text":     banner_text,
        "run_at":          verdict.get("run_at", ""),
        "should_integrate": verdict.get("should_integrate", False),
    }


def update_live_followup(name: str, live_followup: dict) -> Path:
    """原子更新 verdict 的 live_followup 字段, 不改 verdict/metrics 等主体.

    若 verdict 文件不存在则先建占位 (verdict="inconclusive") 再写入.
    EVO-20261122-1: 供 _probe_veto_live_tracker 落盘 live 偏离检验结果用.
    """
    _VERDICTS_DIR.mkdir(parents=True, exist_ok=True)
    p = _path(name)
    existing: dict = {}
    if p.exists():
        try:
            existing = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    if not existing:
        existing = {
            "name":             name,
            "verdict":          "inconclusive",
            "run_at":           datetime.now(timezone.utc).isoformat(),
            "conclusion":       "预注册 OOS verdict 待更新",
            "metrics":          {},
            "params":           {},
            "next_review_days": 30,
            "should_integrate": False,
            "recommendation":   "",
        }
    existing["live_followup"] = live_followup
    atomic_write_json(p, existing)
    return p


# ─────────────────────────────────────────────────────────────────────────
#  EVO-20261221-1: 机械止损规则的实盘成绩单 (只读监控, 不改任何止损参数)
#  口径写死 (预注册, 运行时不得调整):
#   卖飞 = 止损后 T+10 收盘高于卖出价 +3%; 避损 = 低于卖出价 -3%
#   基准 = trail_8 回测里同口径止损后 T+10 样本, 卖飞率取 5%–95% 分位 (固定种子 bootstrap, 抽样量=实盘 n)
#   n<20 只显示"样本不足"; 告警须同时满足: 实盘卖飞率 > 基准 95 分位 且 实盘中位数 − 基准中位数 > 2pp
#   告警只生成调查任务 (查执行/数据), 不生成参数修改, 也不能作为放宽止损的依据
# ─────────────────────────────────────────────────────────────────────────
STOP_RULE_SCORECARD_NAME = "stop_rule_live_scorecard"
STOP_RULE_FLY_PCT = 3.0
STOP_RULE_AVOID_PCT = -3.0
STOP_RULE_MIN_LIVE_N = 20
STOP_RULE_MEDIAN_GAP_PP = 2.0
STOP_RULE_BAND = (0.05, 0.95)
STOP_RULE_BOOT_N = 2000
STOP_RULE_BOOT_SEED = 20261221
STOP_RULE_MIN_BASELINE_N = 20


def _finite_floats(values) -> list[float]:
    import math
    out = []
    for v in values or []:
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            out.append(float(v))
    return out


def _quantile(sorted_vals: list[float], q: float) -> Optional[float]:
    if not sorted_vals:
        return None
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def stop_rule_outcome_stats(t10_returns) -> dict:
    """一组止损后 T+10 收益(%) → n/均值/中位数/胜率/卖飞率/避损率. 空样本各统计量为 None."""
    vals = sorted(_finite_floats(t10_returns))
    n = len(vals)
    if not n:
        return {"n": 0, "mean": None, "median": None, "win_rate": None,
                "fly_rate": None, "avoid_rate": None}
    return {
        "n": n,
        "mean": round(sum(vals) / n, 4),
        "median": round(_quantile(vals, 0.5), 4),
        "win_rate": round(sum(v > 0 for v in vals) / n, 4),
        "fly_rate": round(sum(v > STOP_RULE_FLY_PCT for v in vals) / n, 4),
        "avoid_rate": round(sum(v < STOP_RULE_AVOID_PCT for v in vals) / n, 4),
    }


def stop_rule_baseline_from_samples(samples) -> dict:
    """trail_8 回测里止损后 T+10 样本 → 基准 (保留样本供评估时 bootstrap)."""
    vals = _finite_floats(samples)
    base = stop_rule_outcome_stats(vals)
    base["samples"] = [round(v, 4) for v in vals]
    base["definition"] = (f"卖飞=T+10收盘>卖出价{STOP_RULE_FLY_PCT:+g}%; "
                          f"避损=T+10收盘<卖出价{STOP_RULE_AVOID_PCT:+g}%")
    return base


def stop_rule_fly_rate_band(baseline_samples, n: int) -> Optional[tuple]:
    """基准样本按实盘 n 做固定种子 bootstrap, 返回卖飞率 (5%, 95%) 分位; 基准不足返回 None."""
    import random
    vals = _finite_floats(baseline_samples)
    if len(vals) < STOP_RULE_MIN_BASELINE_N or n <= 0:
        return None
    flags = [1.0 if v > STOP_RULE_FLY_PCT else 0.0 for v in vals]
    rng = random.Random(STOP_RULE_BOOT_SEED)
    rates = sorted(sum(rng.choice(flags) for _ in range(n)) / n for _ in range(STOP_RULE_BOOT_N))
    return _quantile(rates, STOP_RULE_BAND[0]), _quantile(rates, STOP_RULE_BAND[1])


def evaluate_stop_rule_scorecard(live_rows: list, baseline: Optional[dict]) -> dict:
    """实盘机械止损成绩单 (纯函数, 只读).

    live_rows 每项: {"t10_ret_pct": float, "anchor": str, "leveraged": bool, "dq_group": str}。
    status: insufficient_sample (n<20) | no_baseline | within_baseline | alert。
    """
    rows = [r for r in live_rows or [] if isinstance(r, dict)
            and _finite_floats([r.get("t10_ret_pct")])]
    live = stop_rule_outcome_stats([r["t10_ret_pct"] for r in rows])
    buckets: dict = {}
    for dim, keyfn in (("anchor", lambda r: str(r.get("anchor") or "unclassified")),
                       ("leveraged", lambda r: "杠杆ETF" if r.get("leveraged") else "非杠杆"),
                       ("data_quality", lambda r: str(r.get("dq_group") or "no_record"))):
        groups: dict = {}
        for r in rows:
            groups.setdefault(keyfn(r), []).append(r["t10_ret_pct"])
        buckets[dim] = {k: stop_rule_outcome_stats(v) for k, v in sorted(groups.items())}
    out = {"proposal": "EVO-20261221-1", "read_only": True, "live": live, "buckets": buckets,
           "baseline": {k: v for k, v in (baseline or {}).items() if k != "samples"} or None,
           "thresholds": {"fly_pct": STOP_RULE_FLY_PCT, "avoid_pct": STOP_RULE_AVOID_PCT,
                          "min_live_n": STOP_RULE_MIN_LIVE_N,
                          "median_gap_pp": STOP_RULE_MEDIAN_GAP_PP},
           "band": None, "alert": False, "investigation_task": None,
           "note": "只读监控; 结论只能决定『维持』或『立项查执行/数据』, 不得作为放宽止损的依据"}
    if live["n"] < STOP_RULE_MIN_LIVE_N:
        out["status"] = "insufficient_sample"
        out["summary"] = f"样本不足 (n={live['n']}<{STOP_RULE_MIN_LIVE_N})"
        return out
    band = stop_rule_fly_rate_band((baseline or {}).get("samples"), live["n"])
    base_median = (baseline or {}).get("median")
    if band is None or base_median is None:
        out["status"] = "no_baseline"
        out["summary"] = "缺少 trail_8 回测基准 (需先运行 _backtest_stop_distance)"
        return out
    out["band"] = {"p05": round(band[0], 4), "p95": round(band[1], 4)}
    gap = live["median"] - base_median
    out["median_gap_pp"] = round(gap, 4)
    over_fly = live["fly_rate"] > band[1]
    over_gap = gap > STOP_RULE_MEDIAN_GAP_PP
    if over_fly and over_gap:
        out["status"] = "alert"
        out["alert"] = True
        out["summary"] = (f"偏离回测: 卖飞率 {live['fly_rate']:.1%} > 95分位 {band[1]:.1%}, "
                          f"中位 T+10 高出基准 {gap:+.2f}pp")
        out["investigation_task"] = ("调查实盘止损成交偏离/锚点类型/标的结构/数据质量与回测的差异; "
                                     "不修改止损参数")
    else:
        out["status"] = "within_baseline"
        out["summary"] = (f"在回测范围内: 卖飞率 {live['fly_rate']:.1%} (95分位 {band[1]:.1%}), "
                          f"中位差 {gap:+.2f}pp")
    return out


def write_stop_rule_baseline(samples, *, extra_params: Optional[dict] = None) -> Path:
    """把 trail_8 止损后 T+10 样本写成 stop_rule_live_scorecard 的基准 (保留已有 live_followup)."""
    base = stop_rule_baseline_from_samples(samples)
    existing = read_verdict(STOP_RULE_SCORECARD_NAME) or {}
    p = write_verdict(
        STOP_RULE_SCORECARD_NAME, "inconclusive",
        conclusion=f"trail_8 回测止损后 T+10 基准 n={base['n']}, 卖飞率={base['fly_rate']}",
        metrics={"baseline": base},
        params=dict({"source": "_backtest_stop_distance trail_8", "monitor_only": True},
                    **(extra_params or {})),
        next_review_days=30, should_integrate=False,
        recommendation="只读监控; 不改止损参数")
    if existing.get("live_followup"):
        update_live_followup(STOP_RULE_SCORECARD_NAME, existing["live_followup"])
    return p


def read_stop_rule_baseline() -> Optional[dict]:
    v = read_verdict(STOP_RULE_SCORECARD_NAME)
    base = ((v or {}).get("metrics") or {}).get("baseline")
    return base if isinstance(base, dict) else None
