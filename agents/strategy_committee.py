"""将现有策略回测与投委会意见合并为离线影子研究报告。"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from research_validation import MIN_OOS_TRADES


ROLES = ("bull", "bear", "risk", "portfolio")
VERDICTS = {"CLEAR", "CONCERN", "REJECT"}
REVIEW_PROVIDERS = {"anthropic", "google", "openai"}
REVIEW_FIELDS = ("candidate_id", "role", "provider", "model", "verdict", "reason")


def _required_text(record: dict, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 必须是非空文本")
    return value.strip()


def _read_reviews(reviews: list[dict]) -> dict[str, dict[str, dict]]:
    if not isinstance(reviews, list):
        raise ValueError("审核文件必须是 JSON 数组")
    by_candidate = defaultdict(dict)
    for item in reviews:
        if not isinstance(item, dict):
            raise ValueError("审核记录必须是 JSON 对象")
        review = {key: _required_text(item, key) for key in REVIEW_FIELDS}
        candidate_id, role = review["candidate_id"], review["role"]
        if role not in ROLES or review["verdict"] not in VERDICTS:
            raise ValueError(f"无效的审核角色或结论：{candidate_id}/{role}")
        if role in by_candidate[candidate_id]:
            raise ValueError(f"同一候选重复审核：{candidate_id}/{role}")
        review["provider"] = review["provider"].casefold()
        if review["provider"] not in REVIEW_PROVIDERS:
            raise ValueError(f"不支持的审核供应商：{review['provider']}")
        by_candidate[candidate_id][role] = review
    return dict(by_candidate)


def _evidence_status(row: dict) -> tuple[str, list[str]]:
    evidence = row.get("walk_forward")
    if not isinstance(evidence, dict) or (
        evidence.get("method") != "purged_walk_forward"
        or evidence.get("sampling") != "non_overlapping"
        or evidence.get("train_used_for_fitting") is not False
    ):
        return "EVIDENCE_MISSING", ["missing_supported_walk_forward"]
    sample_count, passed = evidence.get("oos_n"), evidence.get("passed")
    admission = evidence.get("admission")
    failed = admission.get("failed") if isinstance(admission, dict) else None
    if (
        type(sample_count) is not int or sample_count < 0
        or not isinstance(passed, bool)
        or not isinstance(failed, list)
        or not all(isinstance(reason, str) and reason for reason in failed)
        or passed != (not failed)
        or (passed and sample_count < MIN_OOS_TRADES)
    ):
        return "EVIDENCE_MISSING", ["inconsistent_walk_forward"]
    if not passed:
        status = "INSUFFICIENT_SAMPLE" if sample_count < MIN_OOS_TRADES else "BACKTEST_REJECTED"
        return status, failed
    return "BACKTEST_PASSED", []


def _disposition(evidence_status: str, reviews: dict[str, dict]) -> str:
    if evidence_status != "BACKTEST_PASSED":
        return evidence_status
    verdicts = {review["verdict"] for review in reviews.values()}
    if "REJECT" in verdicts:
        return "COMMITTEE_REJECTED"
    if "CONCERN" in verdicts:
        return "NEEDS_FOLLOWUP"
    if len(reviews) != len(ROLES):
        return "REVIEWS_REQUIRED"
    if len({review["provider"] for review in reviews.values()}) < 2:
        return "INDEPENDENT_PROVIDER_REQUIRED"
    return "SHADOW_READY"


def build_report(backtests: list[bytes], reviews: list[dict], *, as_of: datetime,
                 source_zone: ZoneInfo | None = None) -> dict[str, Any]:
    """以完整回测文件的 SHA-256 将审核意见绑定到特定的证据版本。"""
    if type(MIN_OOS_TRADES) is not int or MIN_OOS_TRADES <= 0:
        raise ValueError("MIN_OOS_TRADES 必须为正整数")
    if as_of.utcoffset() is None:
        raise ValueError("as_of 必须带时区")
    audit = _read_reviews(reviews)
    candidates = {}
    for raw in backtests:
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("回测文件必须含 results 数组")
        ticker = _required_text(data, "ticker")
        generated_at = datetime.fromisoformat(_required_text(data, "ts"))
        timezone_assumed = generated_at.utcoffset() is None
        if timezone_assumed:
            if source_zone is None:
                raise ValueError(f"{ticker} 的回测时间缺少时区，请明确指定旧数据的 --source-zone")
            generated_at = generated_at.replace(tzinfo=source_zone)
        if generated_at > as_of:
            raise ValueError(f"{ticker} 的回测生成时间晚于报告时点")
        source_hash = hashlib.sha256(raw).hexdigest()
        for row in data["results"]:
            if not isinstance(row, dict):
                raise ValueError("每条回测结果必须是 JSON 对象")
            rule_id = _required_text(row, "id")
            candidate_id = hashlib.sha256(f"{source_hash}:{rule_id}".encode()).hexdigest()
            if candidate_id in candidates:
                raise ValueError(f"回测结果重复：{ticker}/{rule_id}")
            evidence_status, blockers = _evidence_status(row)
            opinions = audit.pop(candidate_id, {})
            candidates[candidate_id] = {
                "candidate_id": candidate_id,
                "ticker": ticker,
                "proposal": {key: row.get(key) for key in ("id", "name", "action", "conditions", "hold")},
                "backtest_at": generated_at.isoformat(),
                "timezone_assumed": timezone_assumed,
                "backtest_sha256": source_hash,
                "walk_forward": row.get("walk_forward"),
                "evidence_status": evidence_status,
                "evidence_blockers": blockers,
                "reviews": [opinions[role] for role in ROLES if role in opinions],
                "missing_roles": [role for role in ROLES if role not in opinions],
                "disposition": _disposition(evidence_status, opinions),
            }
    if audit:
        raise ValueError(f"审核引用未知或已变更的回测证据：{', '.join(sorted(audit))}")
    rows = list(candidates.values())
    return {
        "schema_version": 1,
        "scope": "OFFLINE_SHADOW_RESEARCH",
        "review_provenance": "SELF_REPORTED_UNVERIFIED",
        "as_of": as_of.astimezone(timezone.utc).isoformat(),
        "counts": dict(sorted(Counter(row["disposition"] for row in rows).items())),
        "candidates": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backtest", nargs="+", type=Path, help="现有 backtest_*.json 文件")
    parser.add_argument("--reviews", type=Path, help="绑定 candidate_id 的审核回执 JSON 数组")
    parser.add_argument("--as-of", help="带时区的 ISO 8601 时点，默认当前时间")
    parser.add_argument("--source-zone", help="无时区的旧回测时间戳所属时区，必须明确指定")
    args = parser.parse_args()
    try:
        as_of = datetime.fromisoformat(args.as_of) if args.as_of else datetime.now(timezone.utc)
        reviews = json.loads(args.reviews.read_bytes()) if args.reviews else []
        source_zone = ZoneInfo(args.source_zone) if args.source_zone else None
        report = build_report([path.read_bytes() for path in args.backtest], reviews, as_of=as_of,
                              source_zone=source_zone)
        print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    except (OSError, ValueError, ZoneInfoNotFoundError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
