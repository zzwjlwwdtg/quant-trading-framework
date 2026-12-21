"""卖出复盘 (2026-10-08 用户要求): 定期让 AI 读 log, 对每笔卖出做复盘.

每笔卖出输出:
  · 当时那个时段的技术面 + 消息面概况
  · 5 条"当时为什么卖"的理由 (每条标注 技术面/消息面, 附 log 或新闻原文证据)
  · 3 条局限性 (这些理由/这次卖出本身的局限)
  · 事后走势 (只作参考, 不当作当时的理由)

材料 (只读):
  · broker 成交 (fill_ledger) + trade_log 里的触发标签/决策原因
  · logs/run_YYYYMMDD.log (日本时间) 中卖出前 8 小时 ~ 后 1 小时: 该标的信号块 + 大盘/宏观/期权流行
  · signals/news_cache 里 AI 已解析的新闻 + (在 Windows 上运行时) Yahoo RSS 该标的头条
  · 卖出后 36 小时内 log 里的价格 + yfinance 后 3 个交易日收盘
每笔卖出先按触发标签定性: 强制调仓 (机械止损 / 现金纪律 / 再平衡) 或 信号卖出, 如实写明.
补现金卖单 (REBALANCE CASH) 不调 AI, 用规则理由归档.
所有复盘按 order_id 追加到 signals/postmortem/archive.jsonl 长期归档.
复盘只供人看, 不进交易决策; 也明确要求 AI 不得因亏损建议拉黑标的.
已复盘的订单记在 signals/postmortem/reviewed.json, 不重复; AI 失败的下次重试.
不下单, 不改仓位.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIGNALS = HERE / "signals"
LOGS = HERE / "logs"
OUT_DIR = SIGNALS / "postmortem"
REVIEWED = OUT_DIR / "reviewed.json"
LATEST = OUT_DIR / "latest.json"
JST = timezone(timedelta(hours=9))
LOOKBACK_DAYS = 7
BEFORE_H, AFTER_H, HINDSIGHT_H = 8, 1, 36
MAX_EXCERPT_LINES = 160
MARKET_PATTERNS = ("REGIME =", "SPY 今日", "[宏观]", "期货", "解读:", "[options-flow]", "[cash]",
                   "risk-monitor", "VIX", "盘前", "breaking", "Trump", "事件:")
_LOG_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) ")

# EVO-20261119-1 建仓快照文件 (该提案合并后存在, 未合并时静默降级到 trade_log 路径)
_ENTRY_SNAPSHOT_PATH = SIGNALS / "entry_snapshots.jsonl"


# ── 材料收集 (纯函数尽量多, 便于测试) ─────────────────────────────────────────
def parse_log(path: Path) -> list[tuple[datetime | None, str]]:
    """返回 [(utc 时间 or None(续行), 文本)]. log 时间戳是日本时间."""
    out = []
    last = None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        m = _LOG_TS.match(line)
        if m:
            last = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST).astimezone(timezone.utc)
            out.append((last, line))
        else:
            out.append((None, line))
    return out


def load_log_window(t: datetime, before_h: float, after_h: float, logs_dir: Path = LOGS) -> list[tuple[datetime, str]]:
    start, end = t - timedelta(hours=before_h), t + timedelta(hours=after_h)
    days = {(start.astimezone(JST) + timedelta(days=i)).strftime("%Y%m%d")
            for i in range((end - start).days + 2)}
    rows = []
    for d in sorted(days):
        cur = None
        for ts, line in parse_log(logs_dir / f"run_{d}.log"):
            cur = ts or cur
            if cur is not None and start <= cur <= end:
                rows.append((cur, line))
    return rows


def select_excerpt(rows: list[tuple[datetime, str]], ticker: str, max_lines: int = MAX_EXCERPT_LINES) -> list[str]:
    """该标的信号块 (【TICKER】 起到空行) + 提到该标的的行 + 大盘/宏观行."""
    bare = ticker.replace("US.", "")
    keep, block = [], None          # block: 当前所在信号块的标的 (None = 不在块内)
    for _, line in rows:
        body = line[20:] if _LOG_TS.match(line) else line
        m = re.search(r"【([^】]+)】", line)
        if m:
            block = m.group(1)
        elif block is not None and (not body.strip() or not body.startswith(" ")):
            block = None            # 信号块的续行都是缩进行; 空行或顶格行 = 块结束
        if block is not None and block != bare:
            continue                # 其它标的的信号块 (含它们的"盘前跌"等行) 不进来
        if block == bare or re.search(rf"\b(US\.)?{re.escape(bare)}\b", line) or any(p in line for p in MARKET_PATTERNS):
            keep.append(line.rstrip())
    # 去重保序, 太长时保留首尾
    seen, uniq = set(), []
    for l in keep:
        body = l[20:] if _LOG_TS.match(l) else l      # 同一句话不同时间戳只留第一次
        if body not in seen:
            seen.add(body); uniq.append(l)
    if len(uniq) > max_lines:
        uniq = uniq[: max_lines // 2] + ["... (中间省略) ..."] + uniq[-max_lines // 2:]
    return uniq


def price_path_after(rows: list[tuple[datetime, str]], ticker: str) -> list[str]:
    bare = ticker.replace("US.", "")
    return [l.rstrip() for _, l in rows if f"【{bare}】价格" in l][:12]


def news_from_cache(ticker: str, t: datetime, cache_dir: Path = SIGNALS / "news_cache") -> list[dict]:
    bare = ticker.replace("US.", "")
    out = []
    for f in cache_dir.glob("news_parsed_*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            ts = datetime.fromisoformat(d.get("ts")).replace(tzinfo=JST) if d.get("ts") else None
        except Exception:
            continue
        if ts is None or not (t - timedelta(hours=24) <= ts.astimezone(timezone.utc) <= t + timedelta(hours=2)):
            continue
        for it in d.get("items") or []:
            aff = [a.upper() for a in it.get("tickers_affected") or []]
            if it.get("event_type") == "NOISE":
                continue
            if bare in aff or any(a in aff for a in ("SPY", "QQQ")) or not aff:
                # EVO-20261217-2: 缓存条目带相关度层级 (只读标注)
                if bare in aff:
                    src, tier = bare, "direct"
                else:
                    # 命中代理标的 -> proxy; 其余 (SPY/QQQ/无标注) -> market
                    tiers = news_symbol_tiers(ticker)
                    hit = next((a for a in aff if tiers.get(a) == "proxy"), None)
                    if hit:
                        src, tier = hit, "proxy"
                    else:
                        src = next((a for a in aff if a in ("SPY", "QQQ")), "")
                        tier = "market"
                out.append({"time_jst": ts.strftime("%m-%d %H:%M"), "type": it.get("event_type"),
                            "direction": it.get("direction"), "magnitude": it.get("magnitude"),
                            "evidence": it.get("verbatim_evidence"), "source": d.get("source"),
                            "source_symbol": src, "relevance_tier": tier})
    return out[:20]


def news_symbols(ticker: str) -> list[str]:
    """标的本身 + 它跟踪的底层/板块 (杠杆 ETF 自己几乎没有新闻) + 大盘."""
    bare = ticker.replace("US.", "")
    syms = [bare]
    try:
        from option_flow import POSITION_PROXY_MAP
        syms += [p["source"] for p in POSITION_PROXY_MAP.get(bare, [])]
    except Exception:
        pass
    syms += ["QQQ", "SPY"]
    return list(dict.fromkeys(syms))


def news_symbol_tiers(ticker: str) -> dict[str, str]:
    """EVO-20261217-2: 新闻来源代码 -> 相关度层级 (direct / proxy / market).

    标的本身 = direct; POSITION_PROXY_MAP 里的代理 = proxy; QQQ/SPY = market.
    同一代码多重身份时取最直接的一层 (标的本身为 QQQ/SPY 时仍是 direct).
    """
    bare = ticker.replace("US.", "")
    tiers: dict[str, str] = {bare: "direct"}
    try:
        from option_flow import POSITION_PROXY_MAP
        for p in POSITION_PROXY_MAP.get(bare, []):
            tiers.setdefault(p["source"], "proxy")
    except Exception:
        pass
    for m in ("QQQ", "SPY"):
        tiers.setdefault(m, "market")
    return tiers


def count_news_direct(news: list[dict]) -> int:
    """EVO-20261217-2: direct 层新闻条数 (只读诊断)."""
    return sum(1 for n in news or [] if n.get("relevance_tier") == "direct")


def summarize_news_direct(records: list[dict]) -> dict:
    """EVO-20261217-2: 周报聚合 — direct=0 的复盘数量, 及其中裁决为'难判断'的比例."""
    recs = [r for r in records or [] if isinstance(r, dict) and r.get("news_direct_count") is not None]
    zero = [r for r in recs if r.get("news_direct_count") == 0]

    def hard(r):
        return ((r.get("analysis") or {}).get("hindsight") or {}).get("verdict") == "难判断"

    zero_hard = sum(1 for r in zero if hard(r))
    return {"proposal": "EVO-20261217-2", "read_only": True,
            "reviews": len(recs), "direct_zero": len(zero), "direct_zero_hard": zero_hard,
            "direct_zero_hard_ratio": round(zero_hard / len(zero), 4) if zero else None}


def news_from_rss(ticker: str, t: datetime) -> list[dict]:
    try:
        from news_analyzer import fetch_yahoo_rss
    except Exception:
        return []
    out = []
    tiers = news_symbol_tiers(ticker)
    for sym in news_symbols(ticker):
        try:
            items = fetch_yahoo_rss(sym)
        except Exception:
            continue
        for it in items:
            try:
                pub = parsedate_to_datetime(it.get("pubDate"))
            except Exception:
                continue
            if t - timedelta(hours=24) <= pub <= t + timedelta(hours=2):
                out.append({"time_utc": pub.astimezone(timezone.utc).strftime("%m-%d %H:%M"),
                            "symbol": sym, "title": it.get("title"),
                            "source_symbol": sym,                       # EVO-20261217-2
                            "relevance_tier": tiers.get(sym, "market")})
    # 去重时同标题保留最直接的一层 (direct > proxy > market)
    _rank = {"direct": 0, "proxy": 1, "market": 2}
    best: dict = {}
    for n in out:
        cur = best.get(n["title"])
        if cur is None or _rank.get(n["relevance_tier"], 3) < _rank.get(cur["relevance_tier"], 3):
            best[n["title"]] = n
    return list(best.values())[:25]


def label_closes(rows: list[dict], sell_date_et: str) -> list[dict]:
    """给日收盘标上相对卖出日的位置: D-1 / D0 (卖出当天收盘) / D+1 ..."""
    dates = [r["date"] for r in rows]
    base = next((i for i, d in enumerate(dates) if d >= sell_date_et), len(dates))
    return [dict(r, rel=f"D{i - base:+d}" if i != base else "D0") for i, r in enumerate(rows)]


def closes_after(ticker: str, t: datetime, n: int = 3) -> list[dict]:
    try:
        import yfinance as yf
        df = yf.Ticker(ticker.replace("US.", "")).history(start=(t - timedelta(days=4)).date().isoformat(),
                                                           interval="1d", auto_adjust=False)
        rows = [{"date": i.strftime("%Y-%m-%d"), "close": round(float(c), 4)} for i, c in df["Close"].items()]
    except Exception:
        return []
    et_date = (t - timedelta(hours=4)).date().isoformat()   # 美东日期 (夏令时近似)
    labeled = label_closes(rows, et_date)
    return [r for r in labeled if r["rel"] in ("D-1", "D0") or r["rel"].startswith("D+")][: n + 2]


def _find_entry_buy_event(sell_order_id: str, ticker: str) -> dict | None:
    """FIFO 配对 trade_log, 返回该 SELL 对应的建仓 BUY 事件; 未找到返回 None.

    EVO-20261123-1: 只读, 不改 trade_log.
    逐笔重放 trade_log 的 BUY/SELL, 维护 per-ticker FIFO 队列;
    遇到目标 sell_order_id 时返回队首 BUY 事件 (入场首笔).
    """
    try:
        text = (SIGNALS / "trade_log.jsonl").read_text(encoding="utf-8")
    except OSError:
        return None

    from execution_analytics import evidence_time
    from math import isfinite
    from collections import deque

    if not ticker or not sell_order_id or sell_order_id in ("DRY", "missing"):
        return None
    queue = deque()
    seen = set()
    last = None
    match = None
    for line in text.splitlines(keepends=True):
        if not line.strip():
            continue
        try:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                # A concurrent append may leave a partial tail beyond the requested sale.
                if match is not None and not line.endswith(("\n", "\r")):
                    continue
                return None
            if not isinstance(ev, dict):
                return None
            if ev.get("dry_run") or ev.get("ticker") != ticker:
                continue
            oid = str(ev.get("order_id") or "")
            if match is not None:
                # Later unrelated orders cannot change an earlier match.
                if oid in (sell_order_id, str(match["order_id"])):
                    return None
                continue
            side = str(ev.get("side") or "").upper()
            if side not in ("BUY", "SELL", "SELL_ALL", "REDUCE"):
                continue
            when = evidence_time(ev.get("ts"))
            qty = float(ev["qty"])
            if (not when or (last and when < last) or oid in seen
                    or oid in ("", "DRY", "missing") or isinstance(ev["qty"], bool)
                    or not isfinite(qty) or qty <= 0):
                return None
            last = when
            seen.add(oid)
            if side == "BUY":
                queue.append([ev, qty])
            elif oid == sell_order_id:
                # A sale spanning multiple submissions cannot identify one entry.
                if not queue or qty > queue[0][1]:
                    return None
                match = queue[0][0]
            else:
                while qty > 0 and queue:
                    consumed = min(qty, queue[0][1])
                    queue[0][1] -= consumed
                    qty -= consumed
                    if queue[0][1] == 0:
                        queue.popleft()
        except (ValueError, TypeError, KeyError, OverflowError):
            return None
    return match


def _load_entry_snapshot(entry_order_id: str, sell: dict) -> dict | None:
    """Read legacy snapshots only on an unambiguous ID. No match by symbol alone."""
    from execution_analytics import evidence_time
    if entry_order_id in ("", "DRY", "missing"):
        return None
    found = None
    try:
        for line in (SIGNALS / "entry_snapshots.jsonl").read_text(encoding="utf8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if not isinstance(ev, dict) or str(ev.get("order_id")) != entry_order_id:
                continue
            if (found or ev.get("dry_run") or ev.get("side","BUY") != "BUY"
                    or ev.get("ticker", sell["ticker"]) != sell["ticker"]):
                return None
            if "ts" in ev or "entry_ts" in ev:
                stamp = evidence_time(ev.get("entry_ts") or ev.get("ts"))
                end = evidence_time(sell.get("decision_ts"))
                if not stamp or not end or stamp > end:
                    return None
            found = ev
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return found


def _matched_submission(buy, sell):
    """Submission evidence, not an assertion that this lot filled or was later sold."""
    from execution_analytics import evidence_time
    snap = buy.get("entry_snapshot")
    if not isinstance(snap, dict) or buy.get("dry_run") or buy.get("side") != "BUY":
        return None
    started = evidence_time(snap.get("ts"))
    ended = evidence_time(sell.get("decision_ts"))
    oid = str(buy.get("order_id") or "")
    if (oid in ("", "DRY", "missing") or oid != str(snap.get("order_id"))
            or buy.get("ticker") != sell.get("ticker") or not buy.get("ticker")
            or snap.get("ticker") != buy.get("ticker")
            or snap.get("stage") != "submitted" or not started or not ended
            or started > ended or started != evidence_time(buy.get("ts"))):
        return None
    for key in ("entry_order_id", "buy_order_id"):
        if sell.get(key) is not None and str(sell[key]) != oid:
            return None
    return snap


def thesis_alignment_for(sell):
    """Read-only attribution from dated evidence recorded on this sale, never today's list."""
    from execution_analytics import evidence_time
    missing = {"label": "insufficient_evidence", "research_only": True}
    decision = sell.get("decision")
    data = decision.get("thesis_at_decision") if isinstance(decision, dict) else None
    if not isinstance(data, dict) or not data.get("version") or not sell.get("ticker"):
        return missing
    start = evidence_time(data.get("effective_from"))
    observed = evidence_time(data.get("as_of"))
    event = evidence_time(sell.get("decision_ts"))
    if not (start and observed and event and start <= observed <= event
            and data.get("ticker") == sell.get("ticker")):
        return missing
    label = {"avoid":"aligned", "cautious":"aligned",
             "favor":"contrary", "neutral":"neutral"}.get(str(data.get("stance")))
    if not label:
        return missing
    return {"label":label, "version":data["version"], "as_of":data["as_of"],
            "scope":"static_lists_at_decision", "research_only":True}


def load_entry_chain(sell: dict) -> dict:
    """EVO-20261123-1: 只读入场链条 cross-link.

    对每笔 SELL postmortem 回溯:
      1. 通过 trade_log FIFO 配对找到建仓 BUY 事件 (order_id + 决策上下文)
      2. 若 EVO-20261119-1 建仓快照文件已存在, 优先用快照数据
      3. 若触发规则为 sim_active_probe_after_claude_veto, 额外拼接
         EVO-20261122-1 tracker 当前偏离状态
    整块 read_only=True, 不进 verdict 打分.
    任何字段缺失时显式写 "missing", 不做插值.
    """
    sell_order_id = str(sell.get("order_id") or "")
    ticker = sell.get("ticker", "")

    # 1. FIFO 配对, 找建仓 BUY
    buy_ev = _find_entry_buy_event(sell_order_id, ticker)
    if buy_ev is None:
        return {
            "read_only":        True,
            "proposal":         "EVO-20261123-1",
            "snapshot_source":  "missing",
            "missing_reason":   "trade_log 中未找到 FIFO 配对建仓记录",
            "entry_order_id":   "missing",
            "entry_ts":         "missing",
            "entry_price":      "missing",
            "ai_gate_decision": "missing",
            "ai_gate_reason":   "missing",
            "confidence":       "missing",
            "regime":           "missing",
            "trigger_rule":     "missing",
            "confluence":       "missing",
            "market_at_entry":  "missing",
        }

    entry_order_id = str(buy_ev.get("order_id") or "missing")

    # 2. 尝试 EVO-20261119-1 建仓快照 (快照优先, 未合并时降级 trade_log)
    explicit_ids = [str(sell[k]) for k in ("entry_order_id", "buy_order_id") if sell.get(k)]
    if "decision_ts" in sell:
        from execution_analytics import evidence_time
        submitted = evidence_time(buy_ev.get("ts"))
        ended = evidence_time(sell.get("decision_ts"))
        if not submitted or not ended or submitted > ended:
            return {"read_only": True, "snapshot_source": "missing",
                    "missing_reason": "entry_time_unverified"}
    if any(oid != entry_order_id for oid in explicit_ids):
        return {"read_only": True, "snapshot_source": "missing",
                "missing_reason": "explicit_entry_id_conflicts_with_fifo"}
    snapshot = _load_entry_snapshot(entry_order_id, sell)
    snapshot_source = "entry_snapshot_file" if snapshot else "trade_log"
    if snapshot and not (snapshot.get("ts") or snapshot.get("entry_ts")):
        snapshot_source_note = "legacy_unverified_time"
        snapshot = None
        snapshot_source = "trade_log"
    else:
        snapshot_source_note = None

    data_src = snapshot or buy_ev
    decision = data_src.get("decision") or {}
    market   = data_src.get("market")  or {}

    ai_gate_action = decision.get("action") or "missing"
    ai_gate_reason = decision.get("reason") or "missing"
    confidence     = decision.get("confidence")
    regime         = decision.get("regime") or "missing"

    # 判断触发规则类型
    if ai_gate_action == "WATCH_BUY_PROBE":
        trigger_rule = "sim_active_probe_after_claude_veto"
    elif ai_gate_action not in ("missing", None, ""):
        trigger_rule = "normal"
    else:
        trigger_rule = "missing"

    # score_breakdown → confluence (入场时得分分解)
    score_bd = decision.get("score_breakdown")
    if isinstance(score_bd, dict):
        confluence: dict | str = {
            "tech_score":    score_bd.get("tech",          "missing"),
            "tech_weighted": score_bd.get("tech_weighted", "missing"),
            "macro_score":   score_bd.get("macro",         "missing"),
            "event_score":   score_bd.get("event",         "missing"),
            "quant_score":   score_bd.get("quant",         "missing"),
            "boost":         score_bd.get("boost",         "missing"),
            "raw_total":     score_bd.get("raw",           "missing"),
        }
    else:
        confluence = "missing"

    # 市场状态 (入场时)
    if market:
        market_at_entry: dict | str = {
            "rsi":       market.get("rsi"),
            "cci":       market.get("cci"),
            "trend":     market.get("trend"),
            "vol_ratio": market.get("vol_ratio"),
            "ma_stack":  market.get("ma_stack"),
            "pct_chg":   market.get("pct_chg"),
            "cum_5d":    market.get("cum_5d"),
        }
    else:
        market_at_entry = "missing"

    chain: dict = {
        "read_only":        True,
        "proposal":         "EVO-20261123-1",
        "snapshot_source":  snapshot_source,
        "snapshot_time_note": snapshot_source_note,
        "entry_order_id":   entry_order_id,
        "submission_snapshot": _matched_submission(buy_ev, sell),
        "pairing_basis": "trade_log_fifo_not_fill_ledger",
        "entry_ts":         buy_ev.get("ts")    or "missing",
        "entry_price":      buy_ev.get("price") if buy_ev.get("price") is not None else "missing",
        "entry_window":     buy_ev.get("window") or "missing",
        "ai_gate_decision": ai_gate_action,
        "ai_gate_reason":   ai_gate_reason,
        "confidence":       confidence if confidence is not None else "missing",
        "regime":           regime,
        "trigger_rule":     trigger_rule,
        "confluence":       confluence,
        "market_at_entry":  market_at_entry,
    }

    # 3. probe tracker 偏离状态 (仅 probe 规则, EVO-20261122-1)
    if trigger_rule == "sim_active_probe_after_claude_veto":
        try:
            from _probe_veto_live_tracker import run_tracker as _pvt
            tracker_result = _pvt(verbose=False)
            dev = tracker_result.get("deviation") or {}
            chain["probe_tracker_at_postmortem"] = {
                "read_only":          True,
                "proposal":           "EVO-20261122-1",
                "samples_n":          tracker_result.get("samples_n"),
                "hit_stop_rate":      (tracker_result.get("live_stats") or {}).get("hit_stop_rate"),
                "z_score":            dev.get("z_score"),
                "triggered":          dev.get("triggered"),
                "min_n_met":          dev.get("min_n_met"),
                "threshold_hit_stop": dev.get("threshold_hit_stop"),
                "alert_message":      dev.get("alert_message"),
            }
        except Exception as exc:
            chain["probe_tracker_at_postmortem"] = {
                "read_only": True,
                "proposal":  "EVO-20261122-1",
                "error":     f"tracker 读取失败: {type(exc).__name__}: {str(exc)[:200]}",
            }

    return chain


def collect_sells(days: int = LOOKBACK_DAYS) -> list[dict]:
    import fill_ledger
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    sells = [r for r in fill_ledger.statement_rows(n=500, since=since) if r["side"] == "SELL"]
    tl = {}
    duplicates = set()
    try:
        for line in (SIGNALS / "trade_log.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                if isinstance(d, dict) and d.get("order_id"):
                    oid = str(d["order_id"])
                    if oid in tl:
                        duplicates.add(oid)
                    tl[oid] = d
            except json.JSONDecodeError:
                continue
    except OSError:
        pass
    for s in sells:
        oid = str(s["order_id"])
        e = tl.get(oid) or {}
        s["tag"] = e.get("tag") or ""
        s["decision_ts"] = e.get("ts") or s["ts"]
        s["decision"] = {k: v for k, v in (e.get("decision") or {}).items() if v not in (None, "", {})}
        if (oid in duplicates or e.get("dry_run") or e.get("ticker") != s["ticker"]
                or e.get("side") not in ("SELL", "SELL_ALL", "REDUCE") or not e.get("ts")):
            s["decision"].pop("thesis_at_decision", None)
        s["mechanical_cash"] = "REBALANCE CASH" in s["tag"]
    return sells


# ── 卖出性质 (2026-10-08 用户: 机械执行的就如实归为"强制调仓", 但同样要写理由并归档) ─────
def classify_sell(tag: str, decision: dict | None = None) -> str:
    t = (tag or "").upper()
    if "REBALANCE CASH" in t:
        return "强制调仓·现金纪律"
    if "STOP" in t:
        return "强制调仓·机械止损"
    if "REBALANCE" in t:
        return "强制调仓·再平衡"
    if "TAKE-PROFIT" in t:
        return "规则止盈"
    if "KICKOUT" in t:
        return "强制调仓·卫星池剔除"
    return "信号卖出"


# ── 超卖研究证据：仅供复盘，不读取或写入交易状态 ────────────────────────────────
_UNVERIFIED_OVERSOLD = re.compile(
    r"高概率反弹|大概率反弹|必然反弹|必涨|卖在底部|卖在最低|局部底部|"
    r"超卖.{0,16}(?:反弹|底部)|(?:反弹|底部).{0,16}超卖|"
    r"high[- ]probability rebound|sold at (?:the )?bottom",
    re.I,
)


def oversold_review_evidence(bundle: dict | None = None) -> dict:
    """仅接受协议和原始离线材料，重新检验，不信任外部传入的 passed 标志。"""
    if bundle is None:
        return {
            "proposal": "EVO-20261028-1", "status": "证据不足", "passed": False,
            "research_only": True, "trading_authorized": False,
            "execution_improvement_verified": False,
            "reason": "未提供开发前登记协议及全量历史规则重放材料",
        }
    from research_validation import evaluate_oversold_study
    try:
        result = evaluate_oversold_study(
            bundle["protocol"], bundle["dataset"], code_version=bundle["code_version"])
    except (KeyError, TypeError, ValueError) as exc:
        return {
            "proposal": "EVO-20261028-1", "status": "证据不足", "passed": False,
            "research_only": True, "trading_authorized": False,
            "execution_improvement_verified": False, "reason": str(exc),
        }
    # 完整分钟路径留在独立研究结果中，避免复盘提示词膨胀。
    periods = {}
    for name, period in result.get("periods", {}).items():
        periods[name] = {
            k: period[k] for k in (
                "bounds", "eligible", "independent", "exclusion_rate",
                "oversold", "control", "primary", "status")
        }
    return {
        k: v for k, v in result.items() if k != "periods"
    } | {"periods": periods}


def label_oversold_claims(analysis: dict) -> dict:
    """逐字段标记强结论；研究均值差即便通过也不验证个别交易卖在底部。"""
    claims = []

    def visit(value, path):
        if isinstance(value, str):
            if _UNVERIFIED_OVERSOLD.search(value):
                claims.append({"path": path, "original": value,
                               "label": "未验证假设"})
                return "【未验证假设】" + value
            return value
        if isinstance(value, list):
            return [visit(v, f"{path}[{i}]") for i, v in enumerate(value)]
        if isinstance(value, dict):
            return {k: visit(v, f"{path}.{k}") for k, v in value.items()}
        return value

    result = visit(analysis, "analysis")
    result["oversold_evidence_labels"] = claims
    if claims and isinstance(result.get("hindsight"), dict):
        result["hindsight"]["verdict"] = "难判断"
    return result


# ── 缺失证据分类：只用于展示，不参与复盘判定 ──────────────────────────────────
EVIDENCE_GAP_DIMS = (
    "slippage_attribution", "orderbook_missing", "signal_price_consistency",
    "news_causality", "regime_mapping", "data_freshness", "其它-需人工",
)


def classify_evidence_gaps(limitations: list) -> list[dict]:
    """保留原文；一条局限可对应多个维度，无法识别时交给人工。"""
    if not isinstance(limitations, list):
        return []
    result = []
    for item in limitations:
        if isinstance(item, str):
            excerpt = item.strip()
        elif isinstance(item, dict):
            excerpt = "；".join(
                str(item[k]).strip() for k in ("limitation", "why")
                if isinstance(item.get(k), str) and item[k].strip()
            )
        else:
            continue
        if not excerpt:
            continue
        text = excerpt.lower()
        dims = []
        if re.search(r"滑点|slippage|(?:止损线|止损参考价|参考价).{0,30}成交价.{0,30}(?:偏离|差|归因)|(?:偏离|价差).{0,20}(?:归因|分解)", text):
            dims.append("slippage_attribution")
        if re.search(r"bid\s*[/／-]\s*ask|bid.{0,10}ask|买卖(?:盘|报价)|盘口|order\s*book", text):
            dims.append("orderbook_missing")
        if re.search(r"信号.{0,20}(?:现货|实时价|价格).{0,20}(?:不一致|偏离|不符)|(?:stale\s*ref|陈旧参考价)", text):
            dims.append("signal_price_consistency")
        if re.search(r"(?:新闻|消息|事件).{0,30}(?:因果|权衡|影响|不足|缺失|无法|难以)|(?:因果|权衡).{0,20}(?:新闻|消息|事件)", text):
            dims.append("news_causality")
        if re.search(r"regime.{0,20}(?:映射|保守)|(?:市场状态|行情状态).{0,20}(?:映射|保守)", text):
            dims.append("regime_mapping")
        if re.search(r"新鲜度|时效性|数据.{0,10}(?:过期|陈旧|滞后)|staleness|stale|时间戳.{0,10}(?:缺失|不明)", text):
            dims.append("data_freshness")
        for dim in dims or ["其它-需人工"]:
            result.append({"dim": dim, "excerpt": excerpt})
    return result


# ── 事件→资产历史方向 banner (EVO-20261115-1) ─────────────────────────────────
def event_direction_banners(news_structured: dict | None,
                              primary_ticker: str = "") -> list[dict]:
    """从 news_structured 抽出各条 item 已挂载的 historical_direction banner.

    纯只读汇总, 不回传决策. 只有 classifier 命中且 OOS 通过的类别才会有 banner.
    每条返回条目包含对应新闻的最小上下文, 便于复盘里引用 verdict 校准证据.

    返回 list (可能为空): [
      {"news_symbol": "USO", "news_title": "...", "news_direction": "bearish",
       "event_type": "BREAKING", "evidence_category": "proxy_at_decision",
       "category": "IRAN_GEOPOLITICAL", "label": "伊朗地缘冲击",
       "per_ticker": {"WTI": {"asset": "WTI", "T1": {...}}},
       "mismatch_tickers": ["USO"], "note_for_primary": "..."}, ...
    ]
    """
    items = (news_structured or {}).get("items") or []
    primary = (primary_ticker or "").replace("US.", "").upper().strip()
    out: list[dict] = []
    for it in items:
        banner = it.get("historical_direction") if isinstance(it, dict) else None
        if not isinstance(banner, dict) or not banner.get("per_ticker"):
            continue
        row = {
            "news_symbol":   (it.get("symbol") or "")[:16],
            "news_title":    (it.get("title") or "")[:200],
            "news_direction": it.get("direction"),
            "event_type":    it.get("event_type"),
            "evidence_category": it.get("evidence_category"),
            "category":      banner.get("category"),
            "label":         banner.get("label"),
            "per_ticker":    banner.get("per_ticker") or {},
            "mismatch_tickers": banner.get("mismatch_tickers") or [],
            "disclaimer":    banner.get("disclaimer"),
        }
        if primary and primary in row["per_ticker"]:
            t1 = (row["per_ticker"][primary] or {}).get("T1") or {}
            modal = (t1.get("modal_direction") or "").lower()
            if modal in ("up", "down", "flat"):
                row["note_for_primary"] = (
                    f"{primary}: 历史 T+1 modal={modal}; up={t1.get('up_pct')} "
                    f"down={t1.get('down_pct')} flat={t1.get('flat_pct')} n={t1.get('n')}")
        out.append(row)
    return out


# ── 证据等级统计 (EVO-20261029-2) ─────────────────────────────────────────────
def news_evidence_summary(news_structured: dict | None) -> dict:
    """按证据类别统计 news_structured 条目, 供复盘报告与提示词约束.

    纯只读统计, 不影响决策, 不写归档.
    证据类别 (由 news_analyzer.collect_news_structured 标注):
      direct_at_decision   — 目标标的直接新闻, 卖出前可得
      proxy_at_decision    — 代理资产新闻, 卖出前可得
      post_event_background — pub_utc ≥ 卖出时间, 事后背景
      price_description_only — 仅价格描述, 无独立新催化剂
    """
    items = (news_structured or {}).get("items") or []
    by_cat: dict[str, list] = {}
    for it in items:
        cat = it.get("evidence_category") or "unknown"
        by_cat.setdefault(cat, []).append(it)
    proxy_syms = sorted({it.get("symbol", "") for it in items if it.get("is_proxy")})
    return {
        "total": len(items),
        "by_category": {k: len(v) for k, v in by_cat.items()},
        "proxy_symbols": proxy_syms,
        "constraints": {
            "post_event_cannot_be_trigger": True,
            "proxy_requires_mapping_disclaimer": bool(proxy_syms),
            "price_only_has_no_new_catalyst": bool(by_cat.get("price_description_only")),
            "entered_decision": False,
        },
    }


# ── EVO-20261129-1: 超卖/反弹 narrative → verdict banner (只读) ────────────────
def research_verdict_banners(analysis: dict | None) -> list[dict]:
    """对 AI 复盘结果里含超卖/反弹/指标关键词的 narrative 自动挂 verdict banner.

    纯只读, 不改任何交易路径, 不改 verdict 文件.
    有 narrative 触发词且存在匹配 verdict → 返回对应 banner 列表.
    有触发词但无匹配 verdict  → 返回单个 inconclusive 占位 banner.
    无触发词                  → 返回空列表 (防误报).
    """
    if not isinstance(analysis, dict):
        return []

    # 收集所有 AI 输出的文本字段
    parts: list[str] = []
    for key in ("context", "reasons", "limitations", "hindsight"):
        val = analysis.get(key)
        if isinstance(val, str):
            parts.append(val)
        elif isinstance(val, (dict, list)):
            parts.append(json.dumps(val, ensure_ascii=False))
    combined = " ".join(parts)

    try:
        from backtest_verdicts import (  # noqa: PLC0415
            find_oversold_related_verdicts,
            format_verdict_banner,
            _OVERSOLD_TOPIC_RE,
        )
    except Exception:
        return []

    matched = find_oversold_related_verdicts(combined)
    if matched:
        return [format_verdict_banner(v) for v in matched]

    # 有触发词但无对应 verdict → inconclusive 占位
    if _OVERSOLD_TOPIC_RE.search(combined):
        return [{
            "proposal":        "EVO-20261129-1",
            "read_only":       True,
            "verdict_name":    "(尚未注册的 oversold/bounce verdict)",
            "evo_id":          "(no registered verdict)",
            "verdict":         "inconclusive",
            "passed_state":    "inconclusive",
            "oos_n":           None,
            "conclusion":      "",
            "banner_text": (
                "[research state] (no registered verdict) oversold-bounce = inconclusive"
                " (尚无对应 backtest verdict), 该叙述当前不构成止损例外理由"
            ),
            "run_at":          "",
            "should_integrate": False,
        }]

    return []


# ── AI ───────────────────────────────────────────────────────────────────────
def build_prompt(sell: dict, excerpt: list[str], news: list[dict], after_log: list[str], after_closes: list[dict],
                 *, research_evidence: dict | None = None,
                 news_structured: dict | None = None) -> str:
    # EVO-20261029-2: 生成证据等级约束文字
    _ev = news_evidence_summary(news_structured)
    _by_cat = _ev.get("by_category") or {}
    _proxy_syms = _ev.get("proxy_symbols") or []
    _bare = sell.get("ticker", "").replace("US.", "")
    _ev_lines = []
    if _by_cat.get("post_event_background"):
        _ev_lines.append(
            f"   · {_by_cat['post_event_background']} 条事后背景 (pub_utc ≥ 卖出时间): 不得作为当时卖出理由")
    if _proxy_syms:
        _ev_lines.append(
            f"   · {_by_cat.get('proxy_at_decision', 0)} 条代理资产新闻 ({'/'.join(_proxy_syms)}): "
            f"不能视为 {_bare} 直接催化剂; 引用须注明映射限制")
    if _by_cat.get("price_description_only"):
        _ev_lines.append(
            f"   · {_by_cat['price_description_only']} 条仅价格描述: 无新增催化剂")
    _ev_lines.append("   · 候选结构化新闻均 entered_decision=False, 不得写为系统触发原因")
    _ev_text = "\n".join(_ev_lines)
    # EVO-20261217-2: 新闻按相关度分层 (缺 tier 的旧条目按 market 处理, 不抬升为 direct)
    _news_tier_text = {}
    for _tier in ("direct", "proxy", "market"):
        _items = [n for n in news or [] if (n.get("relevance_tier") or "market") == _tier]
        _news_tier_text[_tier] = json.dumps(_items, ensure_ascii=False, indent=0) if _items else "(无)"
    _n_direct = count_news_direct(news)
    _direct_rule = ("本笔 direct 层有新闻, 消息面结论须引用其原文." if _n_direct else
                    "本笔 direct 层为空: 消息面必须写“无个股直接消息，消息面不作归因”, "
                    "5 条理由里不得出现引用 proxy/market 新闻作为原因的“消息面”条目.")
    # EVO-20261115-1: 事件→资产历史 T+1 方向 banner
    _banners = event_direction_banners(news_structured, sell.get("ticker", ""))
    if _banners:
        _banner_json = json.dumps(_banners, ensure_ascii=False)
        _hist_section = (
            "\n## 历史同类事件 T+1 方向参考 (EVO-20261115-1, 只读校准, 不作为当时卖出理由)\n"
            + _banner_json
            + "\n说明: 该分布来自 10 年训练+OOS 校验的事件→资产历史方向表 "
              "(agents/event_direction_table.json); 新闻层 bullish/bearish 与 modal_direction "
              "相反的 ticker 列在 mismatch_tickers, 请在 '局限性' 中显式提示 "
              "'新闻层方向可能与历史分布相反, 请人工再判断', 并据此校准 hindsight.verdict.")
    else:
        _hist_section = ""
    return f"""你是交易复盘分析师。下面是一个自动交易系统的一笔**卖出**和当时的原始材料。
只依据这些材料作答, 不要编造材料里没有的新闻或数字; 材料不足就明确写"材料不足".

## 卖出
标的 {sell['ticker']} | 卖出 {sell['qty']} 股 @ ${sell['price']} | 下单时间 (UTC) {sell['decision_ts']}
触发标签: {sell['tag'] or '无'}
卖出性质: {classify_sell(sell.get('tag'), sell.get('decision'))}{'（规则自动执行, 不是主观判断; 理由要说明规则为什么在那一刻触发, 以及当时的行情是否支持它）' if classify_sell(sell.get('tag')).startswith('强制调仓') else ''}
系统决策字段: {json.dumps(sell.get('decision') or {}, ensure_ascii=False)}

## 当时 log 摘录 (日本时间, 卖出前 {BEFORE_H} 小时 ~ 后 {AFTER_H} 小时)
{chr(10).join(excerpt) or '(无)'}

## 当时新闻 (EVO-20261217-2: 按相关度分三层)
### direct (标的本身的新闻, 共 {_n_direct} 条)
{_news_tier_text['direct']}
### proxy (代理标的/板块新闻, 不能当作 {_bare} 的直接原因)
{_news_tier_text['proxy']}
### market (大盘 QQQ/SPY 新闻, 只是背景)
{_news_tier_text['market']}

## 事后 (只用于"事后走势"一栏, 不得当作当时的卖出理由)
日收盘 (D-1 = 卖出前一天, D0 = 卖出当天, D+1 = 之后一天): {json.dumps(after_closes, ensure_ascii=False)}
注意: log 里"【标的】价格"是日线参考价 (常是前一交易日收盘), 不是卖出时的实时价.
{_hist_section}

## 要求
1. 概括卖出那个时段的技术面和消息面 (各 1-3 句).
2. 正好 5 条"当时卖出"的理由, 每条标注 "技术面" 或 "消息面", 并给出材料里的证据原文或数值. 消息面材料不足时可以全是技术面, 但要在局限性里说明.
3. 正好 3 条局限性: 这些理由或这次卖出本身可能错在哪里 (例如流动性、信号滞后、数据缺失、只看单一指标、规则机械).
4. 事后走势一句话 + 这次卖出事后看是否合理 (合理/不合理/难判断).
5. 不要建议把这只标的拉黑、永久禁止交易或"以后别碰": 亏损本身不是拉黑的理由 (交易是反人性的, 亏得多恰恰容易情绪化).
6. 超卖仅为复盘分组标签，不得作为暂停止损的理由。没有同期可得买卖报价，不得把价格差称为精确执行滑点；止损线到成交价的偏离不能全部归因于窗口检查、跳空或执行。
7. 超卖研究证据: {json.dumps(research_evidence or oversold_review_evidence(), ensure_ascii=False)}
   未通过或证据不足时，任何”高概率反弹””局部底部””卖在底部”等结论必须明确标为”未验证假设”。
   即便研究通过，也只可引用相应样本、收益均值差和置信区间；均值差不证明反弹概率很高或个别卖出错误。
   必须区分统计反弹与含报价、费用、再入场成本的可执行卖出改进；不得据此建议放松或暂停止损。
8. 证据等级约束 (EVO-20261029-2):
{_ev_text}
9. 消息面结论只能引用 direct 层新闻; proxy/market 层只能作背景并注明其层级, 不得写成 {_bare} 的卖出原因.
   {_direct_rule}
只输出 JSON, 不要任何其他文字:
{{"context": {{"technical": "...", "news": "..."}},
 "reasons": [{{"type": "技术面|消息面", "reason": "...", "evidence": "..."}}],
 "limitations": [{{"limitation": "...", "why": "..."}}],
 "hindsight": {{"summary": "...", "verdict": "合理|不合理|难判断"}}}}
"""


def parse_ai(text: str | None) -> dict | None:
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    reasons, lims = d.get("reasons"), d.get("limitations")
    if not (isinstance(reasons, list) and len(reasons) == 5 and isinstance(lims, list) and len(lims) == 3):
        return None
    if any(r.get("type") not in ("技术面", "消息面") or not r.get("reason") for r in reasons):
        return None
    if any(not l.get("limitation") for l in lims):
        return None
    return label_oversold_claims(d)


def collect_news_structured_for(sell: dict, t: datetime, *, window_hours: float = 48.0) -> dict:
    """EVO-20261014-2: 把 ±window_hours 候选 RSS 一次性经 Claude CLI 拆成结构化信号.

    结果只用于写进 postmortem 的 news_structured 字段, 决策链路零接触
    (TECHNICAL_ONLY 不变; 这里不是把消息面放回决策, 只是让复盘能回答
     '那笔强制卖出是否至少有事件/新闻背书'). CLI 调用 ≤ 1 次/笔.
    """
    try:
        from news_analyzer import collect_news_structured
        return collect_news_structured(
            news_symbols(sell["ticker"]), t,
            window_hours=window_hours, max_items=15,
            source_label=f"postmortem/{sell.get('order_id', '')}")
    except Exception as e:
        return {"items": [], "fetched": 0, "fallback": True,
                "error": str(e)[:200]}


def compute_relative_strength(ticker: str, stop_ts: datetime) -> dict:
    """EVO-20261125-2: 个股 vs 板块 ETF vs SPY 在 T-20..T-0 的累计收益相对强弱.

    纯只读, 不改任何交易路径. review_one 在 live_fetch=True 时调用.
    返回 checkpoints (T-20/T-10/T-5/T-0) + 差值 + 三类 tag.
    板块映射退化或数据不足时返回 status=skipped.

    三类 tag (基于 T-0 时的相对强弱差值, 阈值 ±3%):
      个股独立失败板块仍强  — 板块相对 SPY 尚可, 个股单独下跌 (换马到板块 ETF 值得检验)
      个股和板块一起输SPY  — 板块系统性跑输 SPY, 个股与板块高度同步 (换马无益)
      个股跑输板块>板块跑输SPY — 板块本身跑输 SPY 且个股又在板块内额外跑输
    """
    try:
        import yfinance as yf
        import pandas as pd
        import instrument_registry as ir
    except ImportError as exc:
        return {"proposal": "EVO-20261125-2", "read_only": True,
                "status": "skipped", "reason": f"import error: {exc}"}

    bare = ticker.replace("US.", "")
    sector_etf = ir.sector_etf_for(ticker)
    if sector_etf is None:
        return {
            "proposal": "EVO-20261125-2", "read_only": True,
            "status": "skipped", "ticker": bare,
            "reason": "板块 ETF 映射退化或缺失 (标的本身是板块/index ETF, 或未注册)",
        }

    # 多取约 40 个日历天确保覆盖 20 个交易日 + buffer
    fetch_start = (stop_ts - timedelta(days=40)).date().isoformat()
    fetch_end   = (stop_ts + timedelta(days=2)).date().isoformat()

    closes: dict = {}
    for sym in [bare, sector_etf, "SPY"]:
        try:
            df = yf.Ticker(sym).history(start=fetch_start, end=fetch_end,
                                        interval="1d", auto_adjust=True)
            if df.empty:
                return {"proposal": "EVO-20261125-2", "read_only": True,
                        "status": "skipped", "ticker": bare, "sector_etf": sector_etf,
                        "reason": f"{sym} 价格数据为空"}
            closes[sym] = df["Close"]
        except Exception as exc:
            return {"proposal": "EVO-20261125-2", "read_only": True,
                    "status": "error", "ticker": bare,
                    "reason": f"yfinance {sym}: {str(exc)[:120]}"}

    try:
        df_all = pd.DataFrame(closes).dropna()
    except Exception as exc:
        return {"proposal": "EVO-20261125-2", "read_only": True,
                "status": "error", "ticker": bare,
                "reason": f"数据对齐失败: {exc}"}

    if len(df_all) < 2:
        return {"proposal": "EVO-20261125-2", "read_only": True,
                "status": "skipped", "ticker": bare, "sector_etf": sector_etf,
                "reason": f"对齐后交易日数不足 ({len(df_all)})"}

    # T-0 = 止损日当天或之前最近的可得收盘 (美东日期偏移估算)
    et_date = (stop_ts - timedelta(hours=4)).date().isoformat()
    idx_dates = [d.strftime("%Y-%m-%d") for d in df_all.index]
    t0_iloc: int | None = None
    for i in range(len(idx_dates) - 1, -1, -1):
        if idx_dates[i] <= et_date:
            t0_iloc = i
            break
    if t0_iloc is None:
        return {"proposal": "EVO-20261125-2", "read_only": True,
                "status": "skipped", "ticker": bare,
                "reason": "止损日前无可用收盘数据"}

    # T-20 锚窗口 (最多往前 20 个交易日)
    start_iloc = max(0, t0_iloc - 20)
    window = df_all.iloc[start_iloc: t0_iloc + 1]
    n = len(window)
    if n < 2:
        return {"proposal": "EVO-20261125-2", "read_only": True,
                "status": "skipped", "ticker": bare,
                "reason": f"窗口数据不足 (n={n})"}

    # 累计收益 (% 相对于 anchor = window.iloc[0])
    anchor = window.iloc[0]
    cum_pct = (window / anchor - 1.0) * 100.0

    # 四个采样点: T-20 (anchor) / T-10 / T-5 / T-0
    checkpoints: dict = {}
    for label, days_back in (("T-20", None), ("T-10", 10), ("T-5", 5), ("T-0", 0)):
        if days_back is None:
            # T-20 anchor: 窗口第一点 (cum=0)
            actual_iloc = 0
            actual_days = n - 1
        else:
            actual_days = min(days_back, n - 1)
            actual_iloc = n - 1 - actual_days
        row = cum_pct.iloc[actual_iloc]
        checkpoints[label] = {
            "date":               window.index[actual_iloc].strftime("%Y-%m-%d"),
            "actual_days_before_t0": actual_days,
            "stock_cum_pct":      round(float(row[bare]),       2),
            "sector_cum_pct":     round(float(row[sector_etf]), 2),
            "spy_cum_pct":        round(float(row["SPY"]),      2),
            "stock_vs_sector":    round(float(row[bare])       - float(row[sector_etf]), 2),
            "sector_vs_spy":      round(float(row[sector_etf]) - float(row["SPY"]),      2),
        }

    # 三类 tag (基于 T-0 的差值)
    alpha = checkpoints["T-0"]["stock_vs_sector"]  # 负 = 个股跑输板块
    beta  = checkpoints["T-0"]["sector_vs_spy"]    # 负 = 板块跑输 SPY
    THR = 3.0  # %

    if beta < -THR:
        if abs(alpha) < THR:
            tag = "个股和板块一起输SPY"
            tag_desc = "板块系统性跑输SPY, 个股与板块高度同步; 换马不改善, 应看大盘/宏观"
        else:
            tag = "个股跑输板块>板块跑输SPY"
            tag_desc = "板块本身跑输SPY且个股在板块内额外跑输; 双重负向"
    elif alpha < -THR:
        tag = "个股独立失败板块仍强"
        tag_desc = "板块相对SPY表现尚可, 个股独立下跌; 换马到同板块ETF值得检验"
    else:
        tag = "未显著跑输"
        tag_desc = "止损时点相对强弱不显著"

    return {
        "proposal":            "EVO-20261125-2",
        "read_only":           True,
        "status":              "ok",
        "ticker":              bare,
        "sector_etf":          sector_etf,
        "checkpoints":         checkpoints,
        "tag":                 tag,
        "tag_desc":            tag_desc,
        "threshold_pct":       THR,
        "window_trading_days": n,
        "anchor_date":         window.index[0].strftime("%Y-%m-%d"),
        "t0_date":             window.index[-1].strftime("%Y-%m-%d"),
    }


def shadow_signal_coverage(sell: dict) -> dict:
    """仅展示研究材料状态；缺少可核实历史快照时不推断信号。"""
    return {
        "proposal": "EVO-20261125-1",
        "read_only": True,
        "order_id": sell.get("order_id"),
        "status": "missing",
        "reason": "尚未接入可核实的历史信号快照及预注册研究材料",
        "trading_authorized": False,
    }


def stop_cluster_banner(sell: dict, report: dict | None = None,
                        report_path: Path | None = None) -> dict:
    """EVO-20261206-1: 单笔止损若属于多笔止损聚类, 给一行 banner (只读, 不进 verdict).

    只读 stop_gap_research.run_stop_cluster_attribution 已落盘的报告, 不拉行情、不重算.
    报告缺失/该笔不在报告中/单笔聚类时 banner_text=None, 并写明 status.
    """
    out = {"proposal": "EVO-20261206-1", "read_only": True, "banner_text": None}
    if not classify_sell(sell.get("tag")).endswith("机械止损"):
        return dict(out, status="not_stop")
    if report is None:
        path = Path(report_path or (OUT_DIR / "stop_cluster_attribution.json"))
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return dict(out, status="report_missing")
    oid = str(sell.get("order_id") or "")
    for c in (report or {}).get("clusters") or []:
        if oid not in [str(x) for x in c.get("order_ids") or []]:
            continue
        others = int(c.get("n_stops") or 0) - 1
        base = dict(out, cluster_id=c.get("cluster_id"), start_date=c.get("start_date"),
                    end_date=c.get("end_date"), other_stops=others,
                    common_share=c.get("common_share_mean"), nav_share=c.get("nav_share"))
        if others <= 0:
            return dict(base, status="single_stop")
        share = c.get("common_share_mean")
        explained = f"{share * 100:.0f}%" if isinstance(share, (int, float)) else "未知 (因子数据缺失)"
        return dict(base, status="in_cluster",
                    banner_text=f"同窗口另有 {others} 笔止损，共同因子解释 {explained}")
    return dict(out, status="not_found")


# ── EVO-20261206-2: 尾随止损参考价锚点画像 (只读诊断, 不改止损) ──────────────────
# 判定阈值在开发前写死, 不根据结果回调; 若要改动须另立预注册提案 (且只能更紧, 须用未接触过的 OOS 数据).
ANCHOR_SPIKE_GAIN_ATR = 2.0        # 锚点日涨幅 ≥ 2×ATR20
ANCHOR_SPIKE_GIVEBACK = 0.5        # 且次日回吐 ≥ 50% 的当日涨幅
ANCHOR_ATR_WINDOW = 20
ANCHOR_VOL_WINDOW = 60


def _bar_date(b: dict) -> str:
    return str(b.get("date") or "")[:10]


def compute_anchor_profile(bars: list[dict], entry_date: str, sell_date: str,
                           entry_price: float | None = None,
                           sell_price: float | None = None) -> dict:
    """由日 K 重建尾随止损锚点 (入场至卖出前最高收盘价) 并刻画其形态. 纯函数, 只读.

    bars: [{date, high, low, close, volume}] 升序; 日期为美东交易日.
    锚点取 entry_date <= date < sell_date 内最高收盘 (并列取最早).
    若最高收盘 ≤ 建仓价, 锚点仍是建仓价 (止损线尚未上移) → 标签 entry_anchor, 不算 spike.
    spike_anchor = 涨幅 ≥ 2×ATR20 且次日回吐 ≥ 50%; 其余有完整数据的为 trend_anchor;
    次日数据尚未产生时标签 unclassified (不猜).
    """
    out = {"proposal": "EVO-20261206-2", "read_only": True, "label": None, "status": "ok",
           "spike_rule": {"gain_atr_ge": ANCHOR_SPIKE_GAIN_ATR, "giveback_ge": ANCHOR_SPIKE_GIVEBACK}}
    bars = sorted((b for b in bars or [] if isinstance(b, dict) and _bar_date(b)), key=_bar_date)
    window = [b for b in bars if entry_date <= _bar_date(b) < sell_date
              and isinstance(b.get("close"), (int, float))]
    if not window:
        return dict(out, status="no_bars_in_window")
    anchor = window[0]
    for b in window[1:]:
        if b["close"] > anchor["close"]:
            anchor = b
    out.update(anchor_date=_bar_date(anchor), anchor_close=round(float(anchor["close"]), 4))
    if isinstance(entry_price, (int, float)) and entry_price > 0 and anchor["close"] <= entry_price:
        out.update(label="entry_anchor", anchor_is_entry=True, status="anchor_is_entry_price",
                   anchor_close=round(float(entry_price), 4))
    else:
        out["anchor_is_entry"] = False
        idx = bars.index(anchor)
        prior = bars[:idx]
        if idx < 1 or len(prior) < ANCHOR_ATR_WINDOW + 1:
            out.update(status="insufficient_history", label="unclassified")
        else:
            trs = []
            for i in range(idx - ANCHOR_ATR_WINDOW, idx):
                pc = bars[i - 1]["close"]
                trs.append(max(bars[i]["high"] - bars[i]["low"],
                               abs(bars[i]["high"] - pc), abs(bars[i]["low"] - pc)))
            atr = sum(trs) / len(trs)
            prev_close = bars[idx - 1]["close"]
            gain = anchor["close"] - prev_close
            out["gain_atr_mult"] = round(gain / atr, 3) if atr > 0 else None
            vols = [b.get("volume") for b in bars[max(0, idx - ANCHOR_VOL_WINDOW):idx]
                    if isinstance(b.get("volume"), (int, float))]
            av = anchor.get("volume")
            out["volume_percentile"] = (round(sum(v <= av for v in vols) / len(vols), 3)
                                        if vols and isinstance(av, (int, float)) else None)
            nxt = bars[idx + 1] if idx + 1 < len(bars) else None
            giveback = None
            if nxt is not None and gain > 0:
                giveback = round((anchor["close"] - nxt["close"]) / gain, 3)
            out["next_day_giveback"] = giveback
            if out["gain_atr_mult"] is None:
                out.update(status="atr_zero", label="unclassified")
            elif nxt is None or gain <= 0:
                out.update(status="no_next_day" if nxt is None else "no_gain", label="unclassified")
            elif out["gain_atr_mult"] >= ANCHOR_SPIKE_GAIN_ATR and giveback >= ANCHOR_SPIKE_GIVEBACK:
                out["label"] = "spike_anchor"
            else:
                out["label"] = "trend_anchor"
    # 止损后 T+5 / T+10 (口径同 _trade_postmortem.post_exit_distributions: 卖出价 → 第 N 个交易日收盘)
    returns = {}
    si = next((i for i, b in enumerate(bars) if _bar_date(b) >= sell_date), None)
    if si is not None and isinstance(sell_price, (int, float)) and sell_price > 0:
        for n in (5, 10):
            if si + n < len(bars) and isinstance(bars[si + n].get("close"), (int, float)):
                returns[f"T+{n}"] = round((bars[si + n]["close"] / sell_price - 1) * 100, 3)
    out["returns_pct"] = returns
    return out


def _guard_line_readonly(ticker: str) -> dict | None:
    """只读 stop_line_guard 已落盘的止损线 (供人工核对锚点), 不调用任何写函数."""
    try:
        d = json.loads((SIGNALS / "stop_lines.json").read_text(encoding="utf-8"))
        k = str(ticker or "").upper()
        rec = d.get(k if k.startswith("US.") else f"US.{k}")
        return {"line": rec.get("line"), "kind": rec.get("kind"), "ts": rec.get("ts")} if rec else None
    except (OSError, ValueError, AttributeError):
        return None


def anchor_profile_for(sell: dict, entry_chain: dict | None = None, *, bars: list[dict] | None = None,
                       live_fetch: bool = True) -> dict:
    """EVO-20261206-2: 单笔尾随止损的锚点画像. 非尾随止损 / 数据缺失均显式写 status, 不影响复盘."""
    base = {"proposal": "EVO-20261206-2", "read_only": True, "label": None}
    if "TRAILING" not in str(sell.get("tag") or "").upper():
        return dict(base, status="not_trailing_stop")
    chain = entry_chain or {}
    try:
        ent = datetime.fromisoformat(str(chain.get("entry_ts")).replace("Z", "+00:00"))
        sell_t = datetime.fromisoformat(str(sell["decision_ts"]).replace("Z", "+00:00"))
    except (ValueError, TypeError, KeyError):
        return dict(base, status="entry_missing")
    entry_date = (ent - timedelta(hours=4)).date().isoformat()     # 美东日期 (夏令时近似, 同 closes_after)
    sell_date = (sell_t - timedelta(hours=4)).date().isoformat()
    if bars is None:
        if not live_fetch:
            return dict(base, status="skipped", reason="live_fetch=False")
        try:
            import yfinance as yf
            df = yf.Ticker(str(sell["ticker"]).replace("US.", "")).history(
                start=(ent - timedelta(days=130)).date().isoformat(), interval="1d", auto_adjust=False)
            bars = [{"date": i.strftime("%Y-%m-%d"), "high": float(r["High"]), "low": float(r["Low"]),
                     "close": float(r["Close"]), "volume": float(r["Volume"])} for i, r in df.iterrows()]
        except Exception as exc:
            return dict(base, status=f"fetch_error: {type(exc).__name__}")
    ep = chain.get("entry_price")
    prof = compute_anchor_profile(bars, entry_date, sell_date,
                                  ep if isinstance(ep, (int, float)) else None, sell.get("price"))
    prof["guard_line_readonly"] = _guard_line_readonly(sell.get("ticker"))
    return prof


def summarize_anchor_profiles(rows: list[dict]) -> dict:
    """EVO-20261206-2: 汇总 spike_anchor 占比及两类锚点的止损后 T+5/T+10 分布 (描述性).

    分布复用 _trade_postmortem.post_exit_distributions (同一分位口径, 不足 5 个有效值不显示统计量).
    """
    from _trade_postmortem import post_exit_distributions
    profs = [r.get("anchor_profile") for r in rows or [] if isinstance(r, dict)]
    profs = [p for p in profs if isinstance(p, dict) and p.get("label")]
    counts: dict[str, int] = {}
    for p in profs:
        counts[p["label"]] = counts.get(p["label"], 0) + 1
    classified = counts.get("spike_anchor", 0) + counts.get("trend_anchor", 0)
    dists = {}
    for label in ("spike_anchor", "trend_anchor"):
        tracks = [{"bucket": "cohort", "returns_pct": p.get("returns_pct") or {}}
                  for p in profs if p["label"] == label]
        dists[label] = [r for r in post_exit_distributions(tracks)
                        if r["bucket"] == "cohort" and r["horizon"] in ("T+5", "T+10")]
    return {"proposal": "EVO-20261206-2", "read_only": True, "total": len(profs),
            "counts": counts, "classified": classified,
            "spike_share": round(counts.get("spike_anchor", 0) / classified, 4) if classified else None,
            "distributions": dists,
            "note": "描述性报告; 改变锚点定义须另立预注册提案 (只许更紧、未接触 OOS、训练/样本外方向一致)"}


def review_one(sell: dict, *, ai=None, live_fetch: bool = True,
               oversold_research: dict | None = None) -> dict:
    t = datetime.fromisoformat(sell["decision_ts"].replace("Z", "+00:00"))
    rows = load_log_window(t, BEFORE_H, AFTER_H)
    excerpt = select_excerpt(rows, sell["ticker"])
    news = news_from_cache(sell["ticker"], t) + (news_from_rss(sell["ticker"], t) if live_fetch else [])
    after_log: list[str] = []   # 不再用 log 价格做事后走势 (是日线参考价, 易误读)
    after_closes = closes_after(sell["ticker"], t) if live_fetch else []
    # EVO-20261014-2: 候选新闻结构化拆解 (只入 postmortem, 不回传决策)
    news_structured = (collect_news_structured_for(sell, t)
                        if live_fetch else
                        {"items": [], "fetched": 0, "fallback": None,
                         "skipped": "live_fetch=False"})
    research_evidence = oversold_review_evidence(oversold_research)
    prompt = build_prompt(sell, excerpt, news, after_log, after_closes,
                          research_evidence=research_evidence,
                          news_structured=news_structured)
    if ai is None:
        from ai_prompt import query_ai_cli
        ai = lambda p: query_ai_cli(p, timeout=300, complexity="complex",
                                    caller="trade_postmortem")
    out, status, provider, fb = ai(prompt)
    parsed = parse_ai(out)
    if parsed is None and out:      # 保留原文便于排查 (下次运行会重试)
        try:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            (OUT_DIR / f"raw_failed_{sell['order_id']}.txt").write_text(out, encoding="utf-8")
        except OSError:
            pass
    # EVO-20261115-1: 事件→资产历史方向 banner, '难判断' 复盘必备参照; 无命中仍记空列表
    banners = event_direction_banners(news_structured, sell.get("ticker", ""))
    # EVO-20261123-1: 只读入场链条 (不进 verdict 打分)
    entry_chain = load_entry_chain(sell)
    # EVO-20261125-2: 个股 vs 板块 vs SPY 相对强弱 (live_fetch=False 时跳过)
    relative_strength = (
        compute_relative_strength(sell["ticker"], t)
        if live_fetch else
        {"proposal": "EVO-20261125-2", "read_only": True,
         "status": "skipped", "reason": "live_fetch=False"}
    )
    # EVO-20261129-1: 超卖/反弹 narrative → verdict banner (只读, 不改决策)
    verdict_banners = research_verdict_banners(parsed)
    # EVO-20261206-1: 止损时间聚集 banner (只读已落盘报告; 读取失败不影响复盘)
    try:
        cluster_banner = stop_cluster_banner(sell)
    except Exception as exc:
        cluster_banner = {"proposal": "EVO-20261206-1", "read_only": True, "banner_text": None,
                          "status": f"error: {type(exc).__name__}"}
    # EVO-20261206-2: 尾随止损锚点画像 (只读诊断; 失败不影响复盘)
    try:
        anchor_profile = anchor_profile_for(sell, entry_chain, live_fetch=live_fetch)
    except Exception as exc:
        anchor_profile = {"proposal": "EVO-20261206-2", "read_only": True, "label": None,
                          "status": f"error: {type(exc).__name__}"}
    # EVO-20261213-1: 数据质量时间线 (只读诊断; 失败不影响复盘)
    try:
        dq_timeline = data_quality_timeline_for(
            sell["ticker"], (entry_chain or {}).get("entry_ts"), sell["decision_ts"])
    except Exception as exc:
        dq_timeline = {"proposal": "EVO-20261213-1", "read_only": True, "group": "no_record",
                       "status": f"error: {type(exc).__name__}"}
    return {"order_id": sell["order_id"], "ticker": sell["ticker"], "qty": sell["qty"], "price": sell["price"],
            "data_quality_timeline": dq_timeline,                             # EVO-20261213-1
            "ts": sell["decision_ts"], "tag": sell["tag"], "nature": classify_sell(sell["tag"], sell.get("decision")),
            "provider": provider, "status": status,
            "ok": parsed is not None, "analysis": parsed,
            "evidence_gaps": classify_evidence_gaps(parsed.get("limitations", [])) if parsed else [],
            "material": {"excerpt_lines": len(excerpt), "news_items": len(news), "after_closes": after_closes},
            "news_direct_count": count_news_direct(news),                     # EVO-20261217-2
            "news_structured": news_structured,
            "news_evidence_summary": news_evidence_summary(news_structured),  # EVO-20261029-2
            "event_direction_banner": banners,                                # EVO-20261115-1
            "thesis_alignment": thesis_alignment_for(sell),
            "entry_chain": entry_chain,                                       # EVO-20261123-1
            "shadow_signal_coverage": shadow_signal_coverage(sell),           # EVO-20261125-1
            "relative_strength": relative_strength,                           # EVO-20261125-2
            "research_verdict_banner": verdict_banners,                       # EVO-20261129-1
            "stop_cluster_banner": cluster_banner,                            # EVO-20261206-1
            "anchor_profile": anchor_profile,                                 # EVO-20261206-2
            "oversold_research": research_evidence,
            "reviewed_at": datetime.now(timezone.utc).isoformat()}


ARCHIVE = OUT_DIR / "archive.jsonl"


def cash_sell_record(s: dict) -> dict:
    """补现金卖单: 规则机械执行, 不调 AI, 用固定理由归档."""
    why = s["tag"].strip("[]").replace("REBALANCE CASH", "").strip()
    reason = ("现金为负, 规则 B 卖 SHY/IEI 把现金补回 ≥0 (不借保证金)" if "restore" in why
              else f"规则 A: 买入前现金不足, 先卖 SHY 凑钱 ({why})")
    return {"order_id": s["order_id"], "ticker": s["ticker"], "qty": s["qty"], "price": s["price"],
            "ts": s["decision_ts"], "tag": s["tag"], "nature": "强制调仓·现金纪律", "provider": "rule",
            "ok": True, "reason": reason, "reviewed_at": datetime.now(timezone.utc).isoformat()}


def append_archive(rec: dict, path: Path | None = None) -> bool:
    """按 order_id 去重追加到长期归档 (latest.json 只保留最近 20 份)."""
    path = Path(path or ARCHIVE)
    seen = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                seen.add(str(json.loads(line).get("order_id")))
            except json.JSONDecodeError:
                continue
    if str(rec.get("order_id")) in seen:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return True


def summarize_stop_quotes(records: list[dict], *, incomplete_source: bool = False) -> dict:
    """Fixed latest 20 by broker fill time; no substitution of undated events."""
    from execution_analytics import evidence_time
    stops = [r for r in records if "stop_quotes" in r]
    dated = [(evidence_time(r.get("broker_fill_ts")), r) for r in stops]
    unplaced = sum(ts is None for ts, _ in dated)
    ordered = sorted(((ts, r) for ts, r in dated if ts is not None),
                     key=lambda p: (p[0], str(p[1]["order_id"])), reverse=True)
    selected = [r["stop_quotes"] for _, r in ordered[:20]]
    full = sum(s["quote_coverage"] == "full" for s in selected)
    return {"proposal": "EVO-20261112-1", "scope": "L1 only",
            "stop_orders": len(stops), "missing_broker_time": unplaced,
            "dated_sample": len(selected), "complete_orders": full,
            "incomplete_source": incomplete_source,
            "coverage": full / 20 if len(selected) == 20 and not unplaced and not incomplete_source else None,
            "missing_by_phase": {p: sum(s["phases"][p] != "verified" for s in selected)
                                 for p in ("trigger", "submit", "fill")},
            "trading_authorized": False}


def replay_execution_audit(
    *,
    ledger_path: Path | None = None,
    fees_path: Path | None = None,
    trade_log_path: Path | None = None,
    archive_path: Path | None = None,
    reviewed_path: Path | None = None,
    expected_sells: int = 30,
) -> dict:
    """EVO-20261021-2：离线只读回放，不调用 AI、行情、订单或任何写盘函数。

    最近 expected_sells 笔用于覆盖检验；全部历史卖出用于跟踪止损统计。
    独立传入所有路径即可回放隔离材料，缺失材料明确列出。
    """
    import fill_ledger
    from execution_analytics import (
        CHANGE_DESCRIPTION, evidence_time, sell_cost_breakdown,
        trailing_stop_measurement,
    )

    errors = []

    def read_rows(path):
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError:
            errors.append(f"missing_file:{path}")
            return []
        result = []
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError
                result.append(row)
            except (ValueError, TypeError):
                errors.append(f"invalid_json:{path}:{number}")
        return result

    ledger = Path(ledger_path) if ledger_path is not None else fill_ledger.EXEC_LEDGER_PATH
    fee_file = Path(fees_path) if fees_path is not None else fill_ledger.FEES_PATH
    # 先验证原始文件，避免读取器跳过坏行后仍误报通过。
    read_rows(ledger)
    read_rows(fee_file)
    if ledger_path is None:
        read_rows(fill_ledger.BROKER_HISTORY_PATH)
    trades = read_rows(trade_log_path or SIGNALS / "trade_log.jsonl")
    archives = read_rows(archive_path or ARCHIVE)
    reviewed_file = Path(reviewed_path or REVIEWED)
    try:
        reviewed = json.loads(reviewed_file.read_text(encoding="utf-8"))
        if not isinstance(reviewed, dict):
            raise ValueError
    except (OSError, ValueError, TypeError):
        reviewed = {}
        errors.append(f"missing_or_invalid_reviewed:{reviewed_file}")
    by_trade, by_archive = {}, {}
    for row in trades:
        if row.get("order_id"):
            by_trade.setdefault(str(row["order_id"]), []).append(row)
    for row in archives:
        if row.get("order_id"):
            by_archive.setdefault(str(row["order_id"]), []).append(row)

    evidence = fill_ledger.sell_execution_evidence(ledger_path, fees_path)
    records, groups, trailing = [], {}, []
    unknown_reason = 0
    for original in evidence:
        item = dict(original)
        oid = item["order_id"]
        contexts = by_trade.get(oid, [])
        if len(contexts) > 1:
            item["anomalies"] = list(item["anomalies"]) + ["multiple_trade_contexts"]
        if contexts:
            trade = contexts[-1]
            # trade_log.ts 是决策/日志时间，不能补成真实触发时间。
            for key in ("tag", "reason", "trigger_ts", "confirmed_ts", "stop_line",
                        "trigger_quote", "submit_quote", "window_start_ts",
                        "previous_window_end_ts", "between_window_quotes",
                        "session", "leveraged", "oversold"):
                value = trade.get(key)
                if value is None:
                    continue
                if key in item and item[key] != value:
                    item["anomalies"] = list(item["anomalies"]) + [f"conflicting_trade_context:{key}"]
                else:
                    item[key] = value
        reason = item.get("tag") or item.get("reason")
        if not reason:
            unknown_reason += 1
        reviews = by_archive.get(oid, [])
        successful = [r for r in reviews if r.get("ok") is True]
        if successful:
            review_status, missing_reason = "reviewed", None
        elif reviews:
            review_status, missing_reason = "failed", "归档复盘未成功"
        elif oid in reviewed:
            review_status, missing_reason = "missing", "已复盘索引存在，但缺少成功归档"
        else:
            review_status, missing_reason = "missing", "无复盘归档及成功索引"
        cost = sell_cost_breakdown(item)
        record = {
            "order_id": oid, "ticker": item["ticker"],
            "review_status": review_status, "missing_reason": missing_reason,
            "reason": reason or "unknown",
            "session": item.get("session") or "unknown",
            "leveraged": item.get("leveraged") if isinstance(item.get("leveraged"), bool) else "unknown",
            "oversold": item.get("oversold") if isinstance(item.get("oversold"), bool) else "unknown",
            "cost": cost,
            "sort_ts": item.get("last_fill_ts") or item.get("submitted_ts"),
        }
        if classify_sell(str(reason or "")).endswith("机械止损"):
            from execution_analytics import stop_quote_evidence
            record["stop_quotes"] = stop_quote_evidence(item)
            record["broker_fill_ts"] = (item.get("last_fill_ts")
                                        if item.get("verified_fill_time") else None)
            record["local_observations"] = item.get("stop_observations")
        records.append(record)
        key = json.dumps([record[k] for k in ("reason", "session", "leveraged", "oversold")],
                         ensure_ascii=False)
        group = groups.setdefault(key, {
            "reason": record["reason"], "session": record["session"],
            "leveraged": record["leveraged"], "oversold": record["oversold"],
            "orders": 0, "complete_cost_orders": 0, "known_total_cost_usd": 0.0,
        })
        group["orders"] += 1
        if cost["status"] == "complete":
            group["complete_cost_orders"] += 1
            group["known_total_cost_usd"] += cost["total_cost_usd"]
        if "TRAILING_STOP" in str(reason or "").upper().replace("-", "_"):
            measurement = trailing_stop_measurement(item)
            if cost["anomalies"]:
                measurement["window_extra_loss_usd"] = None
                measurement["status"] = "invalid"
            trailing.append(measurement)
            record["trailing_stop_measurement"] = measurement
            # 不按归档顺序覆盖冲突结论，也不把无判定当成“难判断”。
            verdicts = set()
            for review in successful:
                analysis = review.get("analysis")
                hindsight = analysis.get("hindsight") if isinstance(analysis, dict) else None
                verdict = hindsight.get("verdict") if isinstance(hindsight, dict) else None
                if verdict in ("合理", "不合理", "难判断"):
                    verdicts.add(verdict)
            record["hindsight_verdict"] = (
                next(iter(verdicts)) if len(verdicts) == 1 else "unknown")

    # 时区统一后再排序；无法排序的订单也进入覆盖清单，并阻止验证通过。
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    records.sort(key=lambda r: evidence_time(r["sort_ts"]) or epoch, reverse=True)
    selected = records[:max(0, expected_sells)]
    missing_sort_time = [r["order_id"] for r in records if evidence_time(r["sort_ts"]) is None]
    invalid = [r["order_id"] for r in records if r["cost"]["anomalies"]]
    coverage_ok = (
        expected_sells > 0 and len(selected) == expected_sells
        and all(r["review_status"] == "reviewed" or r["missing_reason"] for r in selected)
    )
    return {
        "proposal": "EVO-20261021-2",
        "stop_quote_audit": summarize_stop_quotes(records, incomplete_source=bool(errors or unknown_reason)),
        "change": {"description": CHANGE_DESCRIPTION},
        "read_only": True,
        "validation_passed": coverage_ok and not errors and not invalid and not missing_sort_time,
        "coverage": {
            "expected": expected_sells, "found": len(selected), "complete": coverage_ok,
            "reviewed": sum(r["review_status"] == "reviewed" for r in selected),
            "records": selected,
        },
        "all_sell_count": len(records),
        "groups": list(groups.values()),
        "all_historical_trailing_stops": trailing,
        "trailing_stop_records": [
            r for r in records if "trailing_stop_measurement" in r
        ],
        "trailing_stop_summary": {
            "orders": len(trailing),
            "unknown_sell_reason_orders": unknown_reason,
            "historical_classification_complete": unknown_reason == 0 and not errors,
            "window_extra_loss_usd": None,
            "known_window_extra_loss_orders": 0,
            "unknown_window_extra_loss_orders": len(trailing),
            "reason": "不能将止损线至成交价偏离直接认定为窗口检查造成的额外损失",
        },
        "invalid_orders": invalid,
        "unknown_order_times": missing_sort_time,
        "source_errors": errors,
        "publication_authorized": False,
    }


def trailing_stop_coverage_attribution(records: list[dict], *, expected: int = 30) -> dict:
    """统计最近 N 笔止损材料缺失与既有事后判定的关联，不推断因果。"""
    if not isinstance(expected, int) or isinstance(expected, bool) or expected <= 0:
        raise ValueError("expected 必须是正整数")
    from execution_analytics import evidence_time

    epoch = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(
        records,
        key=lambda r: (evidence_time(r.get("sort_ts")) or epoch,
                       str(r.get("order_id") or "")),
        reverse=True,
    )
    unknown_times = [r.get("order_id") for r in ordered
                     if evidence_time(r.get("sort_ts")) is None]
    ids = [str(r.get("order_id") or "") for r in ordered]
    identities_verified = bool(ids) and all(ids) and len(ids) == len(set(ids))
    selected = ordered[:expected]
    missing_counts, associations, output = {}, {}, []

    def missing_fields(value, prefix):
        """保留两个既有分析器返回的缺失字段；缺失格式无法识别时显式降级。"""
        if not isinstance(value, dict):
            return [prefix + ".unknown"]
        missing = value.get("missing")
        if missing is None:
            missing = value.get("missing_fields")
        if missing is None:
            missing = value.get("missing_evidence")
        if missing is None:
            return [prefix + ".missing_metadata_unknown"]
        if isinstance(missing, dict):
            return [prefix + "." + str(k) for k, v in missing.items() if v]
        if isinstance(missing, (list, tuple, set)):
            return [prefix + "." + str(k) for k in missing]
        return [prefix + ".missing_metadata_unknown"]

    for row in selected:
        cost = row.get("cost")
        measurement = row.get("trailing_stop_measurement")
        missing = sorted(set(missing_fields(cost, "cost")
                             + missing_fields(measurement, "trailing_stop")))
        verdict = row.get("hindsight_verdict")
        if verdict not in ("合理", "不合理", "难判断"):
            verdict = "unknown"
        for field in missing:
            missing_counts[field] = missing_counts.get(field, 0) + 1
            group = associations.setdefault(field, {
                "orders_with_missing": 0, "judged": 0, "hard_to_judge": 0,
            })
            group["orders_with_missing"] += 1
            if verdict != "unknown":
                group["judged"] += 1
                if verdict == "难判断":
                    group["hard_to_judge"] += 1
        output.append({
            "order_id": row.get("order_id"), "ticker": row.get("ticker"),
            "sort_ts": row.get("sort_ts"), "hindsight_verdict": verdict,
            "cost": cost if isinstance(cost, dict) else "unknown",
            "trailing_stop_measurement": (
                measurement if isinstance(measurement, dict) else "unknown"),
            "missing": missing,
            # 现有材料未证明四类成本可独立分离，不给出主因。
            "components": {
                "gap": "unknown", "detection_lag": "unknown",
                "fill_slippage": "unknown", "spread": "unknown",
            },
            "primary_cause": "unknown",
        })
    for group in associations.values():
        group["hard_to_judge_rate"] = (
            group["hard_to_judge"] / group["judged"] if group["judged"] else None)
    judged = sum(r["hindsight_verdict"] != "unknown" for r in output)
    hard = sum(r["hindsight_verdict"] == "难判断" for r in output)
    return {
        "proposal": "EVO-20261105-2", "read_only": True,
        "selection": "按已有成交时间降序选择最近 N 笔 TRAILING_STOP",
        "expected": expected, "found": len(output),
        "selection_verified": (
            len(output) == expected and not unknown_times and identities_verified),
        "unknown_order_times": unknown_times,
        "identities_verified": identities_verified,
        "missing_field_counts": missing_counts,
        "missing_field_associations": associations,
        "hindsight": {
            "judged": judged, "unknown": len(output) - judged,
            "hard_to_judge": hard,
            "hard_to_judge_rate": hard / judged if judged else None,
            "denominator": "有效事后判定订单数",
        },
        "records": output,
        "interpretation": "缺失字段与事后判定仅作描述性关联，不代表因果。",
        "publication_authorized": False,
    }


def replay_trailing_stop_coverage(*, expected: int = 30, **paths) -> dict:
    """复用已有只读回放；不写归档、行情、成交或交易状态。"""
    audit = replay_execution_audit(expected_sells=expected, **paths)
    report = trailing_stop_coverage_attribution(
        audit["trailing_stop_records"], expected=expected)
    report["source_errors"] = audit["source_errors"]
    if audit["source_errors"] or audit["unknown_order_times"]:
        report["selection_verified"] = False
    report["selection_limitation"] = (
        "无法排序的卖出可能属于止损；缺失或错误的源文件也会使选择无法核实")
    # EVO-20261213-1: 只读附加数据质量四分组; 失败不影响既有字段
    try:
        entry_ts = {}
        for rv in load_review_archive():
            chain = rv.get("entry_chain") if isinstance(rv, dict) else None
            if isinstance(chain, dict) and rv.get("order_id") is not None:
                entry_ts[str(rv["order_id"])] = chain.get("entry_ts")
        report["data_quality_groups"] = summarize_data_quality_groups(
            report.get("records") or [], entry_ts)
    except Exception as exc:
        report["data_quality_groups"] = {
            "proposal": "EVO-20261213-1", "read_only": True,
            "error": f"数据质量分组失败：{type(exc).__name__}"}
    # EVO-20261220-1: 只读附加事后标签 (T+10 到齐才算; 不改 hindsight_verdict); 失败不影响既有字段
    try:
        report["post_exit_label_summary"] = summarize_post_exit_labels(
            report.get("records") or [], load_review_archive())
    except Exception as exc:
        report["post_exit_label_summary"] = {
            "proposal": "EVO-20261220-1", "read_only": True,
            "error": f"事后标签失败：{type(exc).__name__}"}
    return report


def summarize_post_exit_labels(records: list[dict], archive: list[dict]) -> dict:
    """EVO-20261220-1: 逐笔 post_exit_label + 与 AI 结论的交叉表 (只读, 不修改入参)."""
    from _trade_postmortem import post_exit_label, post_exit_label_crosstab
    by_oid = {str(a.get("order_id")): a for a in archive or [] if isinstance(a, dict)}
    tracks = []
    for oid, a in by_oid.items():
        prof = a.get("anchor_profile")
        tracks.append({"order_id": oid, "returns_pct":
                       prof.get("returns_pct") if isinstance(prof, dict) else None})
    rows = []
    for rec in records:
        a = by_oid.get(str(rec.get("order_id")), {})
        chain = a.get("entry_chain") if isinstance(a.get("entry_chain"), dict) else {}
        merged = {"order_id": rec.get("order_id"), "cost": rec.get("cost"),
                  "price": a.get("price"), "entry_price": chain.get("entry_price"),
                  "initial_stop": chain.get("initial_stop")}
        rows.append({"order_id": rec.get("order_id"),
                     "hindsight_verdict": rec.get("hindsight_verdict"),
                     "post_exit_label": post_exit_label(merged, tracks)})
    complete = sum(r["post_exit_label"]["status"] == "complete" for r in rows)
    return {"proposal": "EVO-20261220-1", "read_only": True, "n": len(rows),
            "complete": complete, "rows": rows,
            "crosstab": post_exit_label_crosstab(rows),
            "note": "诊断标签; 不覆盖 hindsight_verdict, 改规则须另立预注册 OOS 提案"}


LEVERAGED_ETFS = {"TQQQ", "SOXL", "SQQQ", "SOXS", "MULL", "UPRO", "SPXL", "LABU", "FNGU"}


def stop_rule_live_rows(archive: list[dict]) -> list[dict]:
    """EVO-20261221-1: 从复盘归档取已回填 T+10 的机械止损样本 (TRAILING 止损; 成本异常不计)。

    T+10 取 anchor_profile.returns_pct['T+10'] (卖出价 → 第 10 个交易日收盘, 单位 %), 未到期的不入样本。
    """
    rows = []
    for a in archive or []:
        if not isinstance(a, dict) or "TRAILING" not in str(a.get("tag") or "").upper():
            continue
        prof = a.get("anchor_profile")
        ret = (prof.get("returns_pct") or {}).get("T+10") if isinstance(prof, dict) else None
        if not isinstance(ret, (int, float)) or isinstance(ret, bool):
            continue
        dq = a.get("data_quality_timeline")
        tk = str(a.get("ticker") or "").upper().replace("US.", "")
        rows.append({"order_id": a.get("order_id"), "ticker": tk, "t10_ret_pct": float(ret),
                     "anchor": (prof.get("label") or "unclassified"),
                     "leveraged": tk in LEVERAGED_ETFS,
                     "dq_group": (dq.get("group") if isinstance(dq, dict) else None) or "no_record"})
    return rows


def build_stop_rule_scorecard(archive: list[dict] | None = None, baseline: dict | None = None) -> dict:
    """EVO-20261221-1: 实盘机械止损成绩单 (只读; 不改止损参数)。baseline 缺省读 backtest_verdicts。"""
    import backtest_verdicts as bv
    if baseline is None:
        baseline = bv.read_stop_rule_baseline()
    if archive is None:
        archive = load_review_archive()
    return bv.evaluate_stop_rule_scorecard(stop_rule_live_rows(archive), baseline)


def publish_stop_rule_scorecard(archive: list[dict] | None = None) -> dict:
    """计算成绩单并把结果写入 verdict 的 live_followup (仅当基准已存在; 否则只返回结果)。"""
    import backtest_verdicts as bv
    card = build_stop_rule_scorecard(archive)
    if bv.read_stop_rule_baseline() is not None:
        bv.update_live_followup(bv.STOP_RULE_SCORECARD_NAME, dict(card, updated_at=datetime.now(timezone.utc).isoformat()))
    return card


def data_quality_timeline_for(ticker: str, entry_ts, stop_ts, *,
                              history_path: Path | None = None) -> dict:
    """EVO-20261213-1: 单笔止损的数据质量时间线 (只读; 入场时间缺失 → no_record)."""
    from data_quality import replay_quality_timeline
    if entry_ts in (None, "", "missing"):
        return {"proposal": "EVO-20261213-1", "read_only": True, "ticker": ticker,
                "entry_state": None, "holding_states": [], "timeline": [],
                "group": "no_record", "reason": "entry_ts_missing"}
    return replay_quality_timeline(ticker, entry_ts, stop_ts, history_path=history_path)


def summarize_data_quality_groups(records: list[dict], entry_ts_by_order: dict, *,
                                  history_path: Path | None = None) -> dict:
    """止损按数据质量四分组汇总: 每笔唯一归组, 无记录占比单列.

    各组给出 hindsight_verdict 分布与止损成交偏离 (deviation_bps) 均值。
    只描述关联, 不改任何交易规则。
    """
    from data_quality import DQ_GROUPS
    groups = {g: {"orders": 0, "verdicts": {}, "deviation_bps_known": 0,
                  "deviation_bps_avg": None, "order_ids": []} for g in DQ_GROUPS}
    devs: dict[str, list[float]] = {g: [] for g in DQ_GROUPS}
    for row in records:
        oid = str(row.get("order_id"))
        meas = row.get("trailing_stop_measurement")
        tl = data_quality_timeline_for(
            row.get("ticker", ""), entry_ts_by_order.get(oid), row.get("sort_ts"),
            history_path=history_path)
        g = groups[tl["group"]]
        g["orders"] += 1
        g["order_ids"].append(oid)
        v = row.get("hindsight_verdict") or "unknown"
        g["verdicts"][v] = g["verdicts"].get(v, 0) + 1
        dev = meas.get("deviation_bps") if isinstance(meas, dict) else None
        if isinstance(dev, (int, float)) and not isinstance(dev, bool):
            devs[tl["group"]].append(float(dev))
    for name, vals in devs.items():
        groups[name]["deviation_bps_known"] = len(vals)
        groups[name]["deviation_bps_avg"] = sum(vals) / len(vals) if vals else None
    total = len(records)
    return {
        "proposal": "EVO-20261213-1", "read_only": True, "total": total,
        "groups": groups,
        "no_record_rate": groups["no_record"]["orders"] / total if total else None,
        "entry_critical_nonempty": groups["entry_critical"]["orders"] > 0,
        "interpretation": ("entry_critical 非空 → allow_new_risk 门可能有绕过路径, 应另开提案; "
                           "turned_critical_in_hold 集中 → 数据修复优先持仓标的。仅描述关联, 不代表因果。"),
        "trading_authorized": False,
    }


def replay_execution_evidence_metrics(
    *, ledger_path: Path | None = None, fees_path: Path | None = None,
    market_by_order: dict | None = None,
) -> dict:
    """EVO-20261104-2：固定最近30笔权威卖出，只读，不补行情、不改复盘。

    直接使用权威读取器的量价、增量及拆股口径；未识别字段明确缺失，
    不以 trade_log、计划估算或自建累计成交算法补齐。无法排序的订单
    保留在 unknown_order_times，并阻止声称最近30笔选择已核实。
    """
    import fill_ledger
    from execution_analytics import (
        evidence_time, execution_evidence_metrics, execution_evidence_coverage,
    )

    evidence = fill_ledger.sell_execution_evidence(ledger_path, fees_path)
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    rows = sorted(
        evidence,
        key=lambda r: (
            evidence_time(r.get("last_fill_ts")) or epoch,
            str(r.get("order_id") or ""),
        ),
        reverse=True,
    )
    unknown_times = [
        r.get("order_id") for r in rows
        if evidence_time(r.get("last_fill_ts")) is None
    ]
    ids = [str(r.get("order_id") or "") for r in rows]
    identities_verified = all(ids) and len(ids) == len(set(ids))
    market_by_order = market_by_order or {}
    records = [
        execution_evidence_metrics(
            row, market_by_order.get(str(row.get("order_id"))))
        for row in rows[:30]
    ]
    report = execution_evidence_coverage(records)
    report.update({
        "proposal": "EVO-20261104-2",
        "read_only": True,
        "selection": "权威sell_execution_evidence全部订单按last_fill_ts降序，固定最近30笔",
        "selection_verified": not unknown_times and identities_verified,
        "unknown_order_times": unknown_times,
        "identities_verified": identities_verified,
        "all_sell_count": len(rows),
        "records": records,
        "hindsight_policy": "不读取、覆盖或改写历史事后结论",
    })
    return report


def reconcile_sell_reviews(sells: list[dict], reviews: list[dict],
                           reviewed: dict | None = None) -> dict:
    """按卖出订单对账；成交行映射保留，不把复盘成功等同于已有判定。"""
    reviewed = reviewed or {}
    groups, by_order = {}, {}
    unidentified = []
    for number, sell in enumerate(sells, 1):
        oid = sell.get("order_id")
        if oid is None or str(oid).strip() == "":
            # 缺少标识时不能猜测两行属于同一订单。
            key = f"missing_order_id:{number}"
            unidentified.append(key)
        else:
            key = str(oid)
        groups.setdefault(key, []).append(dict(sell))
    for review in reviews:
        oid = review.get("order_id")
        if oid is not None:
            by_order.setdefault(str(oid), []).append(review)

    categories = dict.fromkeys(("合理", "不合理", "难判断"), 0)
    states, missing_reasons, records = {}, {}, []
    for oid, rows in groups.items():
        candidates = by_order.get(oid, [])
        # 不以追加顺序覆盖人工或历史结论；冲突时明确等待核实。
        verdicts = set()
        for review in candidates:
            analysis = review.get("analysis")
            hindsight = analysis.get("hindsight") if isinstance(analysis, dict) else None
            verdict = hindsight.get("verdict") if isinstance(hindsight, dict) else None
            if review.get("ok") is True and verdict in categories:
                verdicts.add(verdict)
        verdict = None
        if oid in unidentified:
            state, reason = "证据不足", "成交行缺少订单标识，无法关联复盘"
        elif len({r.get("ticker") for r in rows}) > 1:
            state, reason = "证据不足", "同一订单标识对应多个标的，需核实映射"
        elif len(verdicts) > 1:
            state, reason = "证据不足", "同一订单存在冲突判定，保留原文等待核实"
        elif verdicts:
            verdict = next(iter(verdicts))
            state, reason = "已判定", None
            categories[verdict] += 1
        elif any(r.get("ok") is True for r in candidates):
            state, reason = "证据不足", "复盘已归档，但无有效事后判定（含机械现金归档）"
        elif candidates:
            state, reason = "处理失败", "存在失败复盘记录，尚无有效判定"
        elif oid in reviewed:
            state, reason = "证据不足", "已复盘索引存在，但缺少可核实的归档判定"
        else:
            state, reason = "未完成", "无复盘记录"
        states[state] = states.get(state, 0) + 1
        if reason:
            missing_reasons[reason] = missing_reasons.get(reason, 0) + 1
        records.append({
            "order_id": oid, "ticker": rows[0].get("ticker"),
            "verdict": verdict, "processing_status": state,
            "missing_reason": reason, "source_rows": rows,
            "review_records": len(candidates),
        })
    total = len(records)
    judged = sum(categories.values())
    return {
        "unit": "卖出订单（order_id）；缺少标识的源行单列，订单总数待核实",
        "mapping": "同一 order_id 的多行成交映射到一笔订单判定；不累加成交行中的数量",
        "source_rows": len(sells), "total": total,
        "judged": judged, "unjudged": total - judged,
        "coverage": judged / total if total else None,
        "reasonable_rate": categories["合理"] / judged if judged else None,
        "reasonable_rate_denominator": "已判定订单数（含难判断）；未判定不进入分母",
        "categories": categories, "processing_states": states,
        "missing_reasons": missing_reasons, "records": records,
        "unidentified_rows": unidentified,
        "identities_verified": not unidentified,
        "balanced": total == judged + sum(
            r["verdict"] is None for r in records),
    }


def load_review_archive(path: Path | None = None) -> list[dict]:
    """只读归档；坏行明确报错，避免静默丢失后误报覆盖完整。"""
    path = Path(path or ARCHIVE)
    if not path.exists():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError(f"复盘归档第 {number} 行不是对象")
        rows.append(row)
    return rows


def replay_cash_attribution(
    *, trade_log_path: Path, evidence_path: Path, expected_sells: int = 6,
) -> dict:
    """EVO-20261022-1：独立离线研究报告，不写归档、索引或交易状态。

    开发前固定验收：六笔逐笔有证据链或缺失清单；完整记录残差不超过
    币种最小记账单位；正式报告仍须另行完成连续十个交易日前向核对。
    这里不接入 run，避免自动归档把旧的固定理由当作已完成资金归因。
    """
    from _broker_history_reconcile import read_cash_evidence
    from portfolio_analytics import cash_event_attribution

    errors, trades = [], {}
    try:
        lines = Path(trade_log_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
        errors.append("缺失历史交易日志")
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError
            if "REBALANCE CASH" not in str(row.get("tag") or "").upper():
                continue
            if row.get("side") not in (None, "SELL"):
                continue
            oid = str(row.get("order_id") or "")
            if not oid:
                raise ValueError
            if oid in trades and trades[oid][0] != row:
                errors.append(f"现金卖出决策冲突:{oid}")
            trades[oid] = (row, f"{Path(trade_log_path).name}:{number}")
        except (ValueError, TypeError):
            errors.append(f"历史交易日志格式错误:{number}")

    loaded = read_cash_evidence(evidence_path)
    errors.extend(loaded["errors"])
    materials = {}
    for row in loaded["rows"]:
        oid = str(row.get("order_id") or "")
        if not oid:
            errors.append("现金材料缺失订单号")
        elif oid in materials:
            errors.append(f"现金材料包重复:{oid}")
        else:
            materials[oid] = row

    records = []
    for oid, (trade, ref) in sorted(trades.items()):
        material = dict(materials.get(oid) or {})
        material["order_id"] = oid
        # 只接受决策日志时间，不以成交时间或当前账户状态替代。
        if material.get("decision_ts") not in (None, trade.get("ts")):
            errors.append(f"材料与决策时间冲突:{oid}")
        material["decision_ts"] = trade.get("ts")
        record = cash_event_attribution(material)
        record["decision_source"] = ref
        record["tag"] = trade.get("tag")
        if oid not in materials:
            record["missing_evidence"].append("缺失该笔历史资金材料包")
        records.append(record)

    return {
        "proposal": "EVO-20261022-1", "read_only": True,
        "acceptance": {
            "expected_historical_sells": expected_sells,
            "residual_limit": "账户币种最小记账单位",
            "forward_required_trading_days": 10,
            "no_new_trigger_policy": "仅验收核算功能，不宣称归因有效性",
        },
        "coverage": {
            "found": len(records),
            "complete": expected_sells == 6 and len(records) == expected_sells,
        },
        "records": records, "source_errors": errors,
        "historical_accounting_passed": (
            expected_sells == 6 and len(records) == expected_sells and not errors
            and all(not r["missing_evidence"] and not r["anomalies"]
                    and len(r["intervals"]) == 2
                    and all(i["accounting_passed"] for i in r["intervals"])
                    for r in records)
        ),
        "forward_validation": {
            "status": "待连续十个交易日只读前向核对",
            "attribution_effectiveness_validated": False,
        },
        "publication_authorized": False,
    }

def run(days: int = LOOKBACK_DAYS, *, ai=None, live_fetch: bool = True,
        oversold_research: dict | None = None) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    reviewed = json.loads(REVIEWED.read_text(encoding="utf-8")) if REVIEWED.exists() else {}
    window_end = datetime.now(timezone.utc)
    sells = collect_sells(days)
    done, mechanical = [], []
    attempted = set()
    for s in sells:
        oid = s.get("order_id")
        if oid is None or str(oid).strip() == "":
            continue
        oid = str(oid)
        if oid in attempted:
            continue
        attempted.add(oid)
        if s["mechanical_cash"]:
            rec = cash_sell_record(s)
            mechanical.append(rec)
            append_archive(rec, ARCHIVE)
            continue
        if str(s["order_id"]) in reviewed:
            continue
        try:
            r = review_one(s, ai=ai, live_fetch=live_fetch,
                           oversold_research=oversold_research)
        except Exception as exc:
            # 单笔处理失败仍进入对账，不阻断其余卖出；不改变交易行为。
            r = {"order_id": s["order_id"], "ticker": s["ticker"],
                 "ok": False, "analysis": None, "provider": None,
                 "status": f"复盘处理异常：{type(exc).__name__}"}
        print(f"[postmortem] {s['ticker']} {s['order_id']} ok={r['ok']} provider={r['provider']} status={str(r['status'])[:80]}")
        if r["ok"]:
            day = r["ts"][:10]
            (OUT_DIR / f"{day}_{r['ticker'].replace('US.', '')}_{r['order_id']}.json").write_text(
                json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
            reviewed[str(s["order_id"])] = r["reviewed_at"]
            append_archive(r, ARCHIVE)
        done.append(r)
    REVIEWED.write_text(json.dumps(reviewed, ensure_ascii=False, indent=1), encoding="utf-8")
    # latest: 最近 20 份成功复盘
    files = sorted(OUT_DIR.glob("20*_*.json"), reverse=True)[:20]
    latest = {"generated_at": datetime.now(timezone.utc).isoformat(),
              "reviews": [json.loads(f.read_text(encoding="utf-8")) for f in files],
              "mechanical_cash_sells": mechanical[:20],
              "last_run": {"new": sum(1 for r in done if r["ok"]), "failed": sum(1 for r in done if not r["ok"])}}
    try:
        coverage = reconcile_sell_reviews(
            sells, load_review_archive() + done + mechanical, reviewed)
        coverage["scope"] = {
            "requested_since_utc": (window_end - timedelta(days=days)).isoformat(),
            "collection_started_at_utc": window_end.isoformat(),
            "collection_finished_at_utc": datetime.now(timezone.utc).isoformat(),
            "selection": "collect_sells：近 days 天，statement_rows(n=500) 后筛选 SELL",
            "limit": 500,
            "completeness": "未核实：源读取有 500 行上限，不能据此声称窗口全量",
            "latest_display_limit": 20,
            "comparison": "latest 的最近20份展示与本窗口订单总数不可直接相减",
            "historical_30_vs_24": "待使用同一窗口原始材料核实；不得预设差额原因",
        }
        latest["sell_review_coverage"] = coverage
    except (OSError, ValueError, TypeError) as exc:
        latest["sell_review_coverage"] = {
            "error": f"对账材料读取失败：{type(exc).__name__}",
            "coverage": None,
        }
    # 只追加独立展示；不回写历史归档、不把证据完整性传给AI或事后判定。
    try:
        latest["execution_evidence_report"] = replay_execution_evidence_metrics()
    except Exception as exc:
        latest["execution_evidence_report"] = {
            "proposal": "EVO-20261104-2", "read_only": True,
            "data_completeness": "unknown", "validation_passed": False,
            "publication_authorized": False,
            "error": f"权威成交证据读取失败：{type(exc).__name__}",
        }
    # 仅在现有复盘展示中附加只读统计，不改历史归档或事后判定。
    try:
        latest["trailing_stop_coverage_attribution"] = replay_trailing_stop_coverage()
    except Exception as exc:
        latest["trailing_stop_coverage_attribution"] = {
            "proposal": "EVO-20261105-2", "read_only": True,
            "selection_verified": False, "publication_authorized": False,
            "error": f"止损证据读取失败：{type(exc).__name__}",
        }
    # EVO-20261221-1: 机械止损实盘成绩单 (只读; 失败不影响复盘)
    try:
        latest["stop_rule_scorecard"] = publish_stop_rule_scorecard()
    except Exception as exc:
        latest["stop_rule_scorecard"] = {"proposal": "EVO-20261221-1", "read_only": True,
                                         "status": "error", "error": type(exc).__name__}
    LATEST.write_text(json.dumps(latest, ensure_ascii=False, indent=1), encoding="utf-8")
    return latest


def _main():
    import traceback
    log = LOGS / "trade_postmortem_last.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "w", encoding="utf-8") as fh:
        class Tee:
            def write(self, s):
                fh.write(s); fh.flush()
            def flush(self):
                fh.flush()
        sys.stdout = sys.stderr = Tee()
        try:
            days = int(sys.argv[1]) if len(sys.argv) > 1 else LOOKBACK_DAYS
            res = run(days)
            print("done", res["last_run"])
            return 0
        except Exception:
            traceback.print_exc()
            return 1


if __name__ == "__main__":
    sys.exit(_main())
