"""
RegimeToday — 系统级"今日 regime"单一源。

设计原则（5-29 用户原话："重点是决策矩阵吧，知道现在是那种 regime，然后
提示，根据这个为前提然后给决策"）：
  · 每天 pre-open **算一次**，写入 regime_state.json
  · 所有下游（universe_picker / decision_agent / pca_sox / notifier）都读它
  · 决策的"前提" — 先告诉用户今天什么 regime，再讲规则

输入用**板块级**而不是单股：
  · SOX 28 只成分股的 MKT 等权收益（5/20 日均 + 今日）
  · 宏观: VIX, F&G, T10Y2Y
  · SPY 当日涨跌（broad-market sanity）

输出同时保留三层含义：
  · HMM（另一个文件）= 慢周期宏观背景，不是买入信号
  · base_regime = 日线方向前提
  · regime = 叠加短线风格后的实际交易前提

decision_agent.get_decision 接 board_regime=... 后用本日 regime；
只有单股**当日暴跌 ≤ -5%** 才被允许 override 成 crisis（保护该单股）。
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from notifier import logger
from atomic_io import atomic_write_json
from market_style import analyze_price_style, effective_board_regime


REGIME_STATE_PATH = Path(__file__).parent / "regime_state.json"
ET = ZoneInfo("America/New_York")
_STALE_WARNED_FOR: str | None = None


def _easter(year: int) -> date:
    """Anonymous Gregorian algorithm."""
    a = year % 19
    b, c = divmod(year, 100)
    d_, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d_ - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(year: int) -> set[date]:
    """NYSE 全天休市日 (规则推算, 无网络). 提前收盘日仍算交易日.
    2026-09-30: Codex MODEL_AUDIT 指出 _market_date 只处理周末, 未处理交易所节假日."""
    out = set()
    ny = date(year, 1, 1)
    if ny.weekday() != 5:                     # 元旦逢周六: 不在前一年 12/31 补休
        out.add(_observed(ny))
    out.add(_nth_weekday(year, 1, 0, 3))      # MLK Day
    out.add(_nth_weekday(year, 2, 0, 3))      # Washington's Birthday
    out.add(_easter(year) - timedelta(days=2))  # Good Friday
    out.add(_last_weekday(year, 5, 0))        # Memorial Day
    if year >= 2022:
        out.add(_observed(date(year, 6, 19)))  # Juneteenth
    out.add(_observed(date(year, 7, 4)))      # Independence Day
    out.add(_nth_weekday(year, 9, 0, 1))      # Labor Day
    out.add(_nth_weekday(year, 11, 3, 4))     # Thanksgiving
    out.add(_observed(date(year, 12, 25)))    # Christmas
    return {d for d in out if d.year == year}


def nyse_early_closes(year: int) -> set[date]:
    """NYSE 13:00 ET early closes (rule-based, no network).

    Day after Thanksgiving, Christmas Eve, and July 3, whenever those fall on
    a weekday that is not itself a full holiday. 2026-10-20 audit P1-2.
    """
    candidates = {
        _nth_weekday(year, 11, 3, 4) + timedelta(days=1),
        date(year, 12, 24),
        date(year, 7, 3),
    }
    holidays = nyse_holidays(year)
    return {d for d in candidates
            if d.year == year and d.weekday() < 5 and d not in holidays}


def is_nyse_early_close(d: date) -> bool:
    return d in nyse_early_closes(d.year)


def nyse_close_minute(d: date) -> int:
    """Regular-session close in ET minutes since midnight (780 early, 960 normal)."""
    return 13 * 60 if is_nyse_early_close(d) else 16 * 60


def is_nyse_session(d: date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def _next_weekday(d: date) -> date:
    """下一个 NYSE 交易日 (含当天). 名称保留以兼容旧调用; 现在同时跳过交易所节假日."""
    while not is_nyse_session(d):
        d += timedelta(days=1)
    return d


def _market_date(now: datetime | None = None) -> str:
    """Return the trading date this process should reason about, in ET.

    After the US after-hours session ends, the next actionable session is the
    next weekday. This prevents a late-night restart from silently reusing
    yesterday's regime as tomorrow's premise.
    """
    now_et = now.astimezone(ET) if now else datetime.now(ET)
    d = now_et.date()
    if not is_nyse_session(d):
        d = _next_weekday(d)
    elif now_et.hour >= 20:
        d = _next_weekday(d + timedelta(days=1))
    return d.isoformat()

# 与 decision_agent.get_regime 的判定一致，把板块涨跌映射到 zone
def _pct_zone(p: float) -> str:
    if p <= -5: return "crash"
    if p <= -2: return "drop"
    if p <= -1: return "mild_drop"
    if p >=  5: return "surge"
    if p >=  2: return "pop"
    if p >=  1: return "mild_pop"
    return "normal"


def _fetch_spy_today_pct() -> Optional[float]:
    try:
        from data_feeds import safe_yf_ticker
        h = safe_yf_ticker("SPY", caller="regime_today").history(period="5d", interval="1d")
        if len(h) < 2: return None
        return float((h["Close"].iloc[-1] - h["Close"].iloc[-2]) / h["Close"].iloc[-2] * 100)
    except Exception:
        return None


def _fetch_spy_context() -> dict:
    """一次拉取 SPY，返回位置、ATR 与独立短线风格。"""
    try:
        from data_feeds import safe_yf_ticker
        h = safe_yf_ticker("SPY", caller="regime_today").history(period="80d", interval="1d")
        if len(h) < 21:
            return {}
        style = analyze_price_style(h["Close"], h["High"], h["Low"])
        metrics = style.get("metrics") or {}
        return {
            "spy_extension_pct": metrics.get("dist_ma50_pct"),
            "spy_dist_ma20_pct": metrics.get("dist_ma20_pct"),
            "spy_atr_ratio": metrics.get("atr_5_20_ratio"),
            "short_style": style,
        }
    except Exception as e:
        logger.warning(f"[regime] SPY 短线风格拉取失败: {e}")
        return {}


def _build_board_inputs() -> dict:
    """聚合 SOX 板块因子 + 宏观 + SPY。失败的字段填 None。"""
    out = {
        "sox_mkt_today_pct": None, "sox_mkt_5d_pct": None, "sox_mkt_20d_pct": None,
        "spy_today_pct":     None,
        "vix": None, "fg": None, "t10y2y": None,
    }
    # SOX 板块因子
    try:
        from pca_sox import fetch_returns, compute_factors
        returns = fetch_returns()
        if returns is not None and not returns.empty:
            factors = compute_factors(returns)
            mkt = factors["MKT"]
            out["sox_mkt_today_pct"] = float(mkt.iloc[-1] * 100)
            out["sox_mkt_5d_pct"]    = float(mkt.tail(5).mean() * 100)
            out["sox_mkt_20d_pct"]   = float(mkt.tail(20).mean() * 100)
    except Exception as e:
        logger.warning(f"[regime] SOX 因子拉取失败: {e}")
    # SPY 当日 + 子类指标 + 短线风格（与 HMM 慢周期严格分开）
    out["spy_today_pct"] = _fetch_spy_today_pct()
    out.update(_fetch_spy_context())
    # 宏观
    try:
        from data_feeds import fetch_vix, fetch_fear_greed
        out["vix"] = fetch_vix()
        out["fg"]  = (fetch_fear_greed() or {}).get("score")
    except Exception as e:
        logger.warning(f"[regime] VIX/F&G 拉取失败: {e}")
    try:
        from fred_feeds import fetch_fred
        out["t10y2y"] = (fetch_fred().get("T10Y2Y") or {}).get("value")
    except Exception as e:
        logger.warning(f"[regime] FRED 拉取失败: {e}")
    return out


def _classify(inp: dict) -> str:
    """
    板块级输入 → 交易 regime。
    base: bull_trending / overheated / recession_risk / risk_off / crisis / neutral
    Layer 1 新增 bull 3 子类:
      bull_extended : 现价远高于 MA50 (>10% extension)，强动量延续，**完全 disable REDUCE**
      bull_pulling  : 现价靠近 MA20 (回调买入区)，dip = BUY 机会
      bull_chop     : 宏观/日线偏多，但短线多项震荡指标共振
      neutral_chop  : 日线中性且短线震荡，收紧加仓并降低目标波动
    """
    # 2026-11-02 (审计 P2-6): SOX 多周期输入缺失时不能用 0 兜底 —— 那会把趋势伪造成 down、
    # 均线排列伪造成 bear, 照常写出一个"正常"标签. 缺失就如实返回 unknown, 由下游按保守处理.
    if inp.get("sox_mkt_5d_pct") is None or inp.get("sox_mkt_20d_pct") is None or (
            inp.get("sox_mkt_today_pct") is None and inp.get("spy_today_pct") is None):
        return "unknown"
    sox_today = inp.get("sox_mkt_today_pct") or 0
    spy_today = inp.get("spy_today_pct")     or 0
    sox_5d    = inp.get("sox_mkt_5d_pct")    or 0
    sox_20d   = inp.get("sox_mkt_20d_pct")   or 0

    board_today = min(sox_today, spy_today) if spy_today else sox_today
    macro = {"vix": inp.get("vix"), "fg_score": inp.get("fg"),
             "t10y2y": inp.get("t10y2y")}
    board_mkt = {
        "trend":    "up"   if sox_20d > 0      else "down",
        "ma_stack": "bull" if sox_5d  > sox_20d else "bear",
        "pct_chg":  board_today,
        "pct_chg_zone": _pct_zone(board_today),
    }
    try:
        from decision_agent import get_regime
        base = get_regime(macro, board_mkt)
    except Exception as e:
        logger.warning(f"[regime] classify 失败: {e}")
        return "neutral"

    # ``get_regime`` 的历史规则会把“单日跌幅<-2% + 趋势向下”也命名成
    # recession_risk。这里是系统级市场标签，必须区分价格风险与宏观衰退：
    # 曲线未倒挂时，只能称为 risk_off，不能误导成宏观衰退判断。
    if (base == "recession_risk" and (inp.get("t10y2y") is None or inp.get("t10y2y") >= 0)
            and board_mkt["pct_chg_zone"] == "drop" and board_mkt["trend"] == "down"):
        base = "risk_off"

    # 短线震荡是交易层 overlay，不改写 HMM 的慢周期背景。
    short_style = inp.get("short_style") or {}
    effective = effective_board_regime(base, short_style)
    if effective != base:
        return effective

    # 只有非震荡 bull_trending 才继续拆趋势位置子类。
    if base != "bull_trending":
        return base

    # 用 SPY 的位置 + 波动估算子类
    try:
        spy_extension = inp.get("spy_extension_pct")  # 现价 vs MA50
        if spy_extension is not None and spy_extension > 10:
            return "bull_extended"   # 强动量延续
        dist_ma20 = inp.get("spy_dist_ma20_pct")
        sox_20d   = inp.get("sox_mkt_20d_pct") or 0
        if dist_ma20 is not None and abs(dist_ma20) < 3:
            # 只有 20 天动量仍正（SOX 20d > 0），才算真回调而非崩盘穿越 MA20。
            # 回测证据: 2026-06-08 期间 17 个 bull_pulling 样本 avg -36.56%，
            # 因为 SOX 从 ATH 回落时会穿过 MA20，那一瞬被误标"回调低吸区"。
            if sox_20d > 0:
                return "bull_pulling"    # 接近 MA20 且慢周期上行 = 真回调
    except Exception:
        pass
    return "bull_trending"           # 默认还是粗 bull


def _alert_unknown_regime(inputs: dict) -> None:
    """系统级 regime 无法计算时每个 ET 日告警一次 (下游已按保守 risk_off 处理)."""
    try:
        import notifications
        event = "regime:unknown"
        if notifications._alert_sent_today(event, "warning"):
            return
        missing = [k for k in ("sox_mkt_today_pct", "sox_mkt_5d_pct", "sox_mkt_20d_pct", "spy_today_pct")
                   if inputs.get(k) is None]
        res = notifications.send_alert(
            f"⚠️ 今日系统级 regime 无法计算（缺少 {', '.join(missing)}），已按保守 risk_off 处理："
            f"仍可小仓位开仓（目标波动 0.08），请检查 SOX/SPY 数据源。", level="warning", dedup=False)
        if notifications.alert_delivered(res):
            notifications._record_alert_sent(event, "warning")
    except Exception as e:
        logger.warning(f"[regime] unknown 告警失败: {e}")


def detect_and_save_regime() -> dict:
    """pre-open 调用：算一次 → 写文件 → 返回 dict。"""
    try:
        inputs = _build_board_inputs()
        regime = _classify(inputs)
        now_utc = datetime.now(timezone.utc)
        today = _market_date(now_utc)
        base_regime = _classify({**inputs, "short_style": {}})
    except Exception:
        logger.warning("[regime] compute_failed; no new snapshot")
        raise
    effective_regime = conservative_if_unknown(regime)
    unknown_reason = _classify_unknown_reason(inputs) if is_unknown_regime(regime) else None
    info = {
        "date":   today,
        "regime": regime,
        "base_regime": base_regime,
        "short_style": inputs.get("short_style") or {},
        "ts":     now_utc.isoformat(),
        "ts_et":  now_utc.astimezone(ET).isoformat(),
        "inputs": inputs,
        "data_ok": regime != "unknown",
        # EVO-20261106-1: 只读研究字段 —— 分离"分类器原始结论"与"下游若按
        # conservative_if_unknown 消费会用到的有效结论", 以及 unknown 原因分类.
        # 不改任何映射/下单行为; 供离线研究按日期切 70/30 train/OOS 后比较.
        "raw_regime":        regime,
        "effective_regime":  effective_regime,
        "unknown_reason":    unknown_reason,
        "generated_at":      now_utc.isoformat(),
    }
    atomic_write_json(REGIME_STATE_PATH, info)
    if regime == "unknown":
        _alert_unknown_regime(inputs)
    return info


def _warn_stale(data: dict, expected: str) -> None:
    global _STALE_WARNED_FOR
    actual = data.get("date")
    key = f"{actual}->{expected}"
    if _STALE_WARNED_FOR == key:
        return
    _STALE_WARNED_FOR = key
    logger.warning(
        f"[regime] regime_state.json 已过期: date={actual!r}, "
        f"expected_market_date={expected!r}; 按 unknown → 保守 {CONSERVATIVE_FALLBACK_REGIME} 处理"
    )


def _load_state(*, allow_stale: bool = False) -> dict | None:
    if not REGIME_STATE_PATH.exists():
        return None
    try:
        data = json.loads(REGIME_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    if allow_stale:
        return data
    expected = _market_date()
    if data.get("date") != expected:
        _warn_stale(data, expected)
        return None
    return data


# 2026-11-02 (审计 P2-3): regime 未知 (数据缺失/状态过期/计算失败) 时的统一保守口径.
# 原来 "unknown" 是非空字符串, decision_agent 的 `if board_regime:` 把它当成正常标签,
# 规则落到 neutral 分支、仓位按 neutral 0.12 计算 —— 数据最不可靠时反而按中性开仓.
# 现在统一按 risk_off 处理 (仍允许小仓位, 目标波动 0.08), 不是停止交易.
UNKNOWN_REGIMES = frozenset({"", "unknown"})
CONSERVATIVE_FALLBACK_REGIME = "risk_off"

# EVO-20261106-1: unknown 来源四分类 + 兜底. 研究只读, 不改映射或下单.
UNKNOWN_REASON_SOURCE_MISSING   = "source_missing"     # 源数据缺失
UNKNOWN_REASON_STALE            = "stale"              # state 文件过期
UNKNOWN_REASON_COMPUTE_FAILED   = "compute_failed"     # 计算失败
UNKNOWN_REASON_MODEL_UNDECIDABLE = "model_undecidable"  # 模型无法判定
UNKNOWN_REASON_UNKNOWN          = "unknown"            # 无法还原原因
_REQUIRED_INPUT_KEYS = (
    "sox_mkt_today_pct", "sox_mkt_5d_pct", "sox_mkt_20d_pct", "spy_today_pct",
)


def _classify_unknown_reason(inputs: dict | None,
                              *, had_exception: bool = False) -> str:
    """只读分类: 为什么本次 regime 落到 unknown.

    与 ``_classify`` 中的 unknown 判定条件保持一致 ——
    SOX 5d/20d 必须非空, 且 SOX today 或 SPY today 至少一个非空. 不满足即判定为
    ``source_missing``. 计算过程中的异常由 ``had_exception`` 显式告知, 优先返回
    ``compute_failed``. 两类都排除后, 视为模型自身无法判定; 入参本身缺失则记为
    无法还原的 ``unknown``.
    """
    if had_exception:
        return UNKNOWN_REASON_COMPUTE_FAILED
    if not isinstance(inputs, dict):
        return UNKNOWN_REASON_UNKNOWN
    sox_5d = inputs.get("sox_mkt_5d_pct")
    sox_20d = inputs.get("sox_mkt_20d_pct")
    sox_today = inputs.get("sox_mkt_today_pct")
    spy_today = inputs.get("spy_today_pct")
    if sox_5d is None or sox_20d is None or (sox_today is None and spy_today is None):
        return UNKNOWN_REASON_SOURCE_MISSING
    return UNKNOWN_REASON_MODEL_UNDECIDABLE


def conservative_if_unknown(regime: str | None) -> str:
    """None / "" / "unknown" → risk_off; 其余原样返回."""
    if regime is None or str(regime).strip().lower() in UNKNOWN_REGIMES:
        return CONSERVATIVE_FALLBACK_REGIME
    return regime


def is_unknown_regime(regime: str | None) -> bool:
    """None / "" / "unknown" (大小写不敏感) 统一判定为 unknown."""
    if regime is None:
        return True
    return str(regime).strip().lower() in UNKNOWN_REGIMES


from contextvars import ContextVar
_regime_evidence = ContextVar("regime_evidence", default=None)


def read_regime_evidence():
    token = _regime_evidence.set(None)
    try:
        value = get_today_regime()
        return value, _regime_evidence.get()
    finally:
        _regime_evidence.reset(token)


def get_today_regime(default: str = "unknown") -> str:
    """轻量调用：读市场日期匹配的 regime；缺失/失效 fallback (default).

    F08 fix (2026-09-19, audit): 之前 fallback 'neutral' 让"数据缺失"和
    "真实 neutral" 无法区分, 关键 downstream 无法采取更保守 default. 现在默认
    返 'unknown'; 旧路径可显式传 default='neutral' 保留原行为.
    """
    data = _load_state()
    _regime_evidence.set(data)
    if not data:
        return default
    regime = data.get("regime")
    if not regime:
        return default
    return regime


def get_today_info(*, allow_stale: bool = False) -> dict:
    """完整的 regime info（含 inputs）。默认拒绝过期状态。"""
    return _load_state(allow_stale=allow_stale) or {}


def get_unknown_reason_now() -> str | None:
    """EVO-20261106-1 读时分类: 当前若按保守口径处理, unknown 的实际原因.

    - 文件不存在 → ``unknown`` (无法还原原因)
    - 文件日期 ≠ 今日市场日 → ``stale``
    - 文件存在且日期一致:
        · regime 非 unknown → None (不触发 fallback, 无原因)
        · regime 为 unknown 且已登记 ``unknown_reason`` → 直接返回
        · regime 为 unknown 缺字段 → 用当前 inputs 现算 (旧快照兼容)
    """
    data = _load_state(allow_stale=True)
    if not data:
        return UNKNOWN_REASON_UNKNOWN
    expected = _market_date()
    if data.get("date") != expected:
        return UNKNOWN_REASON_STALE
    regime = data.get("regime")
    if not is_unknown_regime(regime):
        return None
    stored = data.get("unknown_reason")
    if isinstance(stored, str) and stored:
        return stored
    return _classify_unknown_reason(data.get("inputs"))


_REGIME_LABEL = {
    "bull_trending":  "牛市延续 (追趋势, 偏多)",
    "bull_extended":  "牛市延伸 (强趋势, 防追高)",
    "bull_pulling":   "牛市回调 (等待确认后低吸)",
    "bull_chop":      "偏多震荡 (不把宏观偏多当追涨信号)",
    "neutral_chop":   "中性震荡 (提高加仓门槛)",
    "risk_off":       "风险收缩 (价格/板块急跌，非宏观衰退结论)",
    "overheated":     "过热警戒 (反转/减仓为主)",
    "recession_risk": "衰退风险 (避险偏向, 仅极端入场)",
    "crisis":         "危机防御 (现金为王, 几乎不动)",
    "neutral":        "中性 (无强方向)",
    "unknown":        "状态未知 (数据缺失/过期, 采用保守 default, 不当真中性)",
}


def format_regime_banner(info: dict) -> list[str]:
    """给 logger 用的醒目横幅。规则即前提。"""
    W = 76
    regime = info.get("regime", "neutral")
    label  = _REGIME_LABEL.get(regime, regime)
    inputs = info.get("inputs") or {}
    short_style = info.get("short_style") or inputs.get("short_style") or {}

    def _fmt(v, suffix=""):
        if v is None: return "N/A"
        return f"{v:+.2f}{suffix}" if isinstance(v, (int, float)) else str(v)

    lines = [
        "█" * W,
        f"█  今日 REGIME = {regime}  ({label})".ljust(W - 1) + "█",
        f"█  所有今日决策以此为前提（单股暴跌 ≤-5% 时该股 override 成 crisis）".ljust(W - 1) + "█",
        "█" * W,
        f"  输入: SOX 今日={_fmt(inputs.get('sox_mkt_today_pct'),'%'):>8}  "
        f"5日={_fmt(inputs.get('sox_mkt_5d_pct'),'%'):>8}  "
        f"20日={_fmt(inputs.get('sox_mkt_20d_pct'),'%'):>8}",
        f"        SPY 今日={_fmt(inputs.get('spy_today_pct'),'%'):>8}  "
        f"VIX={_fmt(inputs.get('vix')):>6}  "
        f"F&G={_fmt(inputs.get('fg')):>5}  "
        f"T10Y2Y={_fmt(inputs.get('t10y2y')):>6}",
        f"  短线风格: {short_style.get('style_zh', 'N/A')}  "
        f"震荡分={short_style.get('chop_score', 'N/A')}  "
        f"依据={short_style.get('reason', 'N/A')}",
        f"  写入: {REGIME_STATE_PATH.name}  ts={info.get('ts','')[:19]}",
    ]
    # 解读
    rules = {
        "bull_trending":  "  规则: 顺动量, 高残差 z>+2σ 跟仓；REDUCE 阈值放宽",
        "bull_extended":  "  规则: 趋势仍强，但严禁把慢周期标签理解为无条件追涨",
        "bull_pulling":   "  规则: 等待价格止跌与动量/期权流确认后再低吸",
        "bull_chop":      "  规则: 提高加仓门槛、降低目标波动、禁止仅凭宏观偏多追涨",
        "neutral_chop":   "  规则: 来回震荡，减少加仓频率，只做多因子确认",
        "risk_off":       "  规则: 板块价格急跌，暂停追涨、等待止跌；不解读为宏观衰退",
        "overheated":     "  规则: 反转候选, 低残差 z<-2σ 反弹；REDUCE 阈值收紧",
        "recession_risk": "  规则: 仅 |z|>2.5σ 才动, 反转策略 + 风控优先",
        "crisis":         "  规则: 不开新仓, 卫星仓全空, 核心仓减半",
        "neutral":        "  规则: 仅 |z|>3σ 极端才入场",
    }
    if regime in rules:
        lines.append(rules[regime])
    lines.append("=" * W)
    return lines


if __name__ == "__main__":
    info = detect_and_save_regime()
    for line in format_regime_banner(info):
        print(line)
