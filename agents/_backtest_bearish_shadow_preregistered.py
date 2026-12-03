"""
_backtest_bearish_shadow_preregistered.py
─────────────────────────────────────────
EVO-20261130-1: 把 EVO-20261125-1 (止损前 T-10..T-0 shadow bearish 覆盖研究) 的候选信号
做成 **预注册 OOS** 检验, 决定是否有资格成为 live 主动卖出信号.

纪律 (feedback_data_snooping / feedback_oos_required):
  · 候选只能从 EVO-20261125-1 研究产物里按事先写死的规则挑 (coverage ≥ 50%,
    T+5 方向稳定且为下跌, 最多 2 个); 研究产物缺失 → 候选为空, 不得手工补候选.
  · 训练期 / 样本外 / PASS 阈值全部写死在 PREREG, 其 sha256 随 verdict 落盘;
    改任何一个字段都会变成新协议, 旧 verdict 不再被 live_sell_signals 认可.
  · 一旦 OOS 被读取 (oos_consumed=True), 同一 verdict 不允许重跑覆盖;
    未通过 → verdict=failed, 永不上线, 本批 OOS 数据作废.
  · 只有候选和历史重放器都齐备时才读取 OOS; 否则 verdict=inconclusive 且 OOS 未消耗.

本模块只产出 backtest verdict, 不下单:
  · decision_agent / paper_trader 不 import 本模块 (验证通过前不读取、不触发);
  · should_integrate 永远写 False — 即使 PASS, 接入 live 仍需用户在对话里明确同意.

用法:
    python _backtest_bearish_shadow_preregistered.py     # 评估并落 backtest_verdicts
"""
from __future__ import annotations

import math
import os
import sys
from datetime import date, timedelta
from typing import Callable, Optional

os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

import backtest_verdicts as bv
from research_validation import _wilson_lower, oversold_digest

PROPOSAL = "EVO-20261130-1"
SOURCE_RESEARCH = "EVO-20261125-1"
VERDICT_NAME = "bearish_shadow_preregistered"
# EVO-20261125-1 研究产物的 verdict 名 (契约见 select_candidates). 当前仓库未落盘 →
# 候选为空. 研究产物必须由研究本身产出, 本模块不推断、不补造.
RESEARCH_VERDICT_NAME = "shadow_signal_coverage_evo_20261125_1"

# ── 预注册协议 (开发前写死; 改动任何字段 = 新协议) ──────────────────────────
PREREG: dict = {
    "proposal": PROPOSAL,
    "source_research": SOURCE_RESEARCH,
    "candidate_selection": {
        "min_coverage": 0.50,             # 止损事件 T-N 内出现比例
        "require_t5_sign_stable": True,   # 研究里 T+5 方向符号稳定
        "required_t5_sign": "down",       # 只收 bearish; 研究显示稳定上涨的不得翻符号收录
        "max_candidates": 2,
        "order": "coverage 降序, 同值按 name 升序",
    },
    "event": "候选信号在标的上触发日 T 收盘 → T+5 交易日收盘的原始收益 (%)",
    "horizon_days": 5,
    "dedup": "同标的 7 个日历日内重复触发只保留首个 (样本不重叠)",
    "label_boundary": "T+5 标签日期必须落在所属研究期内, 越界事件剔除",
    "train": ["2024-01-01", "2025-12-31"],
    "oos": ["2026-01-01", "2026-06-30"],
    "baseline": "同期 universe 每个 (标的, 交易日) 的 T+5 下跌比例",
    "pass": {
        "min_total_n": 30,
        "min_down_hit_rate": 0.55,             # 双期都要 >
        "max_oos_hit_drop_pp": 5.0,            # 样本外命中率 ≥ 训练期 - 5pp
        "avg_ret_negative": True,              # 双期 avg T+5 < 0
        "min_oos_avg_magnitude_ratio": 0.5,    # |样本外 avg| ≥ 50% × |训练期 avg|
        "direction_sign_consistent": True,     # 双期 avg 符号一致
        "train_baseline_wilson_z": 1.645,      # 训练期命中率 Wilson 下界 > baseline
        "max_oos_baseline_shortfall_sigma": 1.0,  # 样本外 (命中率 - baseline) ≥ -1σ
    },
    "live_gate": "PASS 且 EVO-20261125-1 live tracker (若有) 未显示明显衰减",
    "on_fail": "verdict=failed, 永不上线, 本批 OOS 作废",
}

DEDUP_CALENDAR_DAYS = 7


def prereg_sha256() -> str:
    return oversold_digest(PREREG)


# ── 候选挑选 ────────────────────────────────────────────────────────────────
def select_candidates(research: Optional[dict]) -> list[str]:
    """按 PREREG 规则从 EVO-20261125-1 研究产物挑候选. 产物缺失/格式不对 → [].

    产物契约: research["metrics"]["candidates"] = [
        {"name": str, "coverage": 0~1, "t5_sign_stable": bool, "t5_sign": "down"|"up"}, ...]
    """
    if not isinstance(research, dict):
        return []
    rows = (research.get("metrics") or {}).get("candidates")
    if not isinstance(rows, list):
        return []
    rule = PREREG["candidate_selection"]
    eligible = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        cov = row.get("coverage")
        if not isinstance(name, str) or not name:
            continue
        if isinstance(cov, bool) or not isinstance(cov, (int, float)) or not math.isfinite(cov):
            continue
        if cov < rule["min_coverage"]:
            continue
        if rule["require_t5_sign_stable"] and row.get("t5_sign_stable") is not True:
            continue
        if row.get("t5_sign") != rule["required_t5_sign"]:
            continue
        eligible.append((float(cov), name))
    eligible.sort(key=lambda x: (-x[0], x[1]))
    out: list[str] = []
    for _, name in eligible:
        if name not in out:
            out.append(name)
    return out[: rule["max_candidates"]]


# ── 样本整理 ────────────────────────────────────────────────────────────────
def _in_period(ev: dict, bounds: list[str]) -> bool:
    """事件日期与 T+5 标签日期都必须落在研究期内 (防止读到期外标签)."""
    try:
        d = date.fromisoformat(str(ev["date"]))
        lab = date.fromisoformat(str(ev["label_date"]))
        ret = float(ev["ret_t5_pct"])
    except (KeyError, TypeError, ValueError):
        return False
    if not math.isfinite(ret):
        return False
    lo, hi = date.fromisoformat(bounds[0]), date.fromisoformat(bounds[1])
    return lo <= d <= hi and lab <= hi and lab > d


def period_events(events: list[dict], bounds: list[str], *, dedup: bool = True) -> list[dict]:
    """筛出属于研究期的事件; dedup=True 时同标的 7 日历日内只留首个."""
    kept = sorted((e for e in events if _in_period(e, bounds)),
                  key=lambda e: (str(e.get("ticker", "")), str(e["date"])))
    if not dedup:
        return kept
    out, last = [], {}
    for e in kept:
        tk = str(e.get("ticker", ""))
        d = date.fromisoformat(str(e["date"]))
        prev = last.get(tk)
        if prev is not None and (d - prev).days < DEDUP_CALENDAR_DAYS:
            continue
        last[tk] = d
        out.append(e)
    return out


def period_stats(events: list[dict]) -> dict:
    n = len(events)
    if n == 0:
        return {"n": 0, "down_hits": 0, "down_hit_rate": None, "avg_ret_t5_pct": None}
    rets = [float(e["ret_t5_pct"]) for e in events]
    hits = sum(1 for r in rets if r < 0)
    return {"n": n, "down_hits": hits, "down_hit_rate": hits / n,
            "avg_ret_t5_pct": sum(rets) / n}


def t5_events_from_closes(ticker: str, dates: list[str], closes: list[float],
                          horizon: int = 5) -> list[dict]:
    """把日收盘序列转成 universe baseline 事件 (每个交易日一个 T+horizon 样本)."""
    out = []
    for i in range(len(closes) - horizon):
        c0, c1 = float(closes[i]), float(closes[i + horizon])
        if not (math.isfinite(c0) and math.isfinite(c1)) or c0 <= 0:
            continue
        out.append({"ticker": ticker, "date": dates[i], "label_date": dates[i + horizon],
                    "ret_t5_pct": (c1 / c0 - 1) * 100})
    return out


# ── PASS 判据 ───────────────────────────────────────────────────────────────
def evaluate_candidate(events: list[dict], baseline_events: list[dict]) -> dict:
    """对单个候选执行全部预注册判据; 所有 check 同时为 True 才 passed."""
    cfg = PREREG["pass"]
    train = period_stats(period_events(events, PREREG["train"]))
    oos = period_stats(period_events(events, PREREG["oos"]))
    base_tr = period_stats(period_events(baseline_events, PREREG["train"], dedup=False))
    base_oos = period_stats(period_events(baseline_events, PREREG["oos"], dedup=False))

    have = all(s["n"] > 0 for s in (train, oos, base_tr, base_oos))
    checks: dict[str, bool] = {"min_total_n": train["n"] + oos["n"] >= cfg["min_total_n"]}
    detail: dict = {}
    if have:
        thr = cfg["min_down_hit_rate"]
        checks["train_hit_rate"] = train["down_hit_rate"] > thr
        checks["oos_hit_rate"] = oos["down_hit_rate"] > thr
        checks["oos_hit_not_degraded"] = (
            oos["down_hit_rate"] >= train["down_hit_rate"] - cfg["max_oos_hit_drop_pp"] / 100)
        checks["avg_ret_negative"] = (train["avg_ret_t5_pct"] < 0 and oos["avg_ret_t5_pct"] < 0)
        checks["oos_avg_magnitude"] = (
            abs(oos["avg_ret_t5_pct"])
            >= cfg["min_oos_avg_magnitude_ratio"] * abs(train["avg_ret_t5_pct"]))
        s_tr = math.copysign(1, train["avg_ret_t5_pct"]) if train["avg_ret_t5_pct"] else 0
        s_oos = math.copysign(1, oos["avg_ret_t5_pct"]) if oos["avg_ret_t5_pct"] else 0
        checks["direction_sign_consistent"] = s_tr != 0 and s_tr == s_oos
        lower = _wilson_lower(train["down_hits"], train["n"], cfg["train_baseline_wilson_z"])
        checks["train_beats_baseline"] = lower > base_tr["down_hit_rate"]
        p0 = base_oos["down_hit_rate"]
        sigma = math.sqrt(p0 * (1 - p0) / oos["n"])
        excess = oos["down_hit_rate"] - p0
        checks["oos_vs_baseline_within_1sigma"] = (
            excess >= -cfg["max_oos_baseline_shortfall_sigma"] * sigma)
        detail = {"train_wilson_lower": round(lower, 4),
                  "oos_excess_vs_baseline": round(excess, 4),
                  "oos_baseline_sigma": round(sigma, 4)}
    else:
        checks["periods_and_baseline_nonempty"] = False
    return {"passed": all(checks.values()), "checks": checks,
            "failed": [k for k, ok in checks.items() if not ok],
            "train": train, "oos": oos,
            "baseline_train": base_tr, "baseline_oos": base_oos, **detail}


def evaluate_preregistered(candidates: list[str],
                           events_by_candidate: dict[str, list[dict]],
                           baseline_events: Optional[list[dict]],
                           *, live_tracker: Optional[dict] = None) -> dict:
    """完整评估. 候选为空或重放材料不全时不读取 OOS (oos_consumed=False)."""
    base = {"proposal": PROPOSAL, "prereg_sha256": prereg_sha256(),
            "candidates": list(candidates), "results": {},
            "passed_candidates": [], "live_eligible": [],
            "oos_consumed": False, "oos_voided": False, "trading_authorized": False}
    if not candidates:
        return {**base, "status": "no_eligible_candidates", "verdict": "inconclusive",
                "reason": f"{SOURCE_RESEARCH} 研究产物缺失或无候选满足 coverage≥50% 且 T+5 稳定下跌"}
    missing = [c for c in candidates if c not in events_by_candidate]
    if missing or baseline_events is None:
        return {**base, "status": "replay_unavailable", "verdict": "inconclusive",
                "reason": f"缺少历史重放材料: {missing or ['universe_baseline']}; OOS 未读取"}

    results = {c: evaluate_candidate(events_by_candidate[c], baseline_events)
               for c in candidates}
    passed = [c for c in candidates if results[c]["passed"]]
    out = {**base, "results": results, "passed_candidates": passed, "oos_consumed": True}
    if not passed:
        return {**out, "status": "failed", "verdict": "failed", "oos_voided": True,
                "reason": "全部候选未通过预注册判据; 永不上线, 本批 OOS 作废"}
    decayed = isinstance(live_tracker, dict) and live_tracker.get("decayed") is True
    if decayed:
        return {**out, "status": "pass_but_live_decayed", "verdict": "pass",
                "reason": f"{SOURCE_RESEARCH} live tracker 显示明显衰减, 暂不进 live"}
    return {**out, "status": "pass", "verdict": "pass", "live_eligible": passed,
            "reason": "通过预注册判据; 接入下单路径仍需用户在对话里明确同意"}


# ── 落盘 / 读取 ─────────────────────────────────────────────────────────────
def _already_consumed(existing: Optional[dict]) -> bool:
    return bool(isinstance(existing, dict)
                and ((existing.get("params") or {}).get("oos_consumed") is True
                     or existing.get("verdict") == "failed"))


def write_result(result: dict) -> dict:
    """落 backtest_verdicts. 已消耗过 OOS 的旧 verdict 不允许被覆盖 (防反复挖掘)."""
    existing = bv.read_verdict(VERDICT_NAME)
    if _already_consumed(existing):
        return {"written": False, "reason": "OOS 已在先前评估中消耗, 拒绝覆盖", "existing": existing}
    bv.write_verdict(
        VERDICT_NAME, result["verdict"],
        conclusion=f"{PROPOSAL} [{result['status']}] {result.get('reason', '')}",
        metrics={"candidates": result["candidates"],
                 "passed_candidates": result["passed_candidates"],
                 "live_eligible": result["live_eligible"],
                 "results": result["results"]},
        params={"proposal": PROPOSAL, "source_research": SOURCE_RESEARCH,
                "prereg": PREREG, "prereg_sha256": result["prereg_sha256"],
                "status": result["status"],
                "oos_consumed": result["oos_consumed"],
                "oos_voided": result["oos_voided"]},
        next_review_days=30,
        should_integrate=False,   # 接入 live 必须用户对话同意, 本模块永不自动集成
        recommendation=("不上线: 无合格候选或未通过" if not result["live_eligible"]
                        else "候选通过预注册 OOS; 接入 decision_agent 需用户明确同意"),
    )
    return {"written": True}


def live_sell_signals() -> list[str]:
    """已通过预注册 OOS 的 sell signal 名单; 任何不满足 → []. (当前无模块消费)"""
    v = bv.read_verdict(VERDICT_NAME)
    if not isinstance(v, dict) or v.get("verdict") != "pass":
        return []
    params = v.get("params") or {}
    if params.get("prereg_sha256") != prereg_sha256() or params.get("oos_voided"):
        return []
    names = (v.get("metrics") or {}).get("live_eligible") or []
    return [n for n in names if isinstance(n, str)]


# ── 历史重放器注册表 ────────────────────────────────────────────────────────
# 候选名 → 无参函数, 返回 [{ticker,date,label_date,ret_t5_pct}]. 必须按研究里定义的
# 触发规则实现并经 code review 后登记; 当前无合格候选, 故为空.
REPLAYERS: dict[str, Callable[[], list[dict]]] = {}


def load_universe_baseline() -> list[dict]:
    """universe baseline: TRADE_ELIGIBLE_TICKERS 日线 T+5 样本 (仅在候选和重放器齐备时调用)."""
    import yfinance as yf
    from config import TRADE_ELIGIBLE_TICKERS
    end = (date.fromisoformat(PREREG["oos"][1]) + timedelta(days=15)).isoformat()
    out: list[dict] = []
    for tk in TRADE_ELIGIBLE_TICKERS:
        bare = tk.replace("US.", "")
        try:
            hist = yf.Ticker(bare).history(start=PREREG["train"][0], end=end,
                                           interval="1d", auto_adjust=True)
        except Exception:
            continue
        if hist is None or hist.empty:
            continue
        dates = [d.strftime("%Y-%m-%d") for d in hist.index]
        out.extend(t5_events_from_closes(bare, dates, [float(x) for x in hist["Close"]]))
    return out


def run(*, live_tracker: Optional[dict] = None) -> dict:
    candidates = select_candidates(bv.read_verdict(RESEARCH_VERDICT_NAME))
    existing = bv.read_verdict(VERDICT_NAME)
    if _already_consumed(existing):
        return {"status": "already_consumed", "verdict": existing.get("verdict"),
                "written": False, "live_eligible": live_sell_signals()}
    ready = bool(candidates) and all(c in REPLAYERS for c in candidates)
    events = {c: REPLAYERS[c]() for c in candidates if c in REPLAYERS} if ready else {}
    baseline = load_universe_baseline() if ready else None
    result = evaluate_preregistered(candidates, events, baseline, live_tracker=live_tracker)
    result.update(write_result(result))
    return result


def main() -> int:
    r = run()
    print("=" * 80)
    print(f"  {PROPOSAL} bearish shadow 预注册 OOS  prereg={prereg_sha256()[:12]}")
    print("=" * 80)
    print(f"  候选: {r.get('candidates') or '(无)'}")
    print(f"  状态: {r['status']}  verdict={r.get('verdict')}  写盘={r.get('written')}")
    if r.get("reason"):
        print(f"  说明: {r['reason']}")
    print(f"  live 名单: {r.get('live_eligible') or '[] (不进 live)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
