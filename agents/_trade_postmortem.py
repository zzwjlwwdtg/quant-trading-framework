"""
_trade_postmortem.py
────────────────────
读 signals/trade_log.jsonl，把 BUY/SELL 配对，算每笔交易的：
  · 持仓时长
  · 实现 P&L (%)
  · 触发原因（决策 reason / 退出原因 tag）
  · 触发时市场状态 (regime / RSI / CCI / trend)

输出归因报告：哪类信号最赚，哪类最亏。
"""
from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

LOG_PATH = Path(__file__).parent / "signals" / "trade_log.jsonl"
REPORT_PATH = Path(__file__).parent / "signals" / "trade_postmortem.md"
POSTMORTEM_ARCHIVE = Path(__file__).parent / "signals" / "postmortem" / "archive.jsonl"


def load_relative_strength_index(path: Path | None = None) -> dict:
    """EVO-20261125-2: 按 order_id 索引 postmortem 归档里的 relative_strength 块.

    与 load_entry_chain_index 对称; 只读 archive.jsonl 中由
    trade_postmortem.compute_relative_strength 写入的相对强弱块.
    供 report() 展示 tag 分布和检验计划要求的覆盖率统计.
    """
    p = Path(path or POSTMORTEM_ARCHIVE)
    out: dict[str, dict] = {}
    if not p.exists():
        return out
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        rs = rec.get("relative_strength")
        oid = str(rec.get("order_id") or "")
        if not oid or not isinstance(rs, dict):
            continue
        out[oid] = rs
    return out


def load_entry_chain_index(path: Path | None = None) -> dict:
    """EVO-20261123-1: 按 order_id 索引 postmortem 归档里的 entry_chain.

    与 load_news_structured_index 对称: 只读 archive.jsonl 中由
    trade_postmortem.load_entry_chain 写入的入场链条块.
    供 report() 展示 '卖出复盘里有没有入场链条' 的覆盖率统计.
    """
    p = Path(path or POSTMORTEM_ARCHIVE)
    out: dict[str, dict] = {}
    if not p.exists():
        return out
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        chain = rec.get("entry_chain")
        oid = str(rec.get("order_id") or "")
        if not oid or not isinstance(chain, dict):
            continue
        out[oid] = chain
    return out


def load_news_structured_index(path: Path | None = None) -> dict:
    """EVO-20261014-2: 按 order_id 索引 postmortem 归档里的 news_structured.

    只读 trade_postmortem.py 写出的 archive.jsonl, 决策链路零接触 —
    这里只是把 '那笔强制卖出有没有事件/新闻背书' 的结构化证据挂到回测报告上.
    """
    p = Path(path or POSTMORTEM_ARCHIVE)
    out = {}
    if not p.exists():
        return out
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        ns = rec.get("news_structured") or {}
        oid = str(rec.get("order_id") or "")
        if not oid:
            continue
        out[oid] = ns
    return out


def load_verdict_banner_index(path: Path | None = None) -> dict:
    """EVO-20261129-1: 按 order_id 索引 postmortem 归档里的 research_verdict_banner.

    与 load_relative_strength_index 对称; 只读 archive.jsonl 中由
    trade_postmortem.research_verdict_banners 写入的 verdict banner 列表.
    供 report() 展示超卖/反弹 narrative 的 verdict 覆盖率统计.
    """
    p = Path(path or POSTMORTEM_ARCHIVE)
    out: dict[str, list] = {}
    if not p.exists():
        return out
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        banners = rec.get("research_verdict_banner")
        oid = str(rec.get("order_id") or "")
        if not oid or not isinstance(banners, list):
            continue
        out[oid] = banners
    return out


def load_log() -> list:
    if not LOG_PATH.exists():
        return []
    out = []
    with open(LOG_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line: continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


def _extract_prices(ev: dict) -> dict:
    """EVO-20261013-2: 从 trade_log 条目抽三端价差字段 (老记录全 None 兼容)."""
    return {
        "ref_price":       ev.get("ref_price"),
        "live_quote":      ev.get("live_quote"),
        "trigger_price":   ev.get("trigger_price") or ev.get("price"),
        "divergence_pct":  ev.get("divergence_pct"),
        "divergence_flag": ev.get("divergence_flag"),
        "quote_source":    ev.get("quote_source"),
        "staleness_sec":   ev.get("staleness_sec"),
    }


def pair_trades(events: list) -> list[dict]:
    """把同 ticker 的 BUY -> SELL 配对（FIFO）。
    PYRAMID 算追加仓位（加权平均 entry_price），TRAILING/TP/SELL 都算退出事件。

    EVO-20261013-2: 为每笔配对交易展开 entry/exit 两端的 price_snapshot
    (ref_price / live_quote / trigger_price / divergence_pct / divergence_flag),
    让 report() 能直接按价差分桶归因."""
    open_positions = defaultdict(list)   # ticker -> [{qty, price, ts, decision, mkt}]
    closed_trades = []

    for ev in events:
        if ev.get("dry_run"):
            continue   # 只复盘真实成交（也可放开看 dry）
        ticker = ev["ticker"]
        side = ev["side"]
        qty = ev["qty"]
        price = ev["price"]
        ts = ev["ts"]
        if side == "BUY":
            open_positions[ticker].append({
                "qty": qty, "price": price, "ts": ts,
                "decision": ev.get("decision", {}), "mkt": ev.get("market", {}),
                "tag": ev.get("tag", ""),
                "order_id": str(ev.get("order_id") or ""),
                "price_snapshot": _extract_prices(ev),
            })
        elif side == "SELL":
            remaining = qty
            while remaining > 0 and open_positions[ticker]:
                pos = open_positions[ticker][0]
                close_qty = min(remaining, pos["qty"])
                entry_dt = datetime.fromisoformat(pos["ts"].replace("Z", "+00:00"))
                exit_dt  = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                hold_days = (exit_dt - entry_dt).total_seconds() / 86400
                pnl_pct = (price - pos["price"]) / pos["price"] * 100
                entry_prices = pos.get("price_snapshot") or {}
                exit_prices  = _extract_prices(ev)
                closed_trades.append({
                    "ticker":     ticker,
                    "entry_ts":   pos["ts"],
                    "exit_ts":    ts,
                    "entry_order_id": pos.get("order_id", ""),
                    "exit_order_id":  str(ev.get("order_id") or ""),
                    "hold_days":  round(hold_days, 1),
                    "entry_price": pos["price"],
                    "exit_price": price,
                    "qty":        close_qty,
                    "pnl_pct":    round(pnl_pct, 2),
                    "pnl_usd":    round((price - pos["price"]) * close_qty, 2),
                    "entry_reason": pos["decision"].get("reason", ""),
                    "entry_action": pos["decision"].get("action"),
                    "entry_conf":   pos["decision"].get("confidence"),
                    "entry_regime": pos["decision"].get("regime"),
                    "exit_tag":     ev.get("tag", ""),
                    "entry_rsi":    pos["mkt"].get("rsi"),
                    "entry_cci":    pos["mkt"].get("cci"),
                    "entry_trend":  pos["mkt"].get("trend"),
                    # EVO-20261013-2 三端价差: 老记录字段为 None, 不影响归因主流程
                    "entry_ref_price":       entry_prices.get("ref_price"),
                    "entry_live_quote":      entry_prices.get("live_quote"),
                    "entry_trigger_price":   entry_prices.get("trigger_price"),
                    "entry_divergence_pct":  entry_prices.get("divergence_pct"),
                    "entry_divergence_flag": entry_prices.get("divergence_flag"),
                    "exit_ref_price":        exit_prices.get("ref_price"),
                    "exit_live_quote":       exit_prices.get("live_quote"),
                    "exit_trigger_price":    exit_prices.get("trigger_price"),
                    "exit_divergence_pct":   exit_prices.get("divergence_pct"),
                    "exit_divergence_flag":  exit_prices.get("divergence_flag"),
                })
                pos["qty"] -= close_qty
                if pos["qty"] <= 0:
                    open_positions[ticker].pop(0)
                remaining -= close_qty
    return closed_trades


def classify_exit(tag: str) -> str:
    tag = tag.upper()
    if "TRAILING-STOP" in tag: return "TRAILING_STOP"
    if "TAKE-PROFIT" in tag or "TP_" in tag: return "TAKE_PROFIT"
    if "STOP" in tag: return "STOP"
    if "PYRAMID" in tag: return "PYRAMID_EXIT"
    if "REBUY" in tag: return "REBUY"
    return "NORMAL"


def post_exit_distributions(tracks: list[dict]) -> list[dict]:
    """按原因和交易日统计有效收益；只供复盘，不用于交易决策。

    每条轨迹对应一笔卖出事件，returns_pct 的键为 T+1、T+5、T+10。
    四分位数使用排序后位置的线性插值；不足五个有效值时不显示统计量。
    """
    import math

    buckets = ("ATR trailing", "现金纪律", "cohort", "unknown regime 保守映射", "unknown")
    horizons = ("T+1", "T+5", "T+10")
    result = []

    def percentile(values, fraction):
        position = (len(values) - 1) * fraction
        lower = int(position)
        upper = min(lower + 1, len(values) - 1)
        return values[lower] + (values[upper] - values[lower]) * (position - lower)

    for bucket in buckets:
        members = [t for t in tracks if t.get("bucket", "unknown") == bucket]
        for horizon in horizons:
            values = []
            for track in members:
                returns = track.get("returns_pct")
                value = returns.get(horizon) if isinstance(returns, dict) else None
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                    values.append(float(value))
            values.sort()
            row = {
                "bucket": bucket, "horizon": horizon,
                "events": len(members), "n": len(values),
                "median": None, "p25": None, "p75": None,
                "best": None, "worst": None,
                "status": "样本不足" if len(values) < 5 else "可展示",
            }
            if len(values) >= 5:
                row.update({
                    "median": percentile(values, 0.5),
                    "p25": percentile(values, 0.25),
                    "p75": percentile(values, 0.75),
                    "best": values[-1], "worst": values[0],
                })
            result.append(row)
    return result


POST_EXIT_LABEL_UP_R = 1.0      # T+10 收盘较卖出价 ≥ +1R → 卖后显著反弹
POST_EXIT_LABEL_DOWN_R = -0.5   # ≤ -0.5R → 卖后继续下跌


def post_exit_label(record: dict, tracks: list[dict]) -> dict:
    """EVO-20261220-1: T+10 到期后的确定性事后标签 (只读诊断, 不覆盖 hindsight_verdict).

    口径同 post_exit_distributions: 卖出价 → 第 10 个交易日收盘 (tracks[].returns_pct["T+10"], 单位 %)。
    R = 入场价 - 初始止损价 (每股); r_multiple = (T+10 收盘 - 卖出价) / R。
    status: complete 已算出标签 | pending T+10 未到或 R 缺失 (不估算) | invalid 成交成本异常。
    """
    import math

    def num(value):
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        return float(value) if ok else None

    out = {"proposal": "EVO-20261220-1", "read_only": True,
           "label": None, "t10_ret_pct": None, "r_multiple": None, "status": "pending"}
    cost = record.get("cost")
    if isinstance(cost, dict) and cost.get("anomalies"):
        out["status"] = "invalid"      # 与 trailing_stop_measurement 一致: 成本异常不进统计
        return out
    oid = str(record.get("order_id") or "")
    returns = None
    for track in tracks or []:
        if isinstance(track, dict) and str(track.get("order_id") or "") == oid:
            returns = track.get("returns_pct")
            break
    t10 = num(returns.get("T+10")) if isinstance(returns, dict) else None
    sell, entry, stop = (num(record.get(k)) for k in ("price", "entry_price", "initial_stop"))
    if t10 is None or not sell or sell <= 0 or entry is None or stop is None or entry - stop <= 0:
        out["reason"] = "t10_not_ready_or_R_unavailable"
        return out
    r_multiple = (sell * t10 / 100.0) / (entry - stop)
    out.update(t10_ret_pct=t10, r_multiple=round(r_multiple, 4), status="complete")
    # 边界值按浮点误差容忍 (1e-9) 归入显著档
    if r_multiple >= POST_EXIT_LABEL_UP_R - 1e-9:
        out["label"] = "卖后显著反弹"
    elif r_multiple <= POST_EXIT_LABEL_DOWN_R + 1e-9:
        out["label"] = "卖后继续下跌"
    else:
        out["label"] = "中性"
    return out


def post_exit_label_crosstab(rows: list[dict]) -> dict:
    """AI 结论 (hindsight_verdict) × 事后标签交叉表; 合计必等于 len(rows)。

    rows 每项含 hindsight_verdict 与 post_exit_label (dict)。pending/invalid 以状态计列。
    """
    table: dict[str, dict[str, int]] = {}
    for row in rows:
        verdict = row.get("hindsight_verdict")
        if verdict not in ("合理", "不合理", "难判断"):
            verdict = "unknown"
        lab = row.get("post_exit_label") or {}
        col = lab.get("label") if lab.get("status") == "complete" else (lab.get("status") or "pending")
        table.setdefault(verdict, {})
        table[verdict][col] = table[verdict].get(col, 0) + 1
    return {"n": len(rows), "table": table,
            "total": sum(sum(v.values()) for v in table.values())}


def report(trades: list[dict]):
    if not trades:
        print("❌ trade_log.jsonl 无 BUY/SELL 配对（DRY_RUN 过滤后）。")
        print("   → 等 LIVE 模式下跑几笔后再来 / 或临时关闭 DRY 过滤")
        return

    n = len(trades)
    wins = [t for t in trades if t["pnl_pct"] > 0]
    losses = [t for t in trades if t["pnl_pct"] <= 0]
    total_pnl_usd = sum(t["pnl_usd"] for t in trades)
    avg_hold = sum(t["hold_days"] for t in trades) / n
    win_rate = len(wins) / n * 100 if n else 0
    avg_win = sum(t["pnl_pct"] for t in wins) / len(wins) if wins else 0
    avg_loss = sum(t["pnl_pct"] for t in losses) / len(losses) if losses else 0

    print(f"\n{'='*70}")
    print(f"  Trade Postmortem ({n} 笔已平仓交易)")
    print(f"{'='*70}")
    print(f"  胜率 : {win_rate:.0f}% ({len(wins)}/{n})")
    print(f"  平均赢 : +{avg_win:.2f}%   平均亏 : {avg_loss:.2f}%")
    print(f"  盈亏比 : {abs(avg_win/avg_loss):.2f}" if avg_loss != 0 else "  盈亏比 : ∞")
    print(f"  总 P&L (USD): {total_pnl_usd:+,.2f}")
    print(f"  平均持仓 : {avg_hold:.1f} 天")

    # 按入场原因
    print(f"\n  ── 按入场 reason 归因 ──")
    by_reason = defaultdict(list)
    for t in trades:
        by_reason[t["entry_reason"][:50]].append(t)
    for reason, ts in sorted(by_reason.items(), key=lambda x: -sum(t["pnl_pct"] for t in x[1])):
        wr = sum(1 for t in ts if t["pnl_pct"] > 0) / len(ts) * 100
        avg = sum(t["pnl_pct"] for t in ts) / len(ts)
        print(f"    {reason or '(unknown)':<50} n={len(ts):>3}  胜{wr:>3.0f}%  avg{avg:>+6.2f}%")

    # 按退出原因
    print(f"\n  ── 按退出 tag 归因 ──")
    by_exit = defaultdict(list)
    for t in trades:
        by_exit[classify_exit(t["exit_tag"])].append(t)
    for tag, ts in sorted(by_exit.items(), key=lambda x: -sum(t["pnl_pct"] for t in x[1])):
        wr = sum(1 for t in ts if t["pnl_pct"] > 0) / len(ts) * 100
        avg = sum(t["pnl_pct"] for t in ts) / len(ts)
        print(f"    {tag:<20} n={len(ts):>3}  胜{wr:>3.0f}%  avg{avg:>+6.2f}%")

    # 按 ticker
    print(f"\n  ── 按 ticker 归因 ──")
    by_tk = defaultdict(list)
    for t in trades:
        by_tk[t["ticker"]].append(t)
    for tk, ts in sorted(by_tk.items(), key=lambda x: -sum(t["pnl_usd"] for t in x[1])):
        wr = sum(1 for t in ts if t["pnl_pct"] > 0) / len(ts) * 100
        avg = sum(t["pnl_pct"] for t in ts) / len(ts)
        usd = sum(t["pnl_usd"] for t in ts)
        print(f"    {tk:<12} n={len(ts):>3}  胜{wr:>3.0f}%  avg{avg:>+6.2f}%  ${usd:+,.0f}")

    # EVO-20261013-2: 三端价差 (入场 ref vs live) 分布 + 影响
    print(f"\n  ── 入场三端价差 (ref vs live) ──")
    with_div = [t for t in trades if t.get("entry_divergence_pct") is not None]
    if not with_div:
        print("    (老记录无 price_snapshot 字段, 影子期上线后开始累计)")
    else:
        flagged = [t for t in with_div if t.get("entry_divergence_flag") == "PRICE_DIVERGENCE"]
        n_all = len(with_div)
        rate = len(flagged) / n_all * 100 if n_all else 0.0
        print(f"    样本 n={n_all}, PRICE_DIVERGENCE={len(flagged)} ({rate:.1f}%)")
        if flagged:
            avg_div = sum(abs(t["entry_divergence_pct"]) for t in flagged) / len(flagged) * 100
            avg_pnl = sum(t["pnl_pct"] for t in flagged) / len(flagged)
            print(f"    超阈值样本 avg|divergence|={avg_div:.2f}%  avg_pnl={avg_pnl:+.2f}%")
            for t in sorted(flagged, key=lambda x: -abs(x["entry_divergence_pct"]))[:5]:
                print(f"      {t['ticker']:<10} entry {t['entry_ts'][:10]}  "
                      f"ref=${t['entry_ref_price']}  live=${t['entry_live_quote']}  "
                      f"div={t['entry_divergence_pct']*100:+.2f}%  pnl={t['pnl_pct']:+.2f}%")

    # EVO-20261123-1: 入场链条覆盖率 (只读展示, 不参与归因)
    ec_idx = load_entry_chain_index()
    with_sell_id = [t for t in trades if t.get("exit_order_id")]
    if ec_idx and with_sell_id:
        print(f"\n  ── 入场链条覆盖 (EVO-20261123-1, postmortem archive) ──")
        hit_ec = [t for t in with_sell_id if isinstance(ec_idx.get(t["exit_order_id"]), dict)]
        n_probe = sum(
            1 for t in hit_ec
            if (ec_idx.get(t["exit_order_id"]) or {}).get("trigger_rule")
            == "sim_active_probe_after_claude_veto"
        )
        total_ec = len(with_sell_id)
        rate_ec = len(hit_ec) / total_ec * 100 if total_ec else 0.0
        print(f"    有入场链条 {len(hit_ec)}/{total_ec} ({rate_ec:.0f}%); "
              f"probe规则建仓 {n_probe} 笔")

    # EVO-20261125-2: 个股 vs 板块 vs SPY 相对强弱 tag 分布 (只读, 不参与归因)
    rs_idx = load_relative_strength_index()
    if rs_idx and with_sell_id:
        print(f"\n  ── 相对强弱 tag 分布 (EVO-20261125-2, postmortem archive) ──")
        rs_ok = [rs for oid in [t.get("exit_order_id") for t in with_sell_id]
                 if oid and isinstance(rs_idx.get(oid), dict)
                 for rs in [rs_idx[oid]] if rs.get("status") == "ok"]
        total_stops = len(with_sell_id)
        coverage = len(rs_ok) / total_stops * 100 if total_stops else 0.0
        print(f"    RS 计算成功 {len(rs_ok)}/{total_stops} ({coverage:.0f}%)")
        tag_counts: dict = defaultdict(int)
        for rs in rs_ok:
            tag_counts[rs.get("tag", "unknown")] += 1
        for tag, cnt in sorted(tag_counts.items(), key=lambda x: -x[1]):
            pct = cnt / len(rs_ok) * 100 if rs_ok else 0.0
            print(f"      {tag:<20} n={cnt} ({pct:.0f}%)")

    # EVO-20261129-1: 超卖/反弹 narrative verdict banner 覆盖率 (只读, 不参与归因)
    vb_idx = load_verdict_banner_index()
    if vb_idx and with_sell_id:
        print(f"\n  ── 超卖/反弹 verdict banner (EVO-20261129-1, postmortem archive) ──")
        with_banners = [t for t in with_sell_id
                        if t.get("exit_order_id") and vb_idx.get(t["exit_order_id"])]
        total_vb = len(with_sell_id)
        coverage_vb = len(with_banners) / total_vb * 100 if total_vb else 0.0
        print(f"    含 banner 的复盘 {len(with_banners)}/{total_vb} ({coverage_vb:.0f}%)")
        state_counts: dict = defaultdict(int)
        for t in with_banners:
            for b in vb_idx.get(t["exit_order_id"]) or []:
                state_counts[b.get("passed_state", "unknown")] += 1
        for state, cnt in sorted(state_counts.items(), key=lambda x: -x[1]):
            print(f"      {state:<16} n={cnt}")

    # EVO-20261014-2: 卖出结构化新闻覆盖率 (只是展示, 不参与归因 — 消息面不进决策)
    ns_idx = load_news_structured_index()
    if ns_idx and with_sell_id:
        print(f"\n  ── 卖出 ±48h 结构化新闻覆盖 (postmortem archive) ──")
        hit = [t for t in with_sell_id
               if (ns_idx.get(t["exit_order_id"]) or {}).get("items")]
        total = len(with_sell_id)
        rate = len(hit) / total * 100 if total else 0.0
        print(f"    有新闻背书 {len(hit)}/{total} ({rate:.0f}%); 其余为 '难判断/证据不足'")
        et_count: dict = defaultdict(int)
        for t in hit:
            for it in (ns_idx.get(t["exit_order_id"]) or {}).get("items") or []:
                et_count[it.get("event_type", "NOISE")] += 1
        for et, c in sorted(et_count.items(), key=lambda x: -x[1])[:6]:
            print(f"      {et:<16} n={c}")


def report_probe_veto_live(trades: list[dict]) -> None:
    """EVO-20261122-1: sim_active_probe_after_claude_veto live tracker 分位展示.

    从 trades (pair_trades 结果) 里抽出 WATCH_BUY_PROBE 子集作为快速核对,
    同时调用 _probe_veto_live_tracker.run_tracker() 获取完整 live 分布
    (含 cohort_ledger + trade_log 两源合并 + 偏离检验).
    只读, 不改交易路径.
    """
    probe_trades = [t for t in trades
                    if t.get("entry_action") == "WATCH_BUY_PROBE"]
    if probe_trades:
        n     = len(probe_trades)
        n_stp = sum(1 for t in probe_trades if "STOP" in t.get("exit_tag", "").upper())
        avg_p = sum(t["pnl_pct"] for t in probe_trades) / n
        print(f"\n  ── probe_veto 本 postmortem 子集 (trade_log FIFO, n={n}) ──")
        print(f"    hit-stop={n_stp/n:.1%}  avg_pnl={avg_p:+.2f}%")
    try:
        from _probe_veto_live_tracker import run_tracker as _pvt
        _pvt(verbose=True)
    except Exception as _exc:
        print(f"\n  ── probe_veto live tracker: 加载失败 ({type(_exc).__name__}) ──")


def report_execution_evidence():
    """独立展示权威成交指标；不使用FIFO配对量价代替真实成交。"""
    from trade_postmortem import replay_execution_evidence_metrics
    try:
        result = replay_execution_evidence_metrics()
    except Exception as exc:
        print(f"\n  成交原始指标：unknown（权威证据读取失败：{type(exc).__name__}）")
        return
    print("\n  ── 最近30笔真实卖出原始指标与证据完整性 ──")
    print(f"    找到 {result['found']}/30；选择已核实={result['selection_verified']}")
    for field, stats in result["fields"].items():
        print(f"    {field}: {stats['known']}/{stats['denominator']} "
              f"({stats['coverage']:.1%})")
        for reason, count in stats["missing_reasons"].items():
            print(f"      缺失 {count}：{reason}")
    print("    全日量比仅为事后统计；证据完整性独立于原事后结论。")
    print(f"    验收：{result['acceptance_status']}")


def backfill_relative_strength(
    archive_path: Path | None = None,
    out_path: Path | None = None,
) -> dict:
    """EVO-20261125-2: 对 postmortem archive 里的历史止损事件批量回算相对强弱.

    检验计划:
      (1) 板块映射缺失率 <10%
      (2) 三类 tag 分布落 backtest_verdicts 供后续预注册
      (3) 附 hindsight verdict 交叉统计 (若 '个股独立失败' 不合理率显著高则提供证据)
    结果写 signals/backtest_verdicts/relative_strength_per_stop.json.
    纯只读, 不改任何交易路径.
    """
    from datetime import timezone
    from trade_postmortem import compute_relative_strength

    archive = Path(archive_path or POSTMORTEM_ARCHIVE)
    if not archive.exists():
        return {"status": "skipped", "reason": "archive.jsonl 不存在"}

    # 读取所有止损事件
    stop_records = []
    try:
        for line in archive.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except Exception:
                continue
            tag = str(rec.get("tag") or "").upper()
            if "STOP" not in tag:
                continue
            stop_records.append(rec)
    except OSError as exc:
        return {"status": "error", "reason": str(exc)}

    results, n_skipped, n_error = [], 0, 0
    for rec in stop_records:
        oid = str(rec.get("order_id") or "")
        ticker = rec.get("ticker") or ""
        ts_str = rec.get("ts") or ""
        # 已有有效 RS 则直接复用
        existing_rs = rec.get("relative_strength")
        if isinstance(existing_rs, dict) and existing_rs.get("status") == "ok":
            rs = existing_rs
        else:
            try:
                stop_ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            except (ValueError, AttributeError):
                n_skipped += 1
                continue
            rs = compute_relative_strength(ticker, stop_ts)
        status = rs.get("status", "skipped")
        if status == "error":
            n_error += 1
        elif status == "skipped":
            n_skipped += 1
        # hindsight verdict (来自 AI 复盘结果)
        analysis = rec.get("analysis") or {}
        hindsight = analysis.get("hindsight") if isinstance(analysis, dict) else None
        verdict = (hindsight.get("verdict") if isinstance(hindsight, dict) else None) or "unknown"
        results.append({
            "order_id":         oid,
            "ticker":           ticker,
            "ts":               ts_str,
            "rs_status":        status,
            "tag":              rs.get("tag")         if status == "ok" else None,
            "sector_etf":       rs.get("sector_etf")  if status == "ok" else None,
            "stock_vs_sector":  (rs.get("checkpoints") or {}).get("T-0", {}).get("stock_vs_sector"),
            "sector_vs_spy":    (rs.get("checkpoints") or {}).get("T-0", {}).get("sector_vs_spy"),
            "hindsight_verdict": verdict,
            "rs_detail":        rs,
        })

    n_total  = len(results)
    n_ok     = sum(1 for r in results if r["rs_status"] == "ok")
    # 板块映射缺失率 (skipped 中含退化情况, 单独统计映射缺失)
    n_missing_mapping = sum(
        1 for r in results
        if r["rs_status"] == "skipped" and r.get("rs_detail", {}).get("reason", "").startswith("板块 ETF 映射退化")
    )
    missing_rate = (n_total - n_ok) / n_total if n_total else 0.0

    # tag 分布
    tag_dist: dict = {}
    for r in results:
        if r["rs_status"] == "ok":
            t = r["tag"] or "unknown"
            tag_dist[t] = tag_dist.get(t, 0) + 1

    # tag × hindsight 交叉
    tag_hindsight: dict = {}
    for r in results:
        if r["rs_status"] != "ok":
            continue
        t = r["tag"] or "unknown"
        v = r["hindsight_verdict"]
        grp = tag_hindsight.setdefault(t, {"合理": 0, "不合理": 0, "难判断": 0, "unknown": 0})
        grp[v if v in grp else "unknown"] += 1

    out: dict = {
        "proposal":    "EVO-20261125-2",
        "read_only":   True,
        "run_at":      datetime.now(timezone.utc).isoformat(),
        "sample": {
            "n_stops_found":       n_total,
            "n_rs_ok":             n_ok,
            "n_rs_skipped":        n_skipped,
            "n_rs_error":          n_error,
            "n_missing_mapping":   n_missing_mapping,
            "missing_rate":        round(missing_rate, 3),
            "mapping_missing_lt10pct": missing_rate < 0.10,
        },
        "tag_distribution":  tag_dist,
        "hindsight_by_tag":  tag_hindsight,
        "records":           results,
        "publication_authorized": False,
    }

    dest = Path(out_path or (
        Path(__file__).resolve().parent / "signals" / "backtest_verdicts"
        / "relative_strength_per_stop.json"
    ))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[RS backfill] 止损事件={n_total}  RS成功={n_ok}  缺失率={missing_rate:.1%}  写入: {dest}")
    for tag, cnt in sorted(tag_dist.items(), key=lambda x: -x[1]):
        print(f"  {tag:<24} n={cnt}")
    return out


def main():
    events = load_log()
    if not events:
        print("❌ signals/trade_log.jsonl 不存在或为空 — 等 trade 累积后再来")
        return 1
    trades = pair_trades(events)
    if "--backfill-rs" in sys.argv:
        backfill_relative_strength()
        return 0
    report(trades)
    report_probe_veto_live(trades)
    report_execution_evidence()
    return 0


if __name__ == "__main__":
    sys.exit(main())
