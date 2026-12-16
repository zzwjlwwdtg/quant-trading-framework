"""EVO-20261118-1：双 AI Gate 联合状态的研究辅助函数。

这里只分类历史证据，不调用交易代码，也不改变下单行为。
每个 Gate 必须提供当时的 action、confidence 和适用的 confidence_min；
缺失或非法数据标为 UNKNOWN，不推断为明确赞成或反对。
"""
import math


明确买入 = frozenset(("BUY", "STRONG_BUY"))
明确反对 = frozenset(("HOLD", "SELL", "WATCH_BUY"))


def gate_state(action, confidence, confidence_min):
    """返回 BUY、STRONG_BUY、HOLD、SELL、WATCH_BUY、LOW_CONF 或 UNKNOWN。"""
    if not isinstance(action, str):
        return "UNKNOWN"
    action = action.strip().upper()
    if action not in 明确买入 | 明确反对:
        return "UNKNOWN"
    if isinstance(confidence, bool) or isinstance(confidence_min, bool):
        return "UNKNOWN"
    try:
        confidence = float(confidence)
        confidence_min = float(confidence_min)
    except (TypeError, ValueError, OverflowError):
        return "UNKNOWN"
    if (not math.isfinite(confidence) or not math.isfinite(confidence_min)
            or confidence < 0 or confidence_min <= 0):
        return "UNKNOWN"
    if confidence < confidence_min:
        return "LOW_CONF"
    return action


def joint_state(claude, codex):
    """返回联合分桶及候选门的影子判定；证据不足时判定为 None。

    输入分别为含 action、confidence、confidence_min 的字典。此函数不将
    APPROVE、服务故障或规则引擎动作擅自解释成另一个 Gate 的买入意见。
    """
    def classify(gate):
        if not isinstance(gate, dict):
            return "UNKNOWN"
        return gate_state(
            gate.get("action"), gate.get("confidence"), gate.get("confidence_min")
        )

    left, right = classify(claude), classify(codex)
    bucket = f"{left}/{right}"
    if "UNKNOWN" in (left, right):
        return {"bucket": bucket, "would_block": None}
    opposing = 明确反对 | {"LOW_CONF"}
    would_block = (
        (left in opposing and right not in 明确买入)
        or (right in opposing and left not in 明确买入)
    )
    return {"bucket": bucket, "would_block": would_block}


# ════════════════════════════════════════════════════════════════════════════
# EVO-20261216-2：预注册假设 H_trend_contradiction（第一阶段，只做研究）
#
# 假设：满足现有试探仓条件（止损有效、stop_distance≤18%、chase<2）的 BUY 中，
# 日线 trend=="down" 且 ma_stack=="bear" 的 A 组，10 日内表现显著差于其余 B 组，
# 删掉 A 组不会减少组合总收益。
#
# 本节只做离线分类与统计，不 import claude_gate，不改变任何下单行为。
# 第二阶段（_sim_active_probe 拦截 + 默认关闭的配置开关）必须等本检验两期
# 都通过、且系统所有者在对话里明确同意后才实施。
#
# 判定线开发前写死，检验期间不得修改；不通过时不得改用 ADX 阈值、其他均线
# 组合或反转符号在同一数据上重试（一份数据只验一个假设）。
# ════════════════════════════════════════════════════════════════════════════
import statistics

H_TREND_CONTRADICTION_ID = "H_trend_contradiction"

# ── 预注册常量（写死，检验期间不得修改）──────────────────────────────────
H_TC_PERIODS = {
    "train": ("2018-01-01", "2022-12-31"),
    "oos":   ("2023-01-01", "2026-11-30"),
}
H_TC_MAX_STOP_DISTANCE = 0.18      # 与 _sim_active_probe 现行上限一致
H_TC_MAX_CHASE_SIGNALS = 2         # chase 信号数 ≥2 时现有逻辑已拦截
H_TC_TRAIL_PCT = 0.08              # 现行 trail_8
H_TC_TIME_EXIT_DAYS = 10           # 10 个交易日时间退出
H_TC_MIN_A_N = 30                  # ① A 组 N≥30
H_TC_MIN_STOP_RATE_GAP = 0.05      # ③ A 组止损率比 B 组高至少 5 个百分点
# 触发本假设的个例本身不计入样本
H_TC_EXCLUDED_SAMPLES = frozenset({("USO", "2026-12-15")})


def is_trend_contradiction(market):
    """返回 True（A 组）/ False（B 组）/ None（字段缺失或非法）。

    只认 trend=="down" 且 ma_stack=="bear" 两个离散字段同时成立，不使用 ADX
    等连续阈值。任一字段缺失时返回 None：第二阶段对应“维持现有行为，不拦截”，
    不把数据缺陷当成趋势矛盾。
    """
    if not isinstance(market, dict):
        return None
    trend = market.get("trend")
    stack = market.get("ma_stack")
    if not isinstance(trend, str) or not isinstance(stack, str):
        return None
    trend = trend.strip().lower()
    stack = stack.strip().lower()
    if not trend or not stack:
        return None
    return trend == "down" and stack == "bear"


def probe_eligible(price, stop_ref, chase_count):
    """复刻 _sim_active_probe 现有入场条件（不含新条件），返回 bool。

    止损必须有效且低于现价；stop_distance≤18%；chase 信号数 <2。
    """
    if isinstance(price, bool) or isinstance(stop_ref, bool):
        return False
    try:
        price = float(price or 0)
        stop_ref = float(stop_ref or 0)
        chase_count = int(chase_count)
    except (TypeError, ValueError, OverflowError):
        return False
    if not (math.isfinite(price) and math.isfinite(stop_ref)):
        return False
    if price <= 0 or stop_ref <= 0 or stop_ref >= price:
        return False
    if (price - stop_ref) / price > H_TC_MAX_STOP_DISTANCE:
        return False
    return chase_count < H_TC_MAX_CHASE_SIGNALS


def simulate_trail_exit(entry_price, closes,
                        trail_pct=H_TC_TRAIL_PCT,
                        max_days=H_TC_TIME_EXIT_DAYS):
    """统一退出：trail_8 + 10 个交易日时间退出。

    entry_price 为次日开盘成交价；closes 为入场日起（含入场日）的逐日收盘价。
    与 backtest_engine 的简化假设一致：止损按当日收盘价近似成交。
    返回 {"ret_pct", "stopped", "hold_days"}；数据不足 1 天时返回 None。
    """
    try:
        entry = float(entry_price)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(entry) or entry <= 0:
        return None
    window = []
    for c in list(closes or [])[:max_days]:
        try:
            c = float(c)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(c) or c <= 0:
            return None
        window.append(c)
    if not window:
        return None
    peak = entry
    for i, c in enumerate(window, start=1):
        peak = max(peak, c)
        if c <= peak * (1 - trail_pct):
            return {"ret_pct": (c - entry) / entry * 100, "stopped": True,
                    "hold_days": i}
    last = window[-1]
    return {"ret_pct": (last - entry) / entry * 100, "stopped": False,
            "hold_days": len(window)}


def period_of(date_str):
    """按预注册切分返回 'train' / 'oos' / None（区间外）。"""
    if not isinstance(date_str, str) or len(date_str) < 10:
        return None
    d = date_str[:10]
    for name, (start, end) in H_TC_PERIODS.items():
        if start <= d <= end:
            return name
    return None


def _group_stats(rows):
    rets = [r["ret_pct"] for r in rows]
    n = len(rets)
    if n == 0:
        return {"n": 0, "avg_ret_pct": None, "median_ret_pct": None,
                "stop_rate": None, "total_pnl_pct": 0.0}
    return {
        "n": n,
        "avg_ret_pct": round(sum(rets) / n, 4),
        "median_ret_pct": round(statistics.median(rets), 4),
        "stop_rate": round(sum(1 for r in rows if r["stopped"]) / n, 4),
        "total_pnl_pct": round(sum(rets), 4),
    }


def _period_checks(a, b):
    """对单期 A/B 统计逐条套用预注册判定线 ①-④。"""
    ok_n = a["n"] >= H_TC_MIN_A_N
    have = a["n"] > 0 and b["n"] > 0
    ok_ret = bool(have
                  and a["avg_ret_pct"] < b["avg_ret_pct"]
                  and a["median_ret_pct"] < b["median_ret_pct"])
    ok_stop = bool(have and (a["stop_rate"] - b["stop_rate"]
                             >= H_TC_MIN_STOP_RATE_GAP - 1e-12))
    ok_pnl = bool(a["n"] > 0 and a["total_pnl_pct"] < 0)
    return {
        "a_n_ge_30": ok_n,
        "a_avg_and_median_below_b": ok_ret,
        "a_stop_rate_gap_ge_5pp": ok_stop,
        "a_total_pnl_negative": ok_pnl,
    }


def evaluate_h_trend_contradiction(samples):
    """按预注册方案判定 H_trend_contradiction。

    samples 每项需含 ticker、date(YYYY-MM-DD)、market(含 trend/ma_stack)、
    price、stop_ref、chase_count、ret_pct、stopped。
    不满足试探仓条件、区间外、字段缺失、或属于排除个例的样本不计入。
    两期都满足全部 4 条才 PASS；任一条不满足即 FAIL。
    """
    buckets = {p: {"A": [], "B": []} for p in H_TC_PERIODS}
    skipped = {"not_probe_eligible": 0, "out_of_period": 0,
               "missing_trend_fields": 0, "excluded_case": 0,
               "missing_outcome": 0}
    for s in samples or []:
        if not isinstance(s, dict):
            skipped["missing_outcome"] += 1
            continue
        ticker = str(s.get("ticker") or "").replace("US.", "").upper()
        date = str(s.get("date") or "")[:10]
        if (ticker, date) in H_TC_EXCLUDED_SAMPLES:
            skipped["excluded_case"] += 1
            continue
        period = period_of(date)
        if period is None:
            skipped["out_of_period"] += 1
            continue
        if not probe_eligible(s.get("price"), s.get("stop_ref"),
                              s.get("chase_count", 0)):
            skipped["not_probe_eligible"] += 1
            continue
        flag = is_trend_contradiction(s.get("market"))
        if flag is None:
            skipped["missing_trend_fields"] += 1
            continue
        try:
            ret = float(s.get("ret_pct"))
        except (TypeError, ValueError):
            skipped["missing_outcome"] += 1
            continue
        if not math.isfinite(ret) or not isinstance(s.get("stopped"), bool):
            skipped["missing_outcome"] += 1
            continue
        buckets[period]["A" if flag else "B"].append(
            {"ret_pct": ret, "stopped": s["stopped"]})

    periods = {}
    all_pass = True
    for p, groups in buckets.items():
        a, b = _group_stats(groups["A"]), _group_stats(groups["B"])
        checks = _period_checks(a, b)
        passed = all(checks.values())
        all_pass = all_pass and passed
        periods[p] = {"A": a, "B": b, "checks": checks, "pass": passed}
    return {
        "hypothesis": H_TREND_CONTRADICTION_ID,
        "verdict": "PASS" if all_pass else "FAIL",
        "periods": periods,
        "skipped": skipped,
        "preregistered": {
            "periods": {k: list(v) for k, v in H_TC_PERIODS.items()},
            "max_stop_distance": H_TC_MAX_STOP_DISTANCE,
            "max_chase_signals_exclusive": H_TC_MAX_CHASE_SIGNALS,
            "exit": f"trail_{int(H_TC_TRAIL_PCT * 100)} + "
                    f"{H_TC_TIME_EXIT_DAYS}d time exit",
            "min_a_n": H_TC_MIN_A_N,
            "min_stop_rate_gap": H_TC_MIN_STOP_RATE_GAP,
            "excluded": sorted(f"{t}@{d}" for t, d in H_TC_EXCLUDED_SAMPLES),
        },
        "note": "第一阶段只读研究；PASS 也不自动上线，须系统所有者明确同意。",
    }


def collect_h_trend_contradiction_samples(tickers=None):
    """用 backtest_engine 回放 2018-01 至 2026-11 的日线 BUY，生成样本。

    只在手动研究时调用（需要网络拉 yfinance）；单元测试不走这里。
    信号按收盘计算、次日开盘成交，退出用 simulate_trail_exit。
    """
    from datetime import date as _date

    import backtest_engine as be
    from decision_agent import get_decision
    from decision_context import from_snapshot
    from trading_contracts import BUY_ACTIONS, extended_chase_signals

    tickers = tickers or be.TICKERS
    start = H_TC_PERIODS["train"][0]
    end = H_TC_PERIODS["oos"][1]
    days = (_date.today() - _date.fromisoformat(start)).days + 30
    fake_events = {"breaking_news": False, "days_to_event": 99,
                   "risk_level": "moderate", "gold_bias": "neutral",
                   "trump_signal": {"fallback": True}}
    fake_macro = {"vix": 18, "fg_score": 55, "t10y2y": 0.4}
    samples = []
    for tk in tickers:
        df = be.add_indicators(be.load_history(
            tk, days=days, warmup_days=be.WARMUP_CALENDAR_DAYS))
        if df is None or df.empty:
            continue
        df = df.dropna(subset=["rsi_14", "ma20", "ma50", "bb_pct",
                               "cci_20", "vol_ratio"])
        full = "US." + tk
        for i in range(len(df) - 1):
            date_str = df.index[i].strftime("%Y-%m-%d")
            if not (start <= date_str <= end):
                continue
            row = df.iloc[i]
            try:
                mkt = be.build_mkt(full, row)
                ctx = from_snapshot(
                    as_of=row.name.to_pydatetime(), market=mkt,
                    events=fake_events, macro=fake_macro,
                    thesis_snapshot={}, board_regime="bull_trending")
                d = get_decision(mkt, fake_events, fake_macro,
                                 board_regime="bull_trending", context=ctx)
            except Exception:
                continue
            if (d or {}).get("action") not in BUY_ACTIONS:
                continue
            entry = float(df.iloc[i + 1]["open"])
            closes = [float(x) for x in
                      df.iloc[i + 1:i + 1 + H_TC_TIME_EXIT_DAYS]["close"]]
            out = simulate_trail_exit(entry, closes)
            if out is None:
                continue
            samples.append({
                "ticker": tk, "date": date_str,
                "market": {"trend": mkt.get("trend"),
                           "ma_stack": mkt.get("ma_stack")},
                "price": mkt.get("price"), "stop_ref": d.get("stop_ref"),
                "chase_count": len(extended_chase_signals(mkt)),
                "ret_pct": out["ret_pct"], "stopped": out["stopped"],
            })
    return samples


if __name__ == "__main__":
    # 手动研究入口：结论写入 signals/backtest_verdicts/，不触碰交易路径。
    import json as _json
    import os as _os

    from atomic_io import atomic_write_json
    from config import SIGNALS_DIR

    _result = evaluate_h_trend_contradiction(collect_h_trend_contradiction_samples())
    atomic_write_json(
        _os.path.join(SIGNALS_DIR, "backtest_verdicts",
                      "h_trend_contradiction_probe_gate.json"),
        _result,
    )
    print(_json.dumps(_result, ensure_ascii=False, indent=2))
