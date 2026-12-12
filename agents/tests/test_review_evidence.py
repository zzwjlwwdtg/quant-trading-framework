import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import decision_agent as da
import data_quality as dq
import paper_trader as pt
import trade_postmortem as pm


class Evidence(unittest.TestCase):
    def setUp(self):
        self.t = "2026-05-04T15:00:00+00:00"
        self.sell = dict(ticker="US.X",decision_ts="2026-05-05T15:00:00Z")
        self.buy = dict(side="BUY", order_id="X1", ticker="US.X", dry_run=False,
                        ts=self.t, trigger_price=3, decision={})
        self.context = SimpleNamespace(as_of=datetime.fromisoformat(self.t),thesis_snapshot={
            "version":"versionA", "effective_from":"2026-05-01T00:00:00Z",
            "whitelist_tickers":["X"],"blacklist_tickers":[], "soft_blacklist":{}})

    def test_only_frozen_version(self):
        with patch("thesis_config._load",side_effect=AssertionError("must not read latest")):
            self.assertIsNone(da._frozen_thesis("US.X",None))
            frozen = da._frozen_thesis("US.X", self.context)
            self.context.thesis_snapshot.update(version="versionB",whitelist_tickers=[],blacklist_tickers=["X"])
            self.sell["decision"]={"thesis_at_decision":frozen}
            result=pm.thesis_alignment_for(self.sell)
            self.assertEqual((result["label"],result["version"]),("contrary","versionA"))
            self.sell["decision_ts"]="2025-01-01T00:00:00Z"
            self.assertEqual(pm.thesis_alignment_for(self.sell)["label"],"insufficient_evidence")

    def test_future_unknown_and_inconsistent_policy(self):
        self.context.thesis_snapshot.update(blacklist_tickers=["X"])
        self.assertIsNone(da._frozen_thesis("US.X",self.context))
        self.context.thesis_snapshot.update(blacklist_tickers=[],effective_from="2027-01-01T00:00:00Z")
        self.assertIsNone(da._frozen_thesis("US.X",self.context))
        self.assertEqual(pm.thesis_alignment_for(self.sell)["label"],"insufficient_evidence")

    def test_snapshot_no_raw_prompts_and_no_wrong_buy(self):
        pt._annotate_trade(self.buy, {"claude_gate":{"verdict":"mock","raw":"private"}})
        snap=pm._matched_submission(self.buy,self.sell)
        self.assertNotIn("raw",snap["gate"])
        self.assertEqual(snap["stage"],"submitted")
        for changes in [{"entry_order_id":"X2"},{"decision_ts":self.t[:10]},{"ticker":"HK.X"},
                        {"decision_ts":"2026-05-01T00:00:00Z"}]:
            self.assertIsNone(pm._matched_submission(self.buy,dict(self.sell,**changes)))
        with patch.object(pm,"_find_entry_buy_event",return_value=self.buy):
            self.assertEqual(pm.load_entry_chain(dict(self.sell,entry_order_id="wrong"))["snapshot_source"],"missing")

    def test_no_dry_or_sale_snapshot(self):
        for extra in [{"side":"SELL"},{"dry_run":True},{"order_id":"DRY"}]:
            row=dict(self.buy,**extra)
            pt._annotate_trade(row,{})
            self.assertNotIn("entry_snapshot",row)

    def test_shadow_cannot_select_parameters(self):
        x=dq.assess_field_freshness_shadow("X",{"quote":True},{"X":{"quote":5}})
        self.assertIn("quote",x["unknown_fields"])
        x=dq.assess_field_freshness_shadow("X",{"quote":100},{})
        self.assertIn("quote",x["unknown_fields"])

    def test_fifo_rejects_ambiguous_or_invalid_entries(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        buy = dict(self.buy, qty=1)
        sale = dict(buy, side="SELL", order_id="S", ts=self.sell["decision_ts"])
        with TemporaryDirectory() as work, patch.object(pm, "SIGNALS", Path(work)):
            def pair(*rows):
                (Path(work) / "trade_log.jsonl").write_text(
                    "".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
                return pm._find_entry_buy_event("S", "US.X")
            self.assertEqual(pair(buy, sale), buy)
            self.assertIsNone(pair(buy, sale, sale))
            self.assertIsNone(pair(buy, buy, sale))
            self.assertIsNone(pair(dict(buy, ts="2026-05-06T00:00:00Z"), sale))
            self.assertIsNone(pair(dict(buy, qty="NaN"), sale))
            self.assertIsNone(pair(buy, dict(buy, order_id="X2"), dict(sale, qty=2)))
            self.assertEqual(pair(dict(buy, qty=2), dict(sale, order_id="P"), sale)["qty"], 2)
