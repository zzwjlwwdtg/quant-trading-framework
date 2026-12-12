"""EVO-20261106-1 只读研究字段回归.

目的:
  · regime_today 把 "分类器原始结论" / "保守映射后的有效结论" / "unknown 原因"
    冻结到 regime_state.json, 不改映射或下单.
  · decision_agent 在每条决策结果里标明 regime 来源 (直接/unknown→保守/逐票回退),
    方便后续按 cohort 做离线研究.
  · research_validation 提供 UNKNOWN_FALLBACK 预注册协议 + 70/30 切分 + 结构性准入
    核对; 不做方向/CI 推断, 不授权交易变更.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

AGENTS_DIR = Path(__file__).resolve().parents[1]
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

import regime_today as rt
import decision_agent as da
import research_validation as rv


FULL_INPUTS = {
    "sox_mkt_today_pct": -1.0, "sox_mkt_5d_pct": -2.0, "sox_mkt_20d_pct": -3.0,
    "spy_today_pct": -0.5, "vix": 18, "fg": 40, "t10y2y": 0.4,
}


class UnknownReasonClassifier(unittest.TestCase):
    """_classify_unknown_reason 必须能把四种原因分开."""

    def test_source_missing_for_sox_gaps(self):
        for key in ("sox_mkt_5d_pct", "sox_mkt_20d_pct"):
            self.assertEqual(
                rt._classify_unknown_reason({**FULL_INPUTS, key: None}),
                rt.UNKNOWN_REASON_SOURCE_MISSING, key)

    def test_source_missing_when_both_today_fields_absent(self):
        self.assertEqual(
            rt._classify_unknown_reason({**FULL_INPUTS,
                                          "sox_mkt_today_pct": None,
                                          "spy_today_pct": None}),
            rt.UNKNOWN_REASON_SOURCE_MISSING)

    def test_compute_failed_takes_priority(self):
        # 即使入参看起来齐全, 显式告知计算抛异常 → compute_failed
        self.assertEqual(
            rt._classify_unknown_reason(FULL_INPUTS, had_exception=True),
            rt.UNKNOWN_REASON_COMPUTE_FAILED)

    def test_full_inputs_fallback_to_model_undecidable(self):
        # 入参齐全却仍 unknown → 判定为 model_undecidable (保留给模型兜底路径)
        self.assertEqual(
            rt._classify_unknown_reason(FULL_INPUTS),
            rt.UNKNOWN_REASON_MODEL_UNDECIDABLE)

    def test_non_dict_input_is_unknown_reason_unknown(self):
        self.assertEqual(rt._classify_unknown_reason(None),
                          rt.UNKNOWN_REASON_UNKNOWN)


class DetectAndSaveRecordsNewFields(unittest.TestCase):
    """detect_and_save_regime 必须把 raw/effective/unknown_reason 都写到 state."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="evo20261106_1_rt_")
        self.addCleanup(self._tmpdir.cleanup)
        self.state_path = Path(self._tmpdir.name) / "regime_state.json"

    def _run_with(self, inputs):
        with patch.object(rt, "REGIME_STATE_PATH", self.state_path), \
             patch.object(rt, "_build_board_inputs", return_value=inputs), \
             patch.object(rt, "_alert_unknown_regime"):
            return rt.detect_and_save_regime()

    def test_unknown_regime_records_reason_and_effective(self):
        missing = {**FULL_INPUTS, "sox_mkt_5d_pct": None,
                   "sox_mkt_20d_pct": None}
        info = self._run_with(missing)
        self.assertEqual(info["regime"], "unknown")
        self.assertEqual(info["raw_regime"], "unknown")
        self.assertEqual(info["effective_regime"],
                          rt.CONSERVATIVE_FALLBACK_REGIME)
        self.assertEqual(info["unknown_reason"],
                          rt.UNKNOWN_REASON_SOURCE_MISSING)
        self.assertIn("generated_at", info)
        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        for k in ("raw_regime", "effective_regime", "unknown_reason",
                  "generated_at"):
            self.assertIn(k, persisted, k)

    def test_normal_regime_has_null_reason_and_matching_effective(self):
        with patch.object(rt, "REGIME_STATE_PATH", self.state_path), \
             patch.object(rt, "_build_board_inputs", return_value=FULL_INPUTS), \
             patch.object(rt, "_classify", return_value="bull_trending"), \
             patch.object(rt, "_alert_unknown_regime"):
            info = rt.detect_and_save_regime()
        self.assertEqual(info["regime"], "bull_trending")
        self.assertEqual(info["raw_regime"], "bull_trending")
        self.assertEqual(info["effective_regime"], "bull_trending")
        self.assertIsNone(info["unknown_reason"])

    def test_compute_failure_does_not_publish_invented_state(self):
        self.state_path.write_text("unchanged", encoding="utf-8")
        with patch.object(rt, "_classify", side_effect=RuntimeError("classify crashed")):
            with self.assertRaisesRegex(RuntimeError, "classify crashed"):
                self._run_with(FULL_INPUTS)
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), "unchanged")


class GetUnknownReasonNow(unittest.TestCase):
    """get_unknown_reason_now 读时分类: stale / unknown / stored reason."""

    def test_missing_state_file_is_unknown_reason_unknown(self):
        with patch.object(rt, "_load_state", return_value=None):
            self.assertEqual(rt.get_unknown_reason_now(),
                              rt.UNKNOWN_REASON_UNKNOWN)

    def test_stale_state_detected_at_read_time(self):
        stale = {"regime": "bull_trending", "date": "1999-01-01",
                 "inputs": FULL_INPUTS}
        with patch.object(rt, "_load_state", return_value=stale), \
             patch.object(rt, "_market_date", return_value="2026-11-19"):
            self.assertEqual(rt.get_unknown_reason_now(),
                              rt.UNKNOWN_REASON_STALE)

    def test_non_unknown_regime_returns_none(self):
        fresh = {"regime": "bull_trending", "date": "2026-11-19",
                 "inputs": FULL_INPUTS}
        with patch.object(rt, "_load_state", return_value=fresh), \
             patch.object(rt, "_market_date", return_value="2026-11-19"):
            self.assertIsNone(rt.get_unknown_reason_now())

    def test_stored_reason_wins(self):
        state = {"regime": "unknown", "date": "2026-11-19",
                 "inputs": FULL_INPUTS,
                 "unknown_reason": rt.UNKNOWN_REASON_COMPUTE_FAILED}
        with patch.object(rt, "_load_state", return_value=state), \
             patch.object(rt, "_market_date", return_value="2026-11-19"):
            self.assertEqual(rt.get_unknown_reason_now(),
                              rt.UNKNOWN_REASON_COMPUTE_FAILED)

    def test_legacy_state_without_reason_backfills_from_inputs(self):
        # 老版本写的 state 没 unknown_reason 字段, 要用 inputs 现算
        missing = {**FULL_INPUTS, "sox_mkt_5d_pct": None}
        state = {"regime": "unknown", "date": "2026-11-19", "inputs": missing}
        with patch.object(rt, "_load_state", return_value=state), \
             patch.object(rt, "_market_date", return_value="2026-11-19"):
            self.assertEqual(rt.get_unknown_reason_now(),
                              rt.UNKNOWN_REASON_SOURCE_MISSING)


class RegimeSourceResolver(unittest.TestCase):
    """_resolve_regime_source / _build_regime_source_meta 枚举三种来源."""

    def test_unknown_input_maps_to_unknown_fallback(self):
        self.assertEqual(da._resolve_regime_source("unknown", "risk_off"),
                          da.REGIME_SOURCE_UNKNOWN_FALLBACK)
        self.assertEqual(da._resolve_regime_source("", "risk_off"),
                          da.REGIME_SOURCE_UNKNOWN_FALLBACK)

    def test_none_input_maps_to_per_ticker(self):
        self.assertEqual(da._resolve_regime_source(None, None),
                          da.REGIME_SOURCE_PER_TICKER)

    def test_real_label_stays_as_board(self):
        self.assertEqual(da._resolve_regime_source("risk_off", "risk_off"),
                          da.REGIME_SOURCE_BOARD_LIVE)
        self.assertEqual(da._resolve_regime_source("bull_trending", "bull_trending"),
                          da.REGIME_SOURCE_BOARD_LIVE)

    def test_meta_has_all_research_fields(self):
        with patch("regime_today.get_unknown_reason_now",
                    return_value=rt.UNKNOWN_REASON_SOURCE_MISSING):
            meta = da._build_regime_source_meta("unknown",
                                                 rt.CONSERVATIVE_FALLBACK_REGIME)
        self.assertEqual(meta["board_regime_raw"], "unknown")
        self.assertEqual(meta["board_regime_effective"],
                          rt.CONSERVATIVE_FALLBACK_REGIME)
        self.assertEqual(meta["board_regime_source"],
                          da.REGIME_SOURCE_UNKNOWN_FALLBACK)
        self.assertEqual(meta["regime_unknown_reason"],
                          rt.UNKNOWN_REASON_SOURCE_MISSING)
        self.assertIn("regime_recorded_at", meta)

    def test_meta_reason_omitted_for_live_regime(self):
        # board_regime 直接是真标签时, 不查 unknown reason
        with patch("regime_today.get_unknown_reason_now",
                    return_value=rt.UNKNOWN_REASON_UNKNOWN) as called:
            meta = da._build_regime_source_meta("bull_trending", "bull_trending")
        called.assert_not_called()
        self.assertIsNone(meta["regime_unknown_reason"])


class DecisionAttachesRegimeSource(unittest.TestCase):
    """端到端: get_decision 返回里要带 regime_source 诊断字段."""

    _MARKET = {"ticker": "TQQQ", "price": 70.0, "pct_chg": 0.4, "rsi_14": 55,
               "trend": "up", "ma_stack": "bull", "vol_ratio": 1.0,
               "cum_5d_pct": 1.0}
    _EVENTS = {"days_to_event": 99, "breaking_news": False,
               "risk_level": "moderate"}

    def _call(self, live_regime):
        with patch("regime_today.get_today_regime", return_value=live_regime), \
             patch("regime_today.get_unknown_reason_now",
                    return_value=rt.UNKNOWN_REASON_SOURCE_MISSING):
            return da.get_decision(self._MARKET, self._EVENTS,
                                    macro={"vix": 18})

    def test_unknown_live_regime_tags_decision_as_unknown_fallback(self):
        r = self._call("unknown")
        self.assertEqual(r["board_regime_raw"], "unknown")
        self.assertEqual(r["board_regime_effective"],
                          rt.CONSERVATIVE_FALLBACK_REGIME)
        self.assertEqual(r["board_regime_source"],
                          da.REGIME_SOURCE_UNKNOWN_FALLBACK)
        self.assertEqual(r["regime_unknown_reason"],
                          rt.UNKNOWN_REASON_SOURCE_MISSING)
        self.assertEqual(r["regime"], rt.CONSERVATIVE_FALLBACK_REGIME)

    def test_normal_live_regime_tags_as_board_live(self):
        r = self._call("bull_trending")
        self.assertEqual(r["board_regime_raw"], "bull_trending")
        self.assertEqual(r["board_regime_effective"], "bull_trending")
        self.assertEqual(r["board_regime_source"],
                          da.REGIME_SOURCE_BOARD_LIVE)
        self.assertIsNone(r["regime_unknown_reason"])


class UnknownFallbackProtocol(unittest.TestCase):
    """make_unknown_fallback_protocol: 预注册协议的硬性闸门."""

    _BASE = {
        "registered_at": "2026-10-01T00:00:00+00:00",
        "development_started_at": "2026-10-02T00:00:00+00:00",
        "registration_receipt": "reg-123",
        "data_version": "v2026-10-01",
        "data_sha256": "a" * 64,
        "code_version": "sha-abc",
        "calendar_version": "cal-2026-10",
        "historical_oos_used": False,
    }

    def test_historical_protocol_is_sealed(self):
        p = rv.make_unknown_fallback_protocol(**self._BASE)
        self.assertEqual(p["spec"]["proposal"], "EVO-20261106-1")
        self.assertEqual(p["protocol_sha256"],
                          rv.unknown_fallback_digest({k: v for k, v in p.items()
                                                      if k != "protocol_sha256"}))
        self.assertIsNone(p["oos"])

    def test_registration_must_precede_development(self):
        with self.assertRaises(ValueError):
            rv.make_unknown_fallback_protocol(
                **{**self._BASE,
                   "registered_at":          "2026-10-02T00:00:00+00:00",
                   "development_started_at": "2026-10-02T00:00:00+00:00"})

    def test_prospective_oos_needs_end_date(self):
        with self.assertRaises(ValueError):
            rv.make_unknown_fallback_protocol(
                **{**self._BASE, "historical_oos_used": True})

    def test_prospective_oos_end_must_follow_registration(self):
        with self.assertRaises(ValueError):
            rv.make_unknown_fallback_protocol(
                **{**self._BASE, "historical_oos_used": True,
                   "prospective_end": "2026-09-30"})

    def test_prospective_oos_captures_end(self):
        p = rv.make_unknown_fallback_protocol(
            **{**self._BASE, "historical_oos_used": True,
               "prospective_end": "2027-03-01"})
        self.assertEqual(p["oos"][1], "2027-03-01")

    def test_data_sha256_must_be_hex(self):
        with self.assertRaises(ValueError):
            rv.make_unknown_fallback_protocol(**{**self._BASE, "data_sha256": "zz"})


class CohortSummary(unittest.TestCase):
    """summarize_unknown_fallback_cohort: 70/30 切分 + 结构性准入."""

    def _row(self, day_offset, source, effective, **extras):
        base_day = f"2026-{((day_offset - 1) // 30) + 1:02d}-{((day_offset - 1) % 30) + 1:02d}"
        row = {
            "date":                    base_day,
            "ticker":                  "TQQQ",
            "side":                    "long",
            "board_regime_source":     source,
            "board_regime_effective":  effective,
            "mae_5d_pct":              -1.2,
            "prior_vol":               0.02,
        }
        row.update(extras)
        return row

    def test_split_puts_later_days_in_oos_only(self):
        rows = [self._row(i, "board_regime", "risk_off") for i in range(1, 21)]
        summary = rv.summarize_unknown_fallback_cohort(rows)
        self.assertLessEqual(summary["train"]["n_rows"], 20)
        self.assertGreaterEqual(summary["oos"]["n_rows"], 1)
        self.assertEqual(summary["train"]["n_rows"] + summary["oos"]["n_rows"], 20)

    def test_cohort_counts_split_correctly(self):
        rows = []
        for i in range(1, 51):
            rows.append(self._row(i, "unknown_to_conservative",
                                    "risk_off"))
            rows.append(self._row(i, "board_regime", "risk_off"))
        summary = rv.summarize_unknown_fallback_cohort(rows)
        for key in ("train", "oos"):
            period = summary[key]
            self.assertEqual(period["unknown_n"], period["risk_off_n"],
                              f"每日两组都贡献 1 条, {key} 两组数应相等")

    def test_structural_admission_requires_30_days(self):
        rows = []
        for i in range(1, 21):   # 只 20 天 → 不足 30 天门槛
            rows.append(self._row(i, "unknown_to_conservative", "risk_off"))
            rows.append(self._row(i, "board_regime", "risk_off"))
        summary = rv.summarize_unknown_fallback_cohort(rows)
        self.assertFalse(summary["admission"]["structural_passed"])

    def test_completeness_counts_missing_fields(self):
        rows = []
        for i in range(1, 21):
            r = self._row(i, "unknown_to_conservative", "risk_off")
            if i % 2 == 0:
                r["mae_5d_pct"] = None     # 50% 条目缺主指标
            rows.append(r)
        summary = rv.summarize_unknown_fallback_cohort(rows)
        self.assertLess(summary["train"]["completeness"], 0.95)
        self.assertFalse(summary["admission"]["gates"]["train"]["completeness_ok"])

    def test_research_only_flag_is_declared(self):
        rows = [self._row(1, "unknown_to_conservative", "risk_off")]
        summary = rv.summarize_unknown_fallback_cohort(rows)
        self.assertTrue(summary["research_only"])
        self.assertFalse(summary["trading_authorized"])


if __name__ == "__main__":
    raise SystemExit(
        "Run the suite from agents/: python -m unittest discover -s tests -t . "
        "Direct runs bypass tests/__init__.py isolation and can touch live files."
    )
