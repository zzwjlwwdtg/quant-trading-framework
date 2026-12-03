"""STOP 拒单和保护配置的离线只读监控；不查询券商，不影响交易。"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
JST = timezone(timedelta(hours=9))
HERE = Path(__file__).resolve().parent
STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(.*)$")
FAIL = re.compile(r"\[trader\] STOP (FAIL|EXC)\s+(\S+)(?:\s+@\s+([\d.]+))?:\s*(.*)$")
ARMED = re.compile(r"\[trader\] (\S+) broker stop unavailable; armed software stop at \$([\d.]+)")


def instant(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone(UTC) if dt.utcoffset() is not None else None
    except (ValueError, TypeError):
        return None


def number(value):
    try:
        n = float(value)
        return n if not isinstance(value, bool) and math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def fresh(ts, now, max_age_seconds):
    dt = instant(ts)
    return dt is not None and 0 <= (now - dt).total_seconds() <= max_age_seconds


def parse_events(log_files, *, start, end):
    """固定起止区间，保留坏行分母；轮转/重复日志按事件内容去重。"""
    start, end = instant(start), instant(end)
    if start is None or end is None or start > end:
        raise ValueError("回放起止时间必须带时区且有序")
    events, armed, bad, errors = {}, [], [], []
    risk_monitor_evidence = None
    total, candidates, parsed = 0, 0, 0
    for file in sorted(map(Path, log_files)):
        try:
            with file.open(encoding="utf-8", errors="replace") as handle:
                for lineno, line in enumerate(handle, 1):
                    total += 1
                    ref = f"{file.name}:{lineno}"
                    candidate = "[trader]" in line and ("STOP FAIL" in line or "STOP EXC" in line)
                    stamp = STAMP.match(line)
                    try:
                        ts = datetime.strptime(stamp[1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST).astimezone(UTC) if stamp else None
                    except ValueError:
                        ts = None
                    if ts is not None and not start <= ts <= end:
                        continue
                    if ts is not None and "[risk-monitor]" in line:
                        record = {"ts": ts.isoformat(), "source": ref, "message": line.strip(),
                                  "proves_current_polling_health": False}
                        if risk_monitor_evidence is None or record["ts"] > risk_monitor_evidence["ts"]:
                            risk_monitor_evidence = record
                    if candidate:
                        candidates += 1
                        match = FAIL.search(line)
                        stop = number(match[3]) if match and match[3] else None
                        if ts is None or match is None or (match[1] == "FAIL" and (stop is None or stop <= 0)):
                            bad.append({"source": ref, "reason": "拒单行缺有效时间、标的或止损价"})
                            continue
                        parsed += 1
                        key = (ts.isoformat(), match[1], match[2], stop, match[4].strip())
                        event_id = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:24]
                        if event_id in events:
                            events[event_id]["sources"].append(ref)
                            continue
                        events[event_id] = {
                            "event_id": event_id, "ts": ts.isoformat(), "kind": match[1],
                            "ticker": match[2], "stop_price": stop, "message": match[4].strip(),
                            "sources": [ref], "software_armed_at_event": False,
                        }
                    match = ARMED.search(line)
                    if match and ts is not None:
                        armed.append((ts.isoformat(), match[1], number(match[2]), ref))
        except OSError as exc:
            errors.append({"source": file.name, "error": type(exc).__name__})
    # 同秒同标的同价的配置日志只证明配置，不证明轮询有效或仓位仍在。
    for event in events.values():
        matches = [r for r in armed if r[0] == event["ts"] and r[1] == event["ticker"] and (event["stop_price"] is None or r[2] == event["stop_price"])]
        event["software_armed_at_event"] = bool(matches)
        event["armed_sources"] = [r[3] for r in matches]
    return {
        "events": sorted(events.values(), key=lambda row: (row["ts"], row["event_id"])),
        "coverage": {"total_lines": total, "candidate_lines": candidates, "parsed_lines": parsed,
                     "unique_events": len(events), "parse_rate": parsed / candidates if candidates else None},
        "unparsed": bad, "source_errors": errors,
        "risk_monitor_evidence": risk_monitor_evidence,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
    }


def protection_rows(state, positions, *, state_observed_at, now, max_age_seconds=300):
    """配置状态与保护有效性分开。没有带时间的持仓证据不推断当前敞口。"""
    now = instant(now)
    if now is None or number(max_age_seconds) is None or max_age_seconds <= 0:
        raise ValueError("需要当前UTC时间和正的展示新鲜度窗口")
    if not isinstance(state, dict) or not isinstance(positions, dict):
        return []
    source_time = positions.get("observed_at")
    position_fresh = positions.get("moomoo_ok") is True and fresh(source_time, now, max_age_seconds)
    state_fresh = fresh(state_observed_at, now, max_age_seconds)
    grouped = {}
    for position in positions.get("positions") or []:
        if isinstance(position, dict) and position.get("ticker"):
            grouped.setdefault(str(position["ticker"]), []).append(position)
    tickers = set(grouped) | {str(t) for t in state if not str(t).startswith("__")}
    result = []
    for ticker in sorted(tickers):
        config = state.get(ticker)
        config = config if isinstance(config, dict) else {}
        mode = config.get("protective_stop_mode")
        rows = grouped.get(ticker, [])
        qty = number(rows[0].get("qty")) if len(rows) == 1 else None
        authoritative = (position_fresh and len(rows) == 1
                         and rows[0].get("source") in ("moomoo_live", "moomoo_manual")
                         and qty is not None and qty >= 0)
        reasons, status = [], "unknown"
        if not authoritative:
            reasons.append("持仓缺失、过期、重复或无带时间的券商来源")
        elif qty == 0:
            status = "flat"
        elif not state_fresh:
            reasons.append("保护配置快照过期或时间未知")
        elif mode == "software_triggered":
            status = "software_triggered"
        elif mode in ("software", "broker") and (number(config.get("protective_stop_price")) or 0) > 0:
            if mode != "broker" or config.get("protective_stop_order_id"):
                status = mode
            else:
                reasons.append("缺券商保护单编号")
        elif mode == "unprotected":
            status = "unprotected"
        else:
            reasons.append("缺可核实的保护配置，不能据此断言裸仓")
        result.append({
            "ticker": ticker, "status": status, "configured_mode": mode,
            "position_qty": qty if authoritative else None, "position_observed_at": source_time,
            "state_observed_at": state_observed_at, "stop_price": number(config.get("protective_stop_price")),
            "configuration_updated_at": config.get("protective_stop_updated_utc"),
            "protection_effectiveness": "unknown", "unknown_reasons": reasons,
        })
    return result


# ---------- EVO-20261203-1: 券商侧有效保护单覆盖核验 (只读) ----------
# 前次 EVO-20261202-1 失败原因: ① CLI OAuth 过期; ② 兜底开发缺订单字段语义;
# ③ 重试改动在新增行写入账户 ID 常量被拦截. 本实现只消费 _account_snapshot 已落盘的
# 持仓/订单快照, 输出不含账户 ID, 账户维度用环境标签 (SIMULATE) 表示.
# 证据边界: 配置存在或曾提交订单都不算保护; 只有采样时刻券商侧处于有效状态、
# 方向正确、剩余数量足够的止损类订单才算"覆盖". 其余一律"未覆盖"或"无法判断".
STOP_ORDER_TYPES = {"STOP", "STOP_LIMIT", "TRAILING_STOP", "TRAILING_STOP_LIMIT"}
LIVE_ORDER_STATUSES = {"SUBMITTED", "FILLED_PART"}
DEAD_ORDER_STATUSES = {"FILLED_ALL", "CANCELLED_ALL", "CANCELLED_PART", "FAILED", "SUBMIT_FAILED",
                       "DISABLED", "DELETED", "TIMEOUT"}
# 其余状态 (WAITING_SUBMIT/SUBMITTING/CANCELLING_*/UNKNOWN/未识别) 视为过渡态, 不计入也不排除
CLOSE_SIDES = {1: {"SELL", "SELL_SHORT"}, -1: {"BUY", "BUY_BACK"}}
COVERAGE_STATUSES = ("covered", "insufficient", "uncovered", "unknown", "flat")


def _order_view(order):
    """把一行订单归一为证据; 数量不可解析时标为过渡态而不是 0."""
    qty, dealt = number(order.get("qty")), number(order.get("dealt_qty") or 0)
    remaining = qty - dealt if qty is not None and dealt is not None and qty >= dealt >= 0 else None
    status = str(order.get("order_status") or "").upper()
    if not order.get("order_id") or remaining is None:
        counted = "ambiguous"
    elif status in LIVE_ORDER_STATUSES:
        counted = "active"
    elif status in DEAD_ORDER_STATUSES:
        counted = "inactive"
    else:
        counted = "ambiguous"
    return {"order_id": str(order.get("order_id") or ""), "order_type": str(order.get("order_type") or ""),
            "trd_side": str(order.get("trd_side") or "").upper(), "order_status": status,
            "remaining_qty": remaining, "counted_as": counted}


def broker_coverage(snapshot, *, now, max_age_seconds=900, max_skew_seconds=120,
                    source="account_snapshot_last.json"):
    """按 账户/标的/数量/订单状态/采样时间 输出 covered/insufficient/uncovered/unknown.

    只读: 不修改入参, 不查询券商, 不产生任何交易指令. 告警只是报告里的文本.
    """
    now = instant(now)
    if now is None or (number(max_age_seconds) or 0) <= 0 or (number(max_skew_seconds) or 0) < 0:
        raise ValueError("需要带时区的当前时间和正的新鲜度窗口")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    account = snapshot.get("trd_env")
    positions, orders = snapshot.get("positions"), snapshot.get("orders_today")
    pos_at, ord_at = snapshot.get("positions_queried_at"), snapshot.get("orders_queried_at")
    scope_complete = snapshot.get("orders_scope_complete") is True
    blockers = []
    if not snapshot:
        blockers.append("缺账户快照")
    if account != "SIMULATE":
        blockers.append("快照未标明模拟账户环境")
    if not isinstance(positions, list):
        blockers.append(f"持仓查询失败或缺失: {positions}" if isinstance(positions, str) else "持仓查询失败或缺失")
    elif not fresh(pos_at, now, max_age_seconds):
        blockers.append("持仓采样时间缺失、未来或过期")
    if not isinstance(orders, list):
        blockers.append(f"订单查询失败或缺失: {orders}" if isinstance(orders, str) else "订单查询失败或缺失")
    elif not fresh(ord_at, now, max_age_seconds):
        blockers.append("订单采样时间缺失、未来或过期")
    p_dt, o_dt = instant(pos_at), instant(ord_at)
    if p_dt and o_dt and abs((p_dt - o_dt).total_seconds()) > max_skew_seconds:
        blockers.append(f"持仓与订单采样时间不一致 (相差 {abs((p_dt - o_dt).total_seconds()):.0f}s)")

    grouped = {}
    for row in positions if isinstance(positions, list) else []:
        if isinstance(row, dict) and row.get("code"):
            grouped.setdefault(str(row["code"]), []).append(row)
    stop_orders = {}
    for row in orders if isinstance(orders, list) else []:
        if isinstance(row, dict) and str(row.get("order_type") or "").upper() in STOP_ORDER_TYPES:
            stop_orders.setdefault(str(row.get("code")), []).append(row)

    rows = []
    for ticker in sorted(grouped):
        reasons = list(blockers)
        items = grouped[ticker]
        qty = number(items[0].get("qty")) if len(items) == 1 else None
        if len(items) != 1:
            reasons.append("同一标的出现多条持仓")
        elif qty is None:
            reasons.append("持仓数量不可解析")
        side = None
        if qty is not None:
            short = str(items[0].get("position_side") or "").upper() == "SHORT"
            signed = -abs(qty) if short else qty
            side = 0 if signed == 0 else (1 if signed > 0 else -1)
        views, seen = [], {}
        for order in stop_orders.get(ticker, []):
            view = _order_view(order)
            if side in CLOSE_SIDES and view["trd_side"] not in CLOSE_SIDES[side]:
                view["counted_as"] = "wrong_side"
            key = view["order_id"]
            if key and key in seen:
                if seen[key] != view:
                    seen[key]["counted_as"] = "ambiguous"
                    reasons.append(f"订单 {key} 重复且内容冲突")
                continue
            if key:
                seen[key] = view
            views.append(view)
        active = sum(v["remaining_qty"] for v in views if v["counted_as"] == "active")
        pending = [v for v in views if v["counted_as"] == "ambiguous"]
        need = abs(qty) if qty is not None else None
        hint = None
        if side == 0 and not reasons:
            status = "flat"
        elif reasons:
            status = "unknown"
        elif active >= need:
            status = "covered"
        elif pending:
            status = "unknown"
            reasons.append("有止损类订单处于过渡/不可解析状态, 不能确认数量")
        else:
            hint = "insufficient" if active > 0 else "uncovered"
            if any(v["counted_as"] == "inactive" for v in views):
                reasons.append("仅有已失效 (成交/撤销/失败) 的止损类订单")
            if scope_complete:
                status = hint
            else:
                status = "unknown"
                reasons.append("订单列表是否包含跨日有效单未核实, 缺单不能断言未覆盖")
        rows.append({
            "account": account if account == "SIMULATE" else None, "ticker": ticker,
            "status": status, "observed_in_sample": hint,
            "position_qty": qty, "active_stop_qty_in_sample": active,
            "positions_sampled_at": pos_at, "orders_sampled_at": ord_at,
            "orders": views, "reasons": reasons, "evidence_source": source,
        })
    alerts = [f"{r['ticker']}: 止损保护 {r['status']} — {'; '.join(r['reasons']) or '券商侧有效保护数量不足'}"
              for r in rows if r["status"] in ("insufficient", "uncovered", "unknown")]
    if not rows and blockers:
        alerts.append("止损保护核验无法进行: " + "; ".join(blockers))
    return {
        "rows": rows, "blockers": blockers, "alerts": alerts,
        "counts": {s: sum(r["status"] == s for r in rows) for s in COVERAGE_STATUSES},
        "orders_scope_complete": scope_complete, "evidence_source": source,
        "read_only": True, "proposal": "EVO-20261203-1",
        "note": "仅 covered 表示采样时刻券商侧有有效止损单覆盖全部持仓; 软件止损配置不计入覆盖。",
    }


def event_markouts(event, observations):
    """仅接受精确历史时点的实测价；不插值，不使用当前价或模型价。"""
    triggered = instant(event.get("ts"))
    out = {}
    for minutes in (1, 5, 15):
        target = triggered + timedelta(minutes=minutes) if triggered else None
        usable = [r for r in observations if isinstance(r, dict) and r.get("ticker") == event.get("ticker")
                  and instant(r.get("ts")) == target and r.get("kind") == "observed"
                  and r.get("source") and (number(r.get("price")) or 0) > 0
                  and instant(r.get("available_ts")) is not None and instant(r["available_ts"]) <= target]
        # STOP FAIL 行没有当时可执行市场价，不能用规则止损线充当基准。
        baseline = event.get("market_observation") or {}
        base = number(baseline.get("price"))
        valid_base = (base is not None and base > 0 and baseline.get("kind") == "observed"
                      and baseline.get("source") and instant(baseline.get("ts")) == triggered
                      and instant(baseline.get("available_ts")) is not None
                      and instant(baseline["available_ts"]) <= triggered)
        known = len(usable) == 1 and valid_base
        out[str(minutes)] = {"return_pct": (number(usable[0]["price"]) / base - 1) * 100 if known else None,
                             "target_ts": target.isoformat() if target else None,
                             "source": usable[0]["source"] if known else None,
                             "missing_reason": None if known else "缺当时实测基准价或唯一的对应历史行情"}
    return out


def build_report(log_files, *, start, end, state=None, positions=None, state_observed_at=None, observations=(),
                 account_snapshot=None):
    report = parse_events(log_files, start=start, end=end)
    coverage = broker_coverage(account_snapshot, now=end)
    fail_counts = Counter(e["ticker"] for e in report["events"])
    for row in coverage["rows"]:
        row["stop_fail_events_in_window"] = fail_counts.get(row["ticker"], 0)
    report["broker_coverage"] = coverage
    for event in report["events"]:
        event["markouts"] = event_markouts(event, observations)
    report["protection"] = protection_rows(state or {}, positions or {}, state_observed_at=state_observed_at, now=end)
    report["configuration_counts"] = dict(Counter(r["status"] for r in report["protection"]))
    report["markout_coverage"] = {str(m): {"known": sum(e["markouts"][str(m)]["return_pct"] is not None for e in report["events"]), "total": len(report["events"])} for m in (1, 5, 15)}
    report.update(proposal="EVO-20261105-1", read_only=True, generated_at=end,
                  note="拒单不等于无保护；保护配置不等于保护有效。无证据均保留未知。")
    return report


def read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def report_from_files(*, logs_dir, state_path, positions_path, now=None, days=30, snapshot_path=None):
    """本地文件入口；不联网、不写盘。缓存文件mtime不能替代券商查询时间。

    账户快照默认读 logs/account_snapshot_last.json (由 _account_snapshot.py 手动生成),
    只采信其中记录的查询成功时间, 不用文件 mtime 补时间。
    """
    snapshot_path = Path(snapshot_path) if snapshot_path else Path(logs_dir) / "account_snapshot_last.json"
    now = now or datetime.now(UTC)
    end, start = now.isoformat(), (now - timedelta(days=days)).isoformat()
    paths = []
    for day in range(days + 1):
        filename = f"run_{(now.astimezone(JST) - timedelta(days=day)):%Y%m%d}.log"
        path = Path(logs_dir) / filename
        if path.exists():
            paths.append(path)
    try:
        state_time = datetime.fromtimestamp(Path(state_path).stat().st_mtime, UTC).isoformat()
    except OSError:
        state_time = None
    result = build_report(paths, start=start, end=end, state=read_json(state_path), positions=read_json(positions_path), state_observed_at=state_time,
                          account_snapshot=read_json(snapshot_path) if snapshot_path.exists() else None)
    result["broker_coverage"]["evidence_source"] = snapshot_path.name
    result["log_files"] = [p.name for p in paths]
    result["missing_log_files"] = days + 1 - len(paths)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs-dir", type=Path, default=HERE / "logs")
    parser.add_argument("--state", type=Path, default=HERE / "trader_state.json")
    parser.add_argument("--positions", type=Path, default=HERE / ".webui_cache" / "positions_live.json")
    parser.add_argument("--output", type=Path, help="显式新报告路径；拒绝覆盖任何已有文件")
    args = parser.parse_args()
    report = report_from_files(logs_dir=args.logs_dir, state_path=args.state, positions_path=args.positions)
    encoded = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        # 唯一允许的生产写入目标；隔离报告写入交给调用者捕获stdout。
        if args.output.resolve() != (HERE / "signals" / "stop_fail_events.json").resolve():
            parser.error("输出仅允许本副本 signals/stop_fail_events.json")
        with args.output.open("x", encoding="utf-8") as handle:
            handle.write(encoded)
    else:
        print(encoded)


if __name__ == "__main__":
    main()
