"""Point-in-time data validation and fail-closed order quality gates."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_ET = ZoneInfo("America/New_York")


def quote_ts_from_update_time(value) -> str | None:
    """moomoo snapshot update_time 是 US/Eastern 墙钟; 转成带偏移的 ISO 字符串.

    Naive 值按 ET 解释; 已带时区/偏移的值原样保留.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_ET)
    return parsed.isoformat(timespec="seconds")


def _num(value, default=None):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def _parse_time(value, now: datetime) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00").replace(" ET", "")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # Existing market snapshots use local wall-clock timestamps.
        return parsed.replace(tzinfo=now.astimezone().tzinfo)
    return parsed


def missing_liquidity_inputs(mc: dict) -> list[str]:
    """Read-only coverage for the three existing liquidity inputs, including legacy caches."""
    import math
    missing = []
    for key in ("move_index", "sofr_iorb_spread_bps", "kbe_spy_20d_delta_pct"):
        value = mc.get(key)
        if (type(value) not in (int, float) or not math.isfinite(value)
                or (key == "kbe_spy_20d_delta_pct" and mc.get("kbe_spy_status", "ok") != "ok")):
            missing.append(key)
    return missing


def assess_field_freshness(
    source_ts,
    *,
    now: datetime | None = None,
    max_age_hours: float = 36.0,
) -> dict:
    """诊断字段时间戳，仅供审计；未知时间不推断为新鲜。

    阈值默认沿用行情快照的 36 小时；调用方可按已知来源明确指定。
    """
    now = now or datetime.now(timezone.utc).astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    observed = _parse_time(source_ts, now)
    if observed is None:
        return {"source_ts": source_ts, "age_seconds": None,
                "data_quality_tag": "unknown", "reason": "missing_or_invalid_timestamp"}
    age = (now - observed.astimezone(now.tzinfo)).total_seconds()
    if age < -180:
        return {"source_ts": source_ts, "age_seconds": age,
                "data_quality_tag": "unknown", "reason": "future_timestamp"}
    age = max(0.0, age)
    return {
        "source_ts": source_ts,
        "age_seconds": age,
        "data_quality_tag": "critical" if age > max_age_hours * 3600 else "ok",
        "reason": "stale" if age > max_age_hours * 3600 else None,
    }


def assess_field_freshness_shadow(ticker: str, ages, thresholds) -> dict:
    """按调用方提供的字段年龄和阈值生成影子记录，不参与交易决策。

    ages 格式为 {字段名: 秒数}；thresholds 格式为
    {ticker: {字段名: 最大秒数}}。缺失、负数和非有限数均记为未知，
    不把未知值当作新鲜数据，也不自行设定阈值。
    """
    fields = ("reference_price", "signal_score", "atr", "quote")
    ages = ages if isinstance(ages, dict) else {}
    thresholds = thresholds if isinstance(thresholds, dict) else {}
    limits = thresholds.get(ticker)
    limits = limits if isinstance(limits, dict) else {}
    details = {}
    for field in fields:
        age = None if isinstance(ages.get(field), bool) else _num(ages.get(field))
        limit = None if isinstance(limits.get(field), bool) else _num(limits.get(field))
        if age is None or age < 0 or limit is None or limit < 0:
            state = "unknown"
        else:
            state = "stale" if age > limit else "fresh"
        details[field] = {"age_seconds": age, "max_age_seconds": limit, "state": state}
    stale = [field for field in fields if details[field]["state"] == "stale"]
    unknown = [field for field in fields if details[field]["state"] == "unknown"]
    return {
        "mode": "shadow",
        "ticker": ticker,
        "fields": details,
        "stale_fields": stale,
        "unknown_fields": unknown,
        "event": "stale_skip" if stale else None,
        "banner": "信号时效过期（影子记录）" if stale else None,
    }


def assess_market_snapshot(
    market: dict,
    *,
    now: datetime | None = None,
    max_age_hours: float = 36.0,
) -> dict:
    now = now or datetime.now(timezone.utc).astimezone()
    issues: list[dict] = []
    price = _num(market.get("price") or market.get("last_price"))
    if price is None or price <= 0:
        issues.append({"level": "critical", "code": "invalid_price", "message": "价格缺失或非正数"})

    # F03 fix (2026-09-19, audit): 缺失/未来时间戳应阻止新开仓 (order_data_gate
    # 会豁免减仓路径, 不误伤保护性退出).
    # quote_ts 是 broker 行情自身的时间; 只要生产者显式带了这个键就以它为准
    # (空/坏值 fail-closed). 旧快照没有该键时才回退到生成时间 ts.
    if "quote_ts" in market:
        observed = _parse_time(market.get("quote_ts"), now)
    else:
        observed = _parse_time(market.get("ts"), now)
    age_hours = None
    if observed is None:
        # 之前是 warning → BUY 放行. 现改为 critical: 无法验证价格是否可用就不能新开风险.
        issues.append({"level": "critical", "code": "missing_timestamp",
                        "message": "缺少可验证的行情时间戳"})
    else:
        raw_age = (now - observed.astimezone(now.tzinfo)).total_seconds() / 3600.0
        # 未来时间戳 (2099 年等): 之前 max(0, ...) 截为 0 → 假装新鲜. 现改 critical.
        # 保留 3 分钟 (0.05h) 容差应对时钟微偏.
        if raw_age < -0.05:
            issues.append({"level": "critical", "code": "future_timestamp",
                            "message": f"时间戳来自未来 {abs(raw_age):.1f} 小时后, 不可信"})
            age_hours = 0.0   # 显示用, 仍报告 issue
        else:
            age_hours = max(0.0, raw_age)
            if age_hours > max_age_hours:
                issues.append({"level": "critical", "code": "stale_price",
                                "message": f"行情已过期 {age_hours:.1f} 小时"})

    bid = _num(market.get("bid") or market.get("bid_price"))
    ask = _num(market.get("ask") or market.get("ask_price"))
    if bid is not None and ask is not None:
        if bid <= 0 or ask <= 0 or bid > ask:
            issues.append({"level": "critical", "code": "crossed_quote", "message": "买卖盘报价无效"})
        elif price and (price < bid * 0.97 or price > ask * 1.03):
            issues.append({"level": "warning", "code": "price_quote_mismatch", "message": "最新价明显偏离买卖盘"})
    else:
        issues.append({"level": "warning", "code": "missing_quote", "message": "缺少 bid/ask，成交成本使用保守估计"})

    rsi = _num(market.get("rsi_14"))
    if rsi is not None and not 0 <= rsi <= 100:
        issues.append({"level": "critical", "code": "invalid_rsi", "message": "RSI 超出 0-100"})
    required_indicators = ("rsi_14", "ma20", "ma50", "vol_ratio")
    missing = [key for key in required_indicators if market.get(key) is None]
    if missing:
        issues.append({"level": "warning", "code": "indicator_coverage", "message": "指标缺失: " + ", ".join(missing)})

    status = "critical" if any(x["level"] == "critical" for x in issues) else ("warning" if issues else "ok")
    return {
        "status": status,
        "allow_new_risk": status != "critical",
        "age_hours": age_hours,
        "issues": issues,
        "coverage_pct": (len(required_indicators) - len(missing)) / len(required_indicators) * 100,
    }


def diagnose_fundamental_fields(
    ticker: str,
    market: dict,
    fundamentals: dict,
    *,
    now: datetime | None = None,
) -> dict:
    """基本面字段诊断，仅供复盘；不得作为交易门或标的失效判据。

    fundamentals 使用显式结构:
    fields 为字段值，error 为原始错误，http_status 为独立状态码。
    未提供接口能力依据时，即使 ETF 返回 404，也只记待核实缺失。
    identity 只有同时包含 invalid 状态和 evidence 时才记录失效依据。
    本函数不推断退市、不修改输入，也不调整行情质量或既有隔离。
    """
    from copy import deepcopy
    from instrument_registry import get, normalize

    inst = get(ticker)
    asset_class = inst.asset_class if inst else "unknown"
    identity = fundamentals.get("identity")
    identity = identity if isinstance(identity, dict) else {}
    invalid = (
        identity.get("status") == "invalid"
        and bool(identity.get("evidence"))
    )
    fields = fundamentals.get("fields")
    fields = fields if isinstance(fields, dict) else {}
    capabilities = fundamentals.get("field_capabilities")
    capabilities = capabilities if isinstance(capabilities, dict) else {}
    # fields 中的 None 与显式 missing_fields 均视为字段缺失；
    # 整个接口失败且没有字段清单时，用 * 保留接口级缺失。
    missing = fundamentals.get("missing_fields")
    missing = missing if isinstance(missing, list) else []
    names = sorted(
        set(fields)
        | {name for name in missing if isinstance(name, str)}
    )
    if not names and (
        fundamentals.get("error") is not None
        or fundamentals.get("http_status") == 404
    ):
        names = ["*"]

    diagnostics = {}
    for name in names:
        if fields.get(name) is not None:
            diagnostics[name] = {"status": "available", "reason": None}
            continue
        capability = capabilities.get(name)
        capability = capability if isinstance(capability, dict) else {}
        # 资产类型与接口能力必须分别有依据；HTTP 404 本身不是能力依据。
        not_applicable = (
            inst is not None
            and capability.get("asset_class") == asset_class
            and capability.get("supported") is False
            and bool(capability.get("source"))
        )
        diagnostics[name] = {
            "status": "not_applicable" if not_applicable else "missing_pending_verification",
            "reason": (
                "documented_field_capability" if not_applicable
                else "http_404" if fundamentals.get("http_status") == 404
                else "field_missing"
            ),
            "capability_evidence": deepcopy(capability) if not_applicable else None,
        }

    return {
        "ticker": normalize(ticker),
        "asset_identity": {
            "asset_class": asset_class,
            "metadata_source": "instrument_registry" if inst else None,
            # 注册表仅证明元数据已知，不证明标的当前仍有效。
            "status": "invalid" if invalid else "unverified",
            "evidence": deepcopy(identity.get("evidence")),
        },
        "market_health": assess_market_snapshot(market, now=now),
        "fundamental_fields": diagnostics,
        "raw_response": deepcopy(fundamentals),
    }


def order_data_gate(market: dict, side: str, *, now: datetime | None = None) -> dict:
    result = assess_market_snapshot(market, now=now)
    reducing = str(side).upper().startswith("SELL")
    # Never block a risk-reducing exit solely because quote metadata is stale.
    result["allow_order"] = bool(reducing or result["allow_new_risk"])
    result["risk_reducing_override"] = bool(reducing and not result["allow_new_risk"])
    return result


class PointInTimeStore:
    """Append-only observation store that prevents future-dated data leakage."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def append(
        self,
        *,
        source: str,
        payload: dict,
        observed_at: datetime | None = None,
        effective_at: datetime | None = None,
    ) -> dict:
        observed = observed_at or datetime.now(timezone.utc)
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        effective = effective_at or observed
        if effective.tzinfo is None:
            effective = effective.replace(tzinfo=timezone.utc)
        if effective > observed:
            raise ValueError("effective_at cannot be later than observed_at")
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        record = {
            "observed_at": observed.astimezone(timezone.utc).isoformat(),
            "effective_at": effective.astimezone(timezone.utc).isoformat(),
            "source": source,
            "payload_sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            "payload": payload,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def as_of(self, when: datetime, source: str | None = None) -> dict | None:
        if not self.path.exists():
            return None
        target = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        best = None
        with open(self.path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                    if source and record.get("source") != source:
                        continue
                    observed = datetime.fromisoformat(record["observed_at"])
                    effective = datetime.fromisoformat(record["effective_at"])
                    if observed <= target and effective <= target:
                        if best is None or observed > datetime.fromisoformat(best["observed_at"]):
                            best = record
                except Exception:
                    continue
        return best


def price_divergence_rate(
    trade_log_path: Path | str,
    *,
    threshold: float = 0.006,
    since: str | None = None,
    include_dry_run: bool = False,
    top_k: int = 5,
) -> dict:
    """EVO-20261013-2 (2026-10-13): 读 trade_log.jsonl, 统计三端价差超阈值的比例.

    用于影子期判断 PRICE_DIVERGENCE 频率, 以及 dashboard 展示整体口径一致性.

    参数:
      trade_log_path   trade_log.jsonl 路径
      threshold        |divergence_pct| ≥ 阈值 视为 flagged (默认 0.6%)
      since            ISO 时间戳, 只统计 >= since 的条目; None = 全量
      include_dry_run  默认跳过 dry_run 记录
      top_k            按 |divergence_pct| 排前几条样本返回

    返回: {schema_version, generated_at, threshold, total, with_snapshot,
            flagged, rate, by_ticker, top_samples}.
    old/legacy 条目无 divergence_pct 字段 → 不计入 with_snapshot, 但计入 total,
    让 "snapshot 覆盖率" 可见.
    """
    now = datetime.now(timezone.utc).astimezone()
    path = Path(trade_log_path)
    total = 0
    with_snap = 0
    flagged = 0
    by_ticker_total: dict[str, int] = {}
    by_ticker_flag:  dict[str, int] = {}
    samples: list[dict] = []
    if path.exists():
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if not include_dry_run and row.get("dry_run"):
                    continue
                if since and str(row.get("ts", "")) < since:
                    continue
                total += 1
                ticker = str(row.get("ticker") or "")
                by_ticker_total[ticker] = by_ticker_total.get(ticker, 0) + 1
                div = row.get("divergence_pct")
                if div is None:
                    continue
                try:
                    divf = float(div)
                except (TypeError, ValueError):
                    continue
                with_snap += 1
                if abs(divf) >= threshold:
                    flagged += 1
                    by_ticker_flag[ticker] = by_ticker_flag.get(ticker, 0) + 1
                    samples.append({
                        "ts": row.get("ts"),
                        "ticker": ticker,
                        "side": row.get("side"),
                        "ref_price": row.get("ref_price"),
                        "live_quote": row.get("live_quote"),
                        "divergence_pct": divf,
                        "divergence_flag": row.get("divergence_flag") or "PRICE_DIVERGENCE",
                    })
    rate = (flagged / with_snap) if with_snap else None
    samples.sort(key=lambda s: abs(float(s["divergence_pct"])), reverse=True)
    by_ticker = sorted(
        ({"ticker": tk, "total": by_ticker_total.get(tk, 0),
          "flagged": by_ticker_flag.get(tk, 0)}
         for tk in set(by_ticker_total) | set(by_ticker_flag)),
        key=lambda d: (-d["flagged"], -d["total"], d["ticker"]),
    )
    return {
        "schema_version":    1,
        "generated_at":      now.isoformat(),
        "threshold":         threshold,
        "since":             since,
        "total":             total,
        "with_snapshot":     with_snap,
        "snapshot_coverage": (with_snap / total) if total else None,
        "flagged":           flagged,
        "rate":              rate,
        "by_ticker":         by_ticker,
        "top_samples":       samples[:top_k],
    }


def _ticker_from_signal_filename(name: str) -> str:
    """`US.NVDA_latest.json` → `US.NVDA`; `6488.TW_latest.json` → `6488.TW`."""
    stem = name
    if stem.endswith("_latest.json"):
        stem = stem[: -len("_latest.json")]
    return stem


def _bare_ticker(ticker: str) -> str:
    return ticker[3:] if ticker.startswith("US.") else ticker


# ── EVO-20261220-2: dormant (长期没更新且不活跃) 文件单列 ─────────────────────
# 只影响"总状态"的汇总口径; 每个文件自己的 allow_new_risk / issues 原样保留
# (dormant 标的照样不能开新仓), 不改 order_data_gate, 不放松任何门.
DORMANT_AGE_HOURS = 72.0
# trader_state 里出现这些键 = 当前有持仓 / 挂单 / 保护单 / 被隔离, 一律视为活跃.
_ACTIVE_STATE_KEYS = (
    "first_entry_utc", "entry_price", "entry_qty",
    "managed_entry_order_id", "protective_stop_order_id",
    "quarantined", "pending_corporate_action",
)


def load_active_context(
    agents_dir: Path,
    *,
    now: datetime | None = None,
    extra_universe=None,
) -> dict | None:
    """只读加载"活跃标的"集合: 当日 universe ∪ (持仓/挂单).

    来源: agents/universe_state.json (universe_picker 的落盘, 必须是当日) 和
    agents/trader_state.json (paper_trader 状态). 任何一份读不到 / 格式不对 /
    universe 不是当日 → 返回 None, 调用方退回旧行为 (全部计入, 失败偏保守).
    extra_universe: 核心仓 / 显式交易标的等恒活跃集合; None 时尝试从 paper_trader
    取 TRADE_ELIGIBLE_TICKERS 与 CORE_TICKERS, 取不到同样返回 None.
    返回 {"universe": {裸 ticker}, "held": {裸 ticker}}.
    """
    agents_dir = Path(agents_dir)
    now = now or datetime.now(timezone.utc)
    try:
        state = json.loads((agents_dir / "trader_state.json").read_text(encoding="utf-8"))
        uni = json.loads((agents_dir / "universe_state.json").read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(uni, dict):
            return None
        if uni.get("date") != now.astimezone(timezone.utc).date().isoformat():
            return None
        picks = uni.get("picks")
        if not isinstance(picks, list):
            return None
        universe = {_bare_ticker(str(p["ticker_full"])) for p in picks}
        held = {
            _bare_ticker(str(code)) for code, ts in state.items()
            if isinstance(ts, dict) and any(ts.get(k) for k in _ACTIVE_STATE_KEYS)
        }
        if extra_universe is None:
            from paper_trader import CORE_TICKERS, TRADE_ELIGIBLE_TICKERS
            extra_universe = set(CORE_TICKERS) | set(TRADE_ELIGIBLE_TICKERS)
        universe |= {_bare_ticker(str(t)) for t in extra_universe}
    except Exception:
        return None
    return {"universe": universe, "held": held}


def audit_latest_signal_files(
    signals_dir: Path,
    max_age_hours: float = 36.0,
    *,
    dormant_hours: float = DORMANT_AGE_HOURS,
    active_context: dict | None = None,
) -> dict:
    """审计 signals/*_latest.json 的新鲜度 / 字段完整度.

    EVO-20261220-2: 不在当日 universe、无持仓/挂单、且 age_hours > dormant_hours
    的 critical 文件记为 dormant: 不计入顶层 status / critical_files, 单列
    dormant_files 与 dormant_list; 文件自身 allow_new_risk=False 与 issues 不变.
    active_context 为 {"universe": set, "held": set} (裸 ticker), 默认从
    signals_dir 的上级目录只读加载; 读不到则不做 dormant 归类 (全部计入).

    EVO-20261014-3 (2026-10-19): retired 符号 (退市 / 长期 404 的 proxy) 的
    stale snapshot 不再计入 critical_files, 单独放到 retired_files, 让
    critical_files 回归到真正需要修的问题.

    2026-10-23: retired 查询同时匹配 `US.` 前缀; 当前生产者只写裸 ticker,
    `US.X_latest.json` 在裸文件存在时视为 legacy 副本; 非行情负载和空文件
    不再冒充 critical.
    """
    now = datetime.now(timezone.utc).astimezone()
    signals_dir = Path(signals_dir)

    # 读 retired list — 不可用时降级为空集, 行为向前兼容
    try:
        from _data_source_health import list_retired
        retired_set = set(list_retired())
    except Exception:
        retired_set = set()

    if active_context is None:
        active_context = load_active_context(signals_dir.parent, now=now)
    dormant_list: list[str] = []
    files: list[dict] = []
    critical = 0
    warning = 0
    retired_count = 0
    legacy_count = 0
    ignored_count = 0
    for path in sorted(signals_dir.glob("*_latest.json")):
        ticker = _ticker_from_signal_filename(path.name)
        bare = _bare_ticker(ticker)
        if ticker in retired_set or bare in retired_set:
            files.append({
                "file": path.name,
                "status": "retired",
                "allow_new_risk": False,
                "issues": [{
                    "level": "info", "code": "retired",
                    "message": f"{ticker} 已 retired (退市/长期 404), 不计入 critical",
                }],
            })
            retired_count += 1
            continue
        # 旧版生产者写 `US.X_latest.json`, 现在写 `X_latest.json`. 裸文件存在时
        # 前缀副本只是历史残留, 不应与当前信号重复计数.
        if bare != ticker and (signals_dir / f"{bare}_latest.json").exists():
            files.append({
                "file": path.name,
                "status": "legacy",
                "allow_new_risk": False,
                "issues": [{
                    "level": "info", "code": "legacy_duplicate",
                    "message": f"{ticker} 是 {bare}_latest.json 的 legacy 副本, 跳过审计",
                }],
            })
            legacy_count += 1
            continue
        try:
            text = path.read_text(encoding="utf-8")
            if not text:
                files.append({
                    "file": path.name,
                    "status": "warning",
                    "allow_new_risk": False,
                    "issues": [{"level": "warning", "code": "empty_file", "message": "空文件"}],
                })
                warning += 1
                continue
            data = json.loads(text)
            market = data.get("market") if isinstance(data, dict) else None
            if not isinstance(market, dict):
                # 旧版平铺结构: 顶层就是 market dict
                if isinstance(data, dict) and "price" in data and (
                    "ts" in data or "quote_ts" in data
                ):
                    market = data
                else:
                    files.append({
                        "file": path.name,
                        "status": "ignored",
                        "allow_new_risk": False,
                        "issues": [{
                            "level": "info", "code": "not_market_snapshot",
                            "message": "非行情信号文件, 不做行情质量审计",
                        }],
                    })
                    ignored_count += 1
                    continue
            quality = assess_market_snapshot(
                market, now=now, max_age_hours=max_age_hours,
            )
            # 可选复盘字段：只接受显式结构，不猜测其他生产者的字段含义。
            # 不参与 status、allow_new_risk 或 critical_files 的计算。
            fundamentals = data.get("fundamentals")
            if isinstance(fundamentals, dict):
                quality["fundamental_diagnostics"] = diagnose_fundamental_fields(
                    ticker, market, fundamentals, now=now,
                )
        except Exception as exc:
            quality = {
                "status": "critical",
                "allow_new_risk": False,
                "issues": [{"level": "critical", "code": "invalid_json", "message": str(exc)}],
            }
        age = quality.get("age_hours")
        if (quality["status"] == "critical" and active_context is not None
                and isinstance(age, (int, float)) and age > dormant_hours
                and bare not in active_context["universe"]
                and bare not in active_context["held"]):
            # allow_new_risk / issues 原样保留, 只改状态标签并移出总状态汇总.
            quality = {**quality, "status": "dormant",
                       "dormant_reason": "not_in_universe_no_position_stale"}
            dormant_list.append(path.name)
        elif quality["status"] == "critical":
            critical += 1
        elif quality["status"] == "warning":
            warning += 1
        files.append({"file": path.name, **quality})
    return {
        "schema_version": 4,
        "generated_at": now.isoformat(),
        "status": "critical" if critical else ("warning" if warning else "ok"),
        "critical_files": critical,
        "warning_files": warning,
        "dormant_files": len(dormant_list),
        "dormant_list": dormant_list,
        "retired_files": retired_count,
        "legacy_files": legacy_count,
        "ignored_files": ignored_count,
        "checked_files": len(files),
        "files": files,
    }


# ── EVO-20261213-1: 数据质量状态时间线回放 (只读诊断) ────────────────────────
# 目的: 回答"被止损的仓位, 入场时/持仓期间读到的信号文件是不是 critical".
# 数据源: signals/data_quality_history.jsonl, 每行是一份 audit_latest_signal_files
# 报告 (含 generated_at 与 files[]). 本段只读, 不改 allow_new_risk / 任何交易路径.
DQ_HISTORY_NAME = "data_quality_history.jsonl"
DQ_GROUPS = ("entry_critical", "turned_critical_in_hold", "all_ok", "no_record")


def append_audit_history(report: dict, path: Path) -> bool:
    """把一份审计报告追加到历史 jsonl (供时间线回放用). 失败返回 False, 不抛."""
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(report, ensure_ascii=False) + "\n")
        return True
    except (OSError, TypeError, ValueError):
        return False


def _aware_utc(value) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iter_audit_history(path: Path):
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    yield rec
    except OSError:
        return


def classify_quality_timeline(entry_state: str | None, holding_states: list[str]) -> str:
    """四分组 (互斥): 入场时 critical / 入场 ok 持仓转 critical / 全程 ok / 无记录.

    入场时刻没有记录 (无法确定入场状态) 一律归 no_record, 不猜测.
    warning 视为非 critical.
    """
    if entry_state is None:
        return "no_record"
    if entry_state == "critical":
        return "entry_critical"
    if any(s == "critical" for s in holding_states):
        return "turned_critical_in_hold"
    return "all_ok"


def replay_quality_timeline(
    ticker: str,
    start,
    end,
    *,
    history_path: Path | None = None,
    records: list[dict] | None = None,
) -> dict:
    """回放 ticker 在 [start, end] 窗口内的数据质量状态时间线 (只读).

    start=入场时刻, end=止损时刻. 入场状态取 start 及之前最近一条记录;
    持仓期间状态取 (start, end] 内的全部记录. records 可直接传入 (测试用),
    否则读 history_path (默认 signals/data_quality_history.jsonl).
    """
    start_dt, end_dt = _aware_utc(start), _aware_utc(end)
    out = {
        "proposal": "EVO-20261213-1", "read_only": True, "ticker": ticker,
        "window": {"start": start_dt.isoformat() if start_dt else None,
                   "end": end_dt.isoformat() if end_dt else None},
        "entry_state": None, "entry_issue_codes": [], "holding_states": [],
        "holding_issue_codes": [], "timeline": [], "group": "no_record",
    }
    if start_dt is None or end_dt is None or end_dt < start_dt:
        out["reason"] = "window_invalid"
        return out
    if records is None:
        path = Path(history_path) if history_path else (
            Path(__file__).resolve().parent / "signals" / DQ_HISTORY_NAME)
        records = _iter_audit_history(path)
    want = _bare_ticker(ticker)
    points = []
    for rec in records:
        at = _aware_utc(rec.get("generated_at"))
        if at is None or at > end_dt:
            continue
        for item in rec.get("files") or []:
            if not isinstance(item, dict):
                continue
            name = _ticker_from_signal_filename(str(item.get("file") or ""))
            if _bare_ticker(name) != want:
                continue
            status = item.get("status")
            if status in ("retired", "legacy", "ignored") or not status:
                continue   # 非行情质量状态, 不当作"有记录"
            codes = sorted({str(i.get("code")) for i in item.get("issues") or []
                            if isinstance(i, dict) and i.get("code")
                            and i.get("level") in ("critical", "warning")})
            points.append((at, str(status), codes))
    points.sort(key=lambda p: p[0])
    before = [p for p in points if p[0] <= start_dt]
    during = [p for p in points if p[0] > start_dt]
    if before:
        out["entry_state"], out["entry_issue_codes"] = before[-1][1], before[-1][2]
    out["holding_states"] = [p[1] for p in during]
    out["holding_issue_codes"] = sorted({c for p in during for c in p[2]})
    out["timeline"] = [{"at": p[0].isoformat(), "status": p[1], "issue_codes": p[2]}
                       for p in ([before[-1]] if before else []) + during]
    out["group"] = classify_quality_timeline(out["entry_state"], out["holding_states"])
    return out


def summarize_defect_closure(
    inventory: dict,
    checks: list[dict],
    *,
    repair_evidence: list[dict] | None = None,
) -> dict:
    """根据显式历史检查和修复证据生成只读闭环汇总。

    checks 每条包含 file、code、checked_at、result 和 source；
    result 只能为 critical、recovered 或 verified。verified 必须在同一
    缺陷的修复证据之后，且 evidence_id 指向该证据。检查时间必须带时区。
    缺陷键为文件名和 issue code；同一键复发沿用原缺陷时间线。
    现有影响清单仅覆盖当前异常，不保存逐次检查或修复证据；调用方须提供
    历史记录。缺少历史或复检结果时不会推断关闭。
    """
    from copy import deepcopy

    def parse_time(value):
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None

    def key_of(row):
        if not isinstance(row, dict):
            return None
        filename, code = row.get("file"), row.get("code")
        if not isinstance(filename, str) or not filename.strip():
            return None
        if not isinstance(code, str) or not code.strip():
            return None
        return filename, code

    grouped = {}
    for row in checks:
        key = key_of(row)
        if key:
            grouped.setdefault(key, []).append(deepcopy(row))

    evidence = {}
    for row in repair_evidence or []:
        key = key_of(row)
        if key:
            evidence.setdefault(key, []).append(deepcopy(row))

    current = {}
    for defect in inventory.get("defects", []):
        if not isinstance(defect, dict) or not isinstance(defect.get("file"), str):
            continue
        for issue in defect.get("issues", []):
            if not isinstance(issue, dict) or issue.get("level") != "critical":
                continue
            key = key_of({"file": defect["file"], "code": issue.get("code")})
            if key:
                current[key] = (defect, issue)

    results = []
    for key in sorted(set(grouped) | set(current)):
        rows = grouped.get(key, [])
        valid = [
            row for row in rows
            if parse_time(row.get("checked_at")) is not None
            and row.get("result") in ("critical", "recovered", "verified")
            and isinstance(row.get("source"), str) and row["source"].strip()
        ]
        valid.sort(key=lambda row: parse_time(row["checked_at"]))
        failures = [row for row in valid if row["result"] == "critical"]
        latest = valid[-1] if valid else None
        defect, issue = current.get(key, ({}, {}))
        # 当前清单是独立的最新审计；出现异常时不能被历史复检覆盖。
        if key in current:
            status = "ongoing"
        elif latest and latest["result"] == "critical":
            status = "ongoing"
        else:
            status = "recovered_pending_verification"

        matching_evidence = []
        if failures and latest and latest["result"] == "verified":
            last_failure = parse_time(failures[-1]["checked_at"])
            checked_at = parse_time(latest["checked_at"])
            for item in evidence.get(key, []):
                repaired_at = parse_time(item.get("repaired_at"))
                if (
                    item.get("evidence_id")
                    and item.get("evidence_id") == latest.get("evidence_id")
                    and isinstance(item.get("source"), str) and item["source"].strip()
                    and item.get("description")
                    and repaired_at is not None
                    and last_failure < repaired_at < checked_at
                ):
                    matching_evidence.append(item)
            if matching_evidence and key not in current:
                status = "verified_closed"

        consumers = deepcopy(issue.get("consumers") or _ISSUE_IMPACT_CATALOG.get(key[1], []))
        gaps = []
        if not failures:
            gaps.append("missing_defect_history")
        if len(valid) != len(rows):
            gaps.append("invalid_check_records")
        if status == "recovered_pending_verification":
            gaps.append("missing_valid_verification")
        results.append({
            "file": key[0],
            "code": key[1],
            "status": status,
            "first_seen": failures[0]["checked_at"] if failures else None,
            "last_seen": failures[-1]["checked_at"] if failures else None,
            "latest_check": deepcopy(latest),
            "checks": rows,
            "repair_evidence": evidence.get(key, []),
            "fields": sorted({c["field"] for c in consumers if c.get("field")}),
            "consumers": consumers,
            "impact_class": defect.get("impact_class", "unknown"),
            "trade_log_sample": deepcopy(defect.get("trade_log_sample", [])),
            "evidence_gaps": gaps,
        })

    return {
        "schema_version": 1,
        "inventory_generated_at": inventory.get("generated_at"),
        "counts": {
            status: sum(item["status"] == status for item in results)
            for status in ("ongoing", "recovered_pending_verification", "verified_closed")
        },
        "defects": results,
    }


# ── EVO-20261126-2: 按决策依赖梳理 critical 文件的影响范围 ────────────────────
# 目的: 把 audit_latest_signal_files 列出的 critical 文件和已知消费者 /
# 交易日志 / retired 登记簿关联起来, 回答 "这条 critical 到底影响了谁" 的问题.
# 严格只读: 不改 order_data_gate, 不改交易规则, 不写登记簿, 只生成清单.
# issue code → (关联字段, 下游消费者, 决策影响) 静态目录.
# "消费者" 是读 signals/*_latest.json 的调用方 (grep 过 agents/); 每条都对应
# 一个可核验的函数名, 方便 reviewer 直接定位.
_ISSUE_IMPACT_CATALOG: dict[str, list[dict]] = {
    "invalid_price": [
        {"field": "market.price",
         "module": "paper_trader",
         "function": "_sync_pending_entry_for_decision",
         "decision_impact": "pending BUY 入场价, current_price<=0 时跳过"},
        {"field": "market.price",
         "module": "auto_rebalance",
         "function": "_load_prices_from_signals",
         "decision_impact": "rebalance 读价来源"},
        {"field": "market.price",
         "module": "top_picks",
         "function": "_load_signal",
         "decision_impact": "dashboard top-N 展示/打分"},
    ],
    "missing_timestamp": [
        {"field": "market.quote_ts|ts",
         "module": "data_quality",
         "function": "order_data_gate",
         "decision_impact": "BUY fail-closed, SELL 保留豁免"},
        {"field": "market.ts|mtime",
         "module": "top_picks",
         "function": "_load_signal",
         "decision_impact": "新鲜度门槛, 过期直接剔除"},
    ],
    "future_timestamp": [
        {"field": "market.quote_ts|ts",
         "module": "data_quality",
         "function": "order_data_gate",
         "decision_impact": "BUY fail-closed, SELL 保留豁免"},
    ],
    "stale_price": [
        {"field": "market.quote_ts|ts",
         "module": "data_quality",
         "function": "order_data_gate",
         "decision_impact": "BUY fail-closed, SELL 保留豁免"},
        {"field": "market.ts|mtime",
         "module": "top_picks",
         "function": "_load_signal",
         "decision_impact": "mtime>N 小时的信号剔除"},
    ],
    "crossed_quote": [
        {"field": "market.bid|ask",
         "module": "data_quality",
         "function": "assess_market_snapshot",
         "decision_impact": "critical → allow_new_risk=False"},
    ],
    "invalid_rsi": [
        {"field": "market.rsi_14",
         "module": "strategy_runner",
         "function": "SignalStrategy.get_signal",
         "decision_impact": "RSI 维度无效, 决策输入损坏"},
    ],
    "invalid_json": [
        {"field": "*",
         "module": "notifier",
         "function": "emit",
         "decision_impact": "读侧统一失败, 当天该标的无信号可用"},
    ],
}


def _bare_ticker_from_file(filename: str) -> str:
    """`NVDA_latest.json` → `NVDA`; `US.NVDA_latest.json` → `NVDA`."""
    tk = _ticker_from_signal_filename(filename)
    return _bare_ticker(tk)


def _load_retired_state_safe(path: Path | None = None) -> dict:
    """封装 _data_source_health.load_retired_state, 读失败降级为空结构."""
    try:
        from _data_source_health import load_retired_state
        return load_retired_state(path)
    except Exception:
        return {"symbols": {}}


def _count_trade_log_hits(
    trade_log_path: Path,
    ticker_bare: str,
    *,
    since_days: int = 30,
    sample_limit: int = 3,
    now: datetime | None = None,
) -> dict:
    """扫 trade_log.jsonl 找 ticker 匹配的历史交易.

    匹配 "US.NVDA" / "NVDA" 都算; 只统计非 dry_run 条目; 过去 since_days 天内.
    返回 {hits, sample, has_log_file, scan_error}.
    """
    out = {"hits": 0, "sample": [], "has_log_file": False, "scan_error": None}
    path = Path(trade_log_path)
    if not path.exists():
        return out
    out["has_log_file"] = True
    now = now or datetime.now(timezone.utc).astimezone()
    try:
        cutoff = (now - timedelta(days=since_days)).astimezone(timezone.utc)
    except Exception:
        cutoff = None
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("dry_run"):
                    continue
                tk = str(row.get("ticker") or "")
                if not tk:
                    continue
                # 匹配 "NVDA" / "US.NVDA" / "US.NVDA.*" 都算; ticker_bare 已去前缀.
                tk_bare = tk[3:] if tk.startswith("US.") else tk
                if tk_bare != ticker_bare:
                    continue
                if cutoff is not None:
                    ts = row.get("ts")
                    try:
                        ts_dt = datetime.fromisoformat(
                            str(ts).replace("Z", "+00:00"),
                        )
                        if ts_dt.tzinfo is None:
                            ts_dt = ts_dt.replace(tzinfo=timezone.utc)
                        if ts_dt < cutoff:
                            continue
                    except Exception:
                        pass  # 时间解析失败仍计入, 不吞证据
                out["hits"] += 1
                if len(out["sample"]) < sample_limit:
                    out["sample"].append({
                        "ts": row.get("ts"),
                        "ticker": tk,
                        "side": row.get("side"),
                        "order_id": row.get("order_id"),
                        "decision_action": (row.get("decision") or {}).get("action"),
                    })
    except Exception as exc:
        out["scan_error"] = f"{type(exc).__name__}: {exc}"
    return out


def inventory_critical_defects(
    signals_dir: Path | str,
    *,
    now: datetime | None = None,
    trade_log_path: Path | str | None = None,
    retired_state_path: Path | str | None = None,
    include_warning: bool = False,
    trade_log_days: int = 30,
) -> dict:
    """生成 critical 文件的影响范围清单 (只读, 不改任何现有行为).

    EVO-20261126-2 (2026-11-29): audit_latest_signal_files 只告诉我们 "有 N
    个 critical 文件", 没说每个文件映射到哪个决策链. 本函数把文件级缺陷与
    1) 字段级 issues (复用 assess_market_snapshot 已有的 code), 2) 静态消费
    者目录 (grep 过 agents/*.py 得到的 _latest.json 读者), 3) trade_log 中
    真实交易证据, 4) retired 登记簿的首/最近 miss 日期 串起来, 产出一个
    可核验的清单. 回答 "critical 优先修哪个" 的问题, 不自动修, 不改交易.

    影响分类:
      · confirmed - 消费链已知 + trade_log 近窗期内有交易证据
      · possible  - 消费链已知 + trade_log 无证据 (但可能影响 dashboard/研究)
      · unknown   - issue code 不在静态目录内 (如 invalid_json 之外的新 code)
                    或 trade_log 不可用 → 无法下判断

    参数:
      signals_dir        signals/ 目录
      trade_log_path     默认 signals_dir/trade_log.jsonl
      retired_state_path 默认 signals_dir/retired_symbols.json
      include_warning    默认 False, 只清点 critical; True 时同时列 warning
      trade_log_days     交易证据扫描窗口 (日), 默认 30 天
    """
    now = now or datetime.now(timezone.utc).astimezone()
    signals_dir = Path(signals_dir)
    trade_log_path = Path(trade_log_path) if trade_log_path else (
        signals_dir / "trade_log.jsonl"
    )
    retired_state_path = Path(retired_state_path) if retired_state_path else None
    retired_state = _load_retired_state_safe(retired_state_path)
    retired_symbols = retired_state.get("symbols") or {}
    audit = audit_latest_signal_files(signals_dir)
    target_statuses = {"critical"}
    if include_warning:
        target_statuses.add("warning")

    defects: list[dict] = []
    confirmed = possible = unknown = 0
    for entry in audit.get("files", []):
        if entry.get("status") not in target_statuses:
            continue
        filename = entry.get("file") or ""
        ticker_bare = _bare_ticker_from_file(filename)
        issues = entry.get("issues") or []
        # 把每条 issue code 展开到字段/消费者/决策影响三元组.
        consumers_by_issue: list[dict] = []
        unmapped_codes: list[str] = []
        for issue in issues:
            code = str(issue.get("code") or "")
            mapping = _ISSUE_IMPACT_CATALOG.get(code)
            if mapping:
                consumers_by_issue.append({
                    "code": code,
                    "level": issue.get("level"),
                    "message": issue.get("message"),
                    "consumers": [dict(c) for c in mapping],
                })
            else:
                unmapped_codes.append(code)
                consumers_by_issue.append({
                    "code": code,
                    "level": issue.get("level"),
                    "message": issue.get("message"),
                    "consumers": [],
                })
        # retired 登记簿里可能有 watching/retired 态的 first/last miss 日期;
        # 这是我们唯一能复用的"历史首次/最近出现时间"信号源.
        retired_meta_candidates = (
            retired_symbols.get(ticker_bare),
            retired_symbols.get(f"US.{ticker_bare}"),
        )
        retired_meta: dict = {}
        for cand in retired_meta_candidates:
            if isinstance(cand, dict):
                retired_meta = cand
                break
        first_seen = retired_meta.get("first_miss_date")
        last_seen = retired_meta.get("last_miss_date")
        # 交易证据: 过去 trade_log_days 天内 ticker 是否有真实非 dry_run 成交.
        log_evidence = _count_trade_log_hits(
            trade_log_path, ticker_bare,
            since_days=trade_log_days, now=now,
        )
        evidence_gaps: list[str] = []
        if unmapped_codes:
            evidence_gaps.append(
                "unmapped_issue_codes:" + ",".join(sorted(set(unmapped_codes)))
            )
        if not first_seen and not last_seen:
            evidence_gaps.append("no_retired_timeline")
        if not log_evidence["has_log_file"]:
            evidence_gaps.append("trade_log_missing")
        if log_evidence.get("scan_error"):
            evidence_gaps.append("trade_log_scan_error")
        has_known_consumer = any(c["consumers"] for c in consumers_by_issue)
        # 分类规则:
        #   - 没有任何已知消费链 或 trade_log 不可用 → unknown
        #   - 有消费链 + trade_log 近窗期有记录 → confirmed
        #   - 有消费链 + trade_log 无记录 → possible
        if not has_known_consumer:
            impact_class = "unknown"
            unknown += 1
        elif not log_evidence["has_log_file"] or log_evidence.get("scan_error"):
            impact_class = "unknown"
            unknown += 1
        elif log_evidence["hits"] > 0:
            impact_class = "confirmed"
            confirmed += 1
        else:
            impact_class = "possible"
            possible += 1
        defects.append({
            "file": filename,
            "ticker": ticker_bare,
            "status": entry.get("status"),
            "issues": consumers_by_issue,
            "retired_state": retired_meta.get("status"),
            "first_seen": first_seen,
            "last_seen": last_seen,
            "trade_log_hits": log_evidence["hits"],
            "trade_log_sample": log_evidence["sample"],
            "trade_log_window_days": trade_log_days,
            "impact_class": impact_class,
            "evidence_gaps": evidence_gaps,
        })

    return {
        "schema_version": 1,
        "generated_at": now.isoformat(),
        "signals_dir": str(signals_dir),
        "trade_log_path": str(trade_log_path),
        "trade_log_window_days": trade_log_days,
        "total_defects": len(defects),
        "confirmed_impact": confirmed,
        "possible_impact": possible,
        "unknown_impact": unknown,
        "defects": defects,
    }

