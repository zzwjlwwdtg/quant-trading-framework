"""EVO-20261104-1：止损距离研究用纯函数，不接入交易路径。

方案须在查看样本及结果前完成登记并冻结；本文件本身不构成预注册证明。
输入须由独立的数据准备过程提供，并保留原始数据、提取方法及内容哈希。
"""
from datetime import date
from math import isfinite
from statistics import median

TRAIN_START = date(2024, 1, 1)
TRAIN_END = date(2026, 5, 31)
OOS_START = date(2026, 6, 1)
OOS_END = date(2026, 10, 31)
CANDIDATES = (0.01, 0.015, 0.02)
MIN_SAMPLES = 30


def _sample(row, start, end):
    """校验一笔已完整平仓的历史买入；距离和收益均使用小数比例。"""
    if not isinstance(row, dict):
        raise ValueError("样本必须是字典")
    try:
        sample_id = row["sample_id"]
        entry_date = date.fromisoformat(row["entry_date"])
        exit_date = date.fromisoformat(row["exit_date"])
        entry = float(row["entry_price"])
        stop = float(row["stop_line"])
        pnl = float(row["pnl_pct"])
        exit_reason = row["exit_reason"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("样本字段缺失或格式错误") from exc
    if not isinstance(sample_id, str) or not sample_id.strip():
        raise ValueError("样本必须有非空唯一标识")
    if not start <= entry_date <= end or exit_date < entry_date:
        raise ValueError("样本日期不符合研究区间")
    if not all(isfinite(x) for x in (entry, stop, pnl)) or entry <= 0 or stop <= 0:
        raise ValueError("价格及收益必须是有限数，价格必须为正")
    if exit_reason not in ("stop", "signal_sell"):
        raise ValueError("退出原因必须是实际止损或信号卖出")
    return {
        "sample_id": sample_id,
        "distance": (entry - stop) / entry,
        "pnl_pct": pnl,
    }


def _prepare(rows, start, end):
    samples = [_sample(row, start, end) for row in rows]
    ids = [row["sample_id"] for row in samples]
    if len(ids) != len(set(ids)):
        raise ValueError("样本标识重复")
    return samples


def _stats(samples, threshold):
    values = [row["pnl_pct"] for row in samples if row["distance"] < threshold]
    n = len(values)
    return {
        "n": n,
        "avg_pnl": sum(values) / n if n else None,
        "median_pnl": median(values) if n else None,
        "win_rate": sum(value > 0 for value in values) / n if n else None,
    }


def _passes(stats):
    return (
        stats["n"] >= MIN_SAMPLES
        and stats["avg_pnl"] < 0
        and stats["win_rate"] < 0.45
    )


def select_training(rows):
    """只用训练集选参：合格候选中平均收益最低；并列取较小阈值。

    结果必须连同训练数据哈希、代码版本和预注册记录一起独立冻结，
    然后才可查看 OOS。没有合格候选时停止，不进入 OOS 选参。
    """
    samples = _prepare(rows, TRAIN_START, TRAIN_END)
    results = {threshold: _stats(samples, threshold) for threshold in CANDIDATES}
    eligible = [threshold for threshold in CANDIDATES if _passes(results[threshold])]
    selected = min(eligible, key=lambda threshold: (results[threshold]["avg_pnl"], threshold)) if eligible else None
    return {"selected_threshold": selected, "training": results}


def evaluate_oos(rows, frozen_threshold):
    """只检验已冻结阈值；OOS 不比较候选、不重新选参。

    返回研究判定，不授权启用交易规则。调用方须另行核对冻结记录、
    数据来源与样本完整性，并将完整判定保存到 backtest_verdicts。
    """
    if frozen_threshold not in CANDIDATES:
        raise ValueError("必须提供训练阶段冻结的候选阈值")
    samples = _prepare(rows, OOS_START, OOS_END)
    stats = _stats(samples, frozen_threshold)
    return {
        "selected_threshold": frozen_threshold,
        "oos": stats,
        "oos_pass": _passes(stats),
        "trading_enabled": False,
    }


# ── EVO-20261206-1：止损事件时间聚集 + 共同因子归因 (组合层面, 只读描述统计) ──────
# 只做描述性统计, 不设判定线, 不改任何交易规则; 结果只供人看和 postmortem banner.
# 定义 (开发前写死, 不按结果调整):
#   · 聚类: 止损成交日映射到 SPY 交易日历; 按时间排序, 以簇内首笔为锚,
#     锚后 STOP_CLUSTER_WINDOW 个交易日内的止损并入同簇 (簇内任两笔相距 ≤2 个交易日).
#   · 归因窗口: 簇首日前 STOP_CLUSTER_WINDOW 个交易日 ~ 该笔止损日 (日 log 收益累加).
#   · 因子暴露: 窗口开始前 BETA_LOOKBACK 个交易日 OLS 估计 (不含窗口, 无前视);
#     因子 = SPY 日收益、QQQ-SPY 超额 (纳指 beta)、DXY 日变化、pca_sox 的 MKT/AI/CAPEX.
#   · 拆分: 共同因子 = Σ β·f; 残差 = 实际 - 共同因子 (截距归入残差).
#     共同因子解释度 = |共同| / (|共同| + |残差|); ≥ COMMON_DOMINANT_SHARE 记为"共同因子主导".
import json as _json
import math as _math
from bisect import bisect_left as _bisect_left
from datetime import datetime as _datetime, timedelta as _timedelta, timezone as _timezone
from pathlib import Path as _Path

STOP_CLUSTER_PROPOSAL = "EVO-20261206-1"
STOP_CLUSTER_WINDOW = 2          # ± 交易日
BETA_LOOKBACK = 60               # 暴露估计期 (交易日)
MIN_BETA_OBS = 40                # 估计期最少有效样本
COMMON_DOMINANT_SHARE = 0.5
COVERAGE_TARGET = 0.95
DXY_SYMBOL = "DX-Y.NYB"          # yfinance 的美元指数代码; closes 字典里统一用键 "DXY"
STOP_CLUSTER_REPORT = _Path(__file__).resolve().parent / "signals" / "postmortem" / "stop_cluster_attribution.json"

# (组名, 因子列, 是否必需). 必需组缺失 → 该笔无法归因; 可选组缺失 → 降级为 partial 并逐条记原因.
FACTOR_GROUPS = (
    ("spy_qqq_beta", ("SPY", "QQQ_EX"), True),
    ("dxy", ("DXY",), False),
    ("pca_sox", ("SOX_MKT", "SOX_AI", "SOX_CAPEX"), False),
)


def _to_et_date(ts):
    """ISO 时间戳 → 美东日期字符串; 无法解析返回 None."""
    if not ts:
        return None
    try:
        dt = _datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        et = dt.astimezone(ZoneInfo("America/New_York"))
    except Exception:   # Windows 无 tzdata 时用 EDT 固定偏移近似 (同 equity_curve)
        et = dt.astimezone(_timezone(_timedelta(hours=-4)))
    return et.date().isoformat()


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and _math.isfinite(x)


def _log_returns(series, days):
    """{日期: 收盘} → {交易日: 相对前一交易日的 log 收益}; 任一端缺失则该日缺失."""
    out = {}
    series = series or {}
    for prev, cur in zip(days, days[1:]):
        a, b = series.get(prev), series.get(cur)
        if _finite(a) and _finite(b) and a > 0 and b > 0:
            out[cur] = _math.log(b / a)
    return out


def _solve(a, b):
    """高斯消元 (部分主元); 奇异时抛 ValueError."""
    n = len(b)
    m = [list(row) + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            raise ValueError("因子矩阵奇异")
        m[col], m[piv] = m[piv], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                if f:
                    for c in range(col, n + 1):
                        m[r][c] -= f * m[col][c]
    return [m[i][n] / m[i][i] for i in range(n)]


def _ols(ys, xs):
    """y = α + Σβx; 返回 [α, β1, ...]."""
    rows = [[1.0] + list(x) for x in xs]
    k = len(rows[0])
    xtx = [[sum(r[i] * r[j] for r in rows) for j in range(k)] for i in range(k)]
    xty = [sum(r[i] * y for r, y in zip(rows, ys)) for i in range(k)]
    return _solve(xtx, xty)


def _factor_values(day, rets, sox_factors):
    """某交易日可得的因子值; 缺什么就不给什么, 由调用方按组判断."""
    out = {}
    spy, qqq = rets["SPY"].get(day), rets["QQQ"].get(day)
    if spy is not None and qqq is not None:
        out["SPY"], out["QQQ_EX"] = spy, qqq - spy
    if rets["DXY"].get(day) is not None:
        out["DXY"] = rets["DXY"][day]
    sox = (sox_factors or {}).get(day) or {}
    vals = [sox.get(k) for k in ("MKT", "AI", "CAPEX")]
    if all(_finite(v) for v in vals):
        out["SOX_MKT"], out["SOX_AI"], out["SOX_CAPEX"] = vals
    return out


def _unattributed(base, reason):
    return dict(base, status="unattributed", reason=reason, common_share=None,
                common_dominated=None, missing_factors=[])


def _attribute_stop(stop, i_stop, c0, days, stock_rets, fvals, window_days,
                    beta_lookback, min_obs):
    w0 = max(1, c0 - window_days)
    window = days[w0:i_stop + 1]
    base = {
        "order_id": stop["order_id"], "ticker": stop["ticker"],
        "date": stop["date"], "trade_date": days[i_stop],
        "amount": stop["amount"], "window": [window[0], window[-1]] if window else None,
    }
    if not window:
        return _unattributed(base, "止损日早于日 K 覆盖范围, 无前一交易日收盘")
    gaps = [d for d in window if d not in stock_rets]
    if gaps:
        return _unattributed(base, f"窗口内缺少 {stop['ticker']} 日 K: {', '.join(gaps)}")
    req_cols = FACTOR_GROUPS[0][1]
    gaps = [d for d in window if not all(c in fvals.get(d, {}) for c in req_cols)]
    if gaps:
        return _unattributed(base, f"窗口内缺少 SPY/QQQ 日 K: {', '.join(gaps)}")

    missing = []
    groups = []
    for name, cols, required in FACTOR_GROUPS:
        if required or all(all(c in fvals.get(d, {}) for c in cols) for d in window):
            groups.append((name, cols))
        else:
            missing.append({"group": name, "reason": "归因窗口内因子数据缺失"})

    est_days = days[max(1, w0 - beta_lookback):w0]

    def est_rows(gs):
        cols = [c for _, cs in gs for c in cs]
        ys, xs = [], []
        for d in est_days:
            fv = fvals.get(d, {})
            if d in stock_rets and all(c in fv for c in cols):
                ys.append(stock_rets[d])
                xs.append([fv[c] for c in cols])
        return cols, ys, xs

    cols, ys, xs = est_rows(groups)
    if len(ys) < min_obs and len(groups) > 1:
        for name, _ in groups[1:]:
            missing.append({"group": name, "reason": f"估计期因子有效样本不足 (<{min_obs})"})
        groups = groups[:1]
        cols, ys, xs = est_rows(groups)
    if len(ys) < min_obs:
        return _unattributed(base, f"估计期有效样本不足 ({len(ys)}<{min_obs}), 可能是上市/数据历史太短")
    try:
        coefs = _ols(ys, xs)
    except ValueError as exc:
        return _unattributed(base, str(exc))

    betas = dict(zip(cols, coefs[1:]))
    contrib = {c: sum(betas[c] * fvals[d][c] for d in window) for c in cols}
    actual = sum(stock_rets[d] for d in window)
    common = sum(contrib.values())
    residual = actual - common
    denom = abs(common) + abs(residual)
    share = abs(common) / denom if denom > 0 else None
    return dict(
        base,
        status="full" if len(groups) == len(FACTOR_GROUPS) else "partial",
        reason=None,
        model_groups=[g for g, _ in groups],
        missing_factors=missing,
        n_estimation=len(ys),
        alpha=round(coefs[0], 6),
        betas={c: round(b, 4) for c, b in betas.items()},
        actual_log_return=round(actual, 6),
        common_log_return=round(common, 6),
        residual_log_return=round(residual, 6),
        factor_contributions={c: round(v, 6) for c, v in contrib.items()},
        common_share=round(share, 4) if share is not None else None,
        common_dominated=(share >= COMMON_DOMINANT_SHARE) if share is not None else None,
    )


def _nav_before(nav_by_date, day):
    """簇首日之前最近一个交易日的 NAV (不用当天, 避免已被止损影响); 没有则 None."""
    prior = sorted(d for d, v in (nav_by_date or {}).items() if d < day and _finite(v) and v > 0)
    return (prior[-1], float(nav_by_date[prior[-1]])) if prior else (None, None)


def _mean(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 4) if values else None


def stop_cluster_attribution(stops, closes, sox_factors=None, nav_by_date=None, *,
                             window_days=STOP_CLUSTER_WINDOW, beta_lookback=BETA_LOOKBACK,
                             min_obs=MIN_BETA_OBS, source_issues=None):
    """EVO-20261206-1: 历史止损的时间聚类 + 共同因子/个股残差拆分 (只读, 纯函数).

    stops:       [{"order_id", "ticker", "date"(美东 YYYY-MM-DD), "amount"(名义金额 USD)}]
    closes:      {"SPY": {date: close}, "QQQ": {...}, "DXY": {...}, "<ticker>": {...}}
                 SPY 必需 (交易日历), QQQ 必需, DXY 可选.
    sox_factors: {date: {"MKT", "AI", "CAPEX"}} (pca_sox.compute_factors 的日因子), 可选.
    nav_by_date: {date: nav}, 可选; 缺失时 NAV 占比为 None 并说明.
    source_issues: 数据准备阶段已识别的问题 (如止损时间缺失), 原样并入未覆盖清单.
    不读写文件, 不访问网络, 不授权任何交易规则.
    """
    closes = closes or {}
    days = sorted(d for d, v in (closes.get("SPY") or {}).items() if _finite(v))
    idx = {d: i for i, d in enumerate(days)}
    rets = {k: _log_returns(closes.get(k), days) for k in ("SPY", "QQQ", "DXY")}
    fvals = {d: _factor_values(d, rets, sox_factors) for d in days}

    uncovered = [dict(x) for x in (source_issues or [])]
    clusters, placed = [], []
    for s in stops or []:
        tk = str(s.get("ticker") or "").replace("US.", "")
        st = {"order_id": str(s.get("order_id") or ""), "ticker": tk,
              "date": s.get("date"), "amount": float(s["amount"]) if _finite(s.get("amount")) else None}
        if not days:
            uncovered.append({"order_id": st["order_id"], "ticker": tk, "reason": "缺少 SPY 日 K, 无法建立交易日历"})
            continue
        if not st["date"]:
            uncovered.append({"order_id": st["order_id"], "ticker": tk, "reason": "止损日期缺失"})
            continue
        i = _bisect_left(days, st["date"])       # 非交易日 → 下一个交易日
        if i >= len(days):
            uncovered.append({"order_id": st["order_id"], "ticker": tk, "reason": "止损日期晚于日 K 覆盖范围"})
            continue
        placed.append((i, st["order_id"], st))
    placed.sort(key=lambda x: (x[0], x[1]))

    groups = []
    for i, _, st in placed:
        if groups and i - groups[-1][0] <= window_days:
            groups[-1][1].append((i, st))
        else:
            groups.append((i, [(i, st)]))

    attributed = []
    for n, (c0, members) in enumerate(groups, 1):
        recs = []
        for i, st in members:
            stock_rets = _log_returns(closes.get(st["ticker"]), days)
            rec = _attribute_stop(st, i, c0, days, stock_rets, fvals, window_days, beta_lookback, min_obs)
            recs.append(rec)
            if rec["status"] == "unattributed":
                uncovered.append({"order_id": rec["order_id"], "ticker": rec["ticker"], "reason": rec["reason"]})
            else:
                attributed.append((rec, len(members)))
        notional = sum(r["amount"] for r in recs if r["amount"] is not None)
        nav_date, nav = _nav_before(nav_by_date, days[c0])
        dxy = closes.get("DXY") or {}
        d_ref = days[c0 - 20] if c0 >= 20 else None
        dxy_20d = (dxy[days[c0]] / dxy[d_ref] - 1) if (
            d_ref and _finite(dxy.get(days[c0])) and _finite(dxy.get(d_ref)) and dxy[d_ref] > 0) else None
        ok = [r for r in recs if r["status"] != "unattributed"]
        weighted = [(r["common_share"], r["amount"]) for r in ok
                    if r["common_share"] is not None and r["amount"]]
        w_total = sum(a for _, a in weighted)
        clusters.append({
            "cluster_id": f"C{n:03d}",
            "start_date": days[c0], "end_date": days[members[-1][0]],
            "n_stops": len(members),
            "order_ids": [st["order_id"] for _, st in members],
            "tickers": [st["ticker"] for _, st in members],
            "notional_usd": round(notional, 2),
            "notional_missing": [r["order_id"] for r in recs if r["amount"] is None],
            "nav_date": nav_date, "nav_usd": nav,
            "nav_share": round(notional / nav, 4) if nav else None,
            "nav_note": None if nav else "簇首日前无 NAV 记录",
            "dxy_20d_change": round(dxy_20d, 4) if dxy_20d is not None else None,
            "attributed": len(ok),
            "common_share_mean": _mean([r["common_share"] for r in ok]),
            "common_share_notional_weighted": round(sum(s * a for s, a in weighted) / w_total, 4) if w_total else None,
            "common_dominated_count": sum(r["common_dominated"] is True for r in ok),
            "stops": recs,
        })

    total = len(stops or []) + len([x for x in (source_issues or [])])
    full = sum(r["status"] == "full" for r, _ in attributed)
    partial = sum(r["status"] == "partial" for r, _ in attributed)
    judged = [r for r, _ in attributed if r["common_dominated"] is not None]
    judged_multi = [r for r, size in attributed if size >= 2 and r["common_dominated"] is not None]
    coverage_full = full / total if total else None
    return {
        "proposal": STOP_CLUSTER_PROPOSAL,
        "read_only": True,
        "trading_authorized": False,
        "generated_at": _datetime.now(_timezone.utc).isoformat(),
        "method": {
            "window_trading_days": window_days,
            "cluster_rule": "簇首锚定: 锚后 window 个交易日内并入同簇, 簇内任两笔相距 ≤ window",
            "attribution_window": "簇首日前 window 个交易日 ~ 该笔止损日, 日 log 收益累加",
            "beta_lookback": beta_lookback, "min_obs": min_obs,
            "factors": [c for _, cs, _ in FACTOR_GROUPS for c in cs],
            "common_share": "|共同| / (|共同| + |残差|), 截距归入残差",
            "common_dominant_share": COMMON_DOMINANT_SHARE,
        },
        "clusters": clusters,
        "summary": {
            "total_stops": total,
            "clusters": len(clusters),
            "multi_stop_clusters": sum(c["n_stops"] >= 2 for c in clusters),
            "stops_in_multi_clusters": sum(c["n_stops"] for c in clusters if c["n_stops"] >= 2),
            "attributed_full": full,
            "attributed_partial": partial,
            "unattributed": len(uncovered),
            "coverage_full": round(coverage_full, 4) if coverage_full is not None else None,
            "coverage_any": round((full + partial) / total, 4) if total else None,
            "coverage_target": COVERAGE_TARGET,
            "coverage_ok": (coverage_full >= COVERAGE_TARGET) if coverage_full is not None else None,
            "common_dominated_share": round(sum(r["common_dominated"] for r in judged) / len(judged), 4) if judged else None,
            "common_dominated_share_multi": (
                round(sum(r["common_dominated"] for r in judged_multi) / len(judged_multi), 4)
                if judged_multi else None),
            "uncovered": uncovered,
            "factor_missing": [
                {"order_id": r["order_id"], "ticker": r["ticker"], "missing": r["missing_factors"]}
                for r, _ in attributed if r["status"] == "partial"],
        },
        "interpretation": ("描述性统计, 不设判定线, 不改交易规则; 共同因子主导占比高时, "
                           "下一步应另立预注册提案研究建仓时的因子集中度约束."),
    }


# ── 只读数据准备 (实盘副本里手动运行; 单测不走这里) ─────────────────────────────
def load_stop_events(ledger_path=None, fees_path=None, trade_log_path=None):
    """从权威成交证据读取全部历史止损卖出; 返回 (stops, issues). 只读."""
    import fill_ledger

    tags = {}
    tl = _Path(trade_log_path) if trade_log_path else _Path(__file__).resolve().parent / "signals" / "trade_log.jsonl"
    try:
        for line in tl.read_text(encoding="utf-8").splitlines():
            try:
                row = _json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("order_id") and row.get("tag"):
                tags[str(row["order_id"])] = str(row["tag"])
    except OSError:
        pass
    stops, issues = [], []
    for ev in fill_ledger.sell_execution_evidence(ledger_path, fees_path):
        oid = str(ev.get("order_id") or "")
        tag = str(ev.get("tag") or ev.get("reason") or tags.get(oid) or "").upper()
        if "STOP" not in tag or "REBALANCE CASH" in tag:
            continue
        ts = ev.get("last_fill_ts") or ev.get("trigger_ts") or ev.get("submitted_ts")
        d = _to_et_date(ts)
        tk = str(ev.get("ticker") or "").replace("US.", "")
        if d is None:
            issues.append({"order_id": oid, "ticker": tk, "reason": "成交/触发/下单时间均缺失, 无法定位止损日"})
            continue
        stops.append({"order_id": oid, "ticker": tk, "date": d, "amount": ev.get("amount"), "tag": tag})
    return stops, issues


def _yf_closes(symbols, start, end):
    import yfinance as yf
    out = {}
    for sym in symbols:
        try:
            df = yf.Ticker(sym).history(start=start, end=end, interval="1d", auto_adjust=True)
            out[sym] = {i.strftime("%Y-%m-%d"): float(c) for i, c in df["Close"].items() if c == c}
        except Exception:
            out[sym] = {}
    return out


def load_sox_factors(start, end):
    """pca_sox 的 MKT/AI/CAPEX 日因子; 直接下载成分股收盘, 不走 fetch_returns (避免写数据源健康状态)."""
    try:
        import numpy as np
        import pandas as pd
        import pca_sox
    except Exception:
        return {}
    closes = _yf_closes(pca_sox.SOX_TICKERS, start, end)
    px = pd.DataFrame({k: pd.Series(v) for k, v in closes.items() if v})
    if px.empty:
        return {}
    px = px.sort_index()
    px = px.loc[:, px.notna().mean() >= 0.9].dropna()
    if px.shape[1] < 5 or len(px) < 60:
        return {}
    returns = np.log(px / px.shift(1)).dropna()
    returns.index = pd.to_datetime(returns.index)
    f = pca_sox.compute_factors(returns)
    return {i.strftime("%Y-%m-%d"): {k: float(f.at[i, k]) for k in ("MKT", "AI", "CAPEX")}
            for i in f.index}


def run_stop_cluster_attribution(out_path=None, *, ledger_path=None, fees_path=None,
                                 trade_log_path=None, nav_path=None):
    """全量历史止损重放 (隔离副本中手动运行). out_path 给定时写 JSON 报告, 否则只返回."""
    stops, issues = load_stop_events(ledger_path, fees_path, trade_log_path)
    dates = sorted(s["date"] for s in stops)
    closes, sox = {}, {}
    if dates:
        start = (_datetime.fromisoformat(dates[0]) - _timedelta(days=150)).date().isoformat()
        end = (_datetime.fromisoformat(dates[-1]) + _timedelta(days=5)).date().isoformat()
        tickers = sorted({s["ticker"] for s in stops})
        raw = _yf_closes(["SPY", "QQQ", DXY_SYMBOL] + tickers, start, end)
        closes = {("DXY" if k == DXY_SYMBOL else k): v for k, v in raw.items()}
        sox = load_sox_factors(start, end)
    nav = {}
    try:
        import equity_curve
        here = _Path(__file__).resolve().parent
        rows = equity_curve.load_nav_rows(_Path(nav_path) if nav_path else here / "signals" / "nav_history.jsonl")
        nav = {r["date"]: r["nav"] for r in equity_curve.daily_nav(rows)}
    except Exception:
        nav = {}
    report = stop_cluster_attribution(stops, closes, sox, nav, source_issues=issues)
    if out_path:
        p = _Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


if __name__ == "__main__":
    _r = run_stop_cluster_attribution(STOP_CLUSTER_REPORT)
    print(_json.dumps(_r["summary"], ensure_ascii=False, indent=1))
