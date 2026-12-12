"""Offline diagnostics. No order routing, data fetching or threshold selection."""
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import math
import sqlite3
from contextlib import closing
from statistics import mean, median


def number(x):
    if type(x) not in (int, float) or not math.isfinite(x):
        raise ValueError("expected finite number")
    return x


def concentration(weights, groups):
    """Shares in percent of NAV. HHI is normalized within invested capital."""
    sectors = defaultdict(float)
    for tk, pct in weights.items():
        if not tk or number(pct) < 0:
            raise ValueError("invalid long weight")
        sectors[groups.get(tk) or "unmapped"] += pct
    total = sum(weights.values())
    hhi = sum((w / total)**2 for w in weights.values()) if total else None
    return dict(total_pct=total, groups_pct=dict(sectors), hhi=hhi,
                effective_names=1 / hhi if hhi else None,
                largest_pct=max(weights.values(), default=0))


def allocation_audit(template, threshold, floor, targets, eligible, factors):
    """Describe the plan, without resizing it. Ablations are not P&L."""
    groups = {tk: cfg["class"] for tk, cfg in template.items()}
    caps = {tk: cfg["max_pct"] for tk, cfg in template.items()}
    report = dict(template_total_pct=sum(caps.values()),
                  below_entry_band=sorted(t for t, v in caps.items() if 0 < v < threshold),
                  above_base_pct={t: round(v-caps[t], 6) for t, v in targets.items() if v > caps[t]},
                  over_budget_pct=max(0, round(sum(eligible.values()) + floor - 100, 6)),
                  model=concentration(targets, groups), eligible=concentration(eligible, groups),
                  factors=factors, omit_one_delta_pp={}, simultaneous={})
    for tk, terms in factors.items():
        if round(math.prod(terms.values()), 2) != targets[tk]:
            raise ValueError("weight trace mismatch")
        changed = [k for k, v in terms.items() if k != "base" and v != 1]
        if len(changed) > 1:
            report["simultaneous"][tk] = changed
        for k in changed:
            # Rebuild rather than divide: a liquidity multiplier can be zero.
            without = math.prod(v for key, v in terms.items() if key != k)
            delta = round(round(without, 2) - targets[tk], 2)
            report["omit_one_delta_pp"].setdefault(tk, {})[k] = delta
    return report

def _time(value):
    t = datetime.fromisoformat(value)
    if t.utcoffset() is None:
        raise ValueError("timezone required")
    return t.astimezone(timezone.utc)


def _net(arm):
    # Equal notional, same horizon. Inputs in basis points including both legs.
    gross, cost = number(arm["gross_bp"]), number(arm["cost_bp"])
    if cost < 0:
        raise ValueError("negative cost")
    return number(gross - cost)


def paired_effect(kind, rows, *, cutoff):
    """One decision, two replay arms. Positive means keeping the gate/stop helped.
    Refuse incomplete, duplicated or mismatched pairs instead of dropping losers.
    """
    labels = {"gate": {"APPROVE", "HOLD", "CAUTION"},
              "stop": {"STOP"}}
    seen, days, counts = set(), defaultdict(list), Counter()
    intervals = {}
    helped = hurt = tied = 0
    for r in rows:
        key = r["decision_id"]
        symbol = r["ticker"]
        start, end = _time(r["at"]), _time(r["end"])
        session = date.fromisoformat(r["session"]).isoformat()
        if (start.date() - date.fromisoformat(session)).days not in (0, 1):
            raise ValueError("wrong session")
        if not isinstance(key, str) or not key or key in seen or not symbol or r["label"] not in labels[kind]:
            raise ValueError("duplicate, unlabeled or ambiguous event")
        if not (_time(r["available_at"]) <= start < end <= _time(r["known_at"]) <= _time(cutoff)):
            raise ValueError("future or incomplete observation")
        if r.get("fallback") is not False:
            raise ValueError("fallback cannot be attributed to a policy")
        first, last = intervals.get(session, (start, end))
        intervals[session] = min(first, start), max(last, end)
        seen.add(key)
        counts[r["label"]] += 1
        arms = (r["with_rule"], r["without_rule"])
        for arm in arms:
            if (arm["decision_id"] != key or arm["ticker"] != symbol
                    or _time(arm["end"]) != end or _time(arm["at"]) != start
                    or number(arm["notional"]) <= 0):
                raise ValueError("mismatched pair")
        if arms[0]["notional"] != arms[1]["notional"]:
            raise ValueError("different capital")
        diff = number(_net(arms[0]) - _net(arms[1]))
        days[session].append(diff)
        helped += diff > 0
        hurt += diff < 0
        tied += diff == 0
    if not days:
        raise ValueError("no evidence")
    windows = [intervals[k] for k in sorted(days)]
    if any(a[1] > b[0] for a, b in zip(windows, windows[1:])):
        raise ValueError("overlapping session outcomes")
    daily = [mean(days[k]) for k in sorted(days)]
    from statistics import stdev
    se = stdev(daily) / math.sqrt(len(daily)) if len(daily) > 1 else None
    return dict(kind=kind, se_bp=se, events=len(seen), sessions=len(days), counts=dict(counts),
                helped=helped, hurt=hurt, tied=tied,
                mean_session_bp=mean(daily), median_session_bp=median(daily),
                research_only=True, trading_authorized=False)


def common_risk(day, opening_weights_pct, groups, returns_by_date, *, sessions=None):
    """Use opening holdings only. Never infer realized exposure from model targets."""
    from portfolio_analytics import common_exposure_day
    summary = concentration(opening_weights_pct, groups)
    # Product returns (including leveraged products), not look-through exposure.
    if not sessions or day not in sessions or list(sessions) != sorted(set(sessions)):
        return dict(concentration=summary, decomposition={"common_factor_loss": None,
                    "reason": "missing_exchange_calendar"}, trading_authorized=False)
    i = sessions.index(day)
    window = sessions[max(i-120, 0):i+1]
    if len(window) != 121 or any(d not in returns_by_date for d in window):
        return dict(concentration=summary, decomposition={"common_factor_loss": None,
                    "reason": "incomplete_sessions"}, trading_authorized=False)
    returns_by_date = {d: returns_by_date[d] for d in window}
    positions = [dict(ticker=t, weight=w / 100) for t, w in opening_weights_pct.items()]
    return dict(concentration=summary, decomposition=common_exposure_day(
        day, positions, returns_by_date), trading_authorized=False)


def digest(obj):
    return sha256(json.dumps(obj, sort_keys=True, allow_nan=False,
                             separators=(",", ":")).encode()).hexdigest()


# Independent registrar must provision an audited public key before evaluation.
# A caller-supplied digest or public key is never a registration receipt.
_REGISTRAR_PUBLIC_KEY = None


def verify_receipt(kind, payload, signature):
    if not _REGISTRAR_PUBLIC_KEY or not signature:
        raise ValueError("independent registration unavailable")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(_REGISTRAR_PUBLIC_KEY))
    key.verify(bytes.fromhex(signature), (kind + ":" + digest(payload)).encode())


def inventory(rows):
    # Hash the entire pre-outcome envelope, including stake, quote, version,
    # label, eligibility and as-of times. Never reselect rows by realized P&L.
    return digest(sorted(digest({k: v for k,v in row.items()
                                if k not in {"with_rule", "without_rule", "known_at"}})
                         for row in rows))


def evaluate_once(db, plan, registered_digest, train, holdout, *, receipt=None, seal=None):
    """Persistent local one-shot record for an independently registered protocol.
    Unique study family and disjoint holdout periods. A pass only permits review.
    """
    if str(db) in ("", ":memory:"):
        raise ValueError("persistent registry required")
    if digest(plan) != registered_digest or plan["kind"] not in ("gate", "stop"):
        raise ValueError("unregistered protocol")
    if not plan["family"] or not plan["version"] or not plan["replay_method"]:
        raise ValueError("missing protocol identity")
    protocol = {k: v for k,v in plan.items() if k not in ("train_inventory","holdout_inventory")}
    verify_receipt("protocol", protocol, receipt)
    verify_receipt("inventory", plan, seal)
    days = plan["min_sessions"]
    if type(days) is not int or days < 30 or number(plan["min_bp"]) < 0 or type(plan.get("family_size")) is not int or plan["family_size"] < 1:
        raise ValueError("invalid registered limits")
    train_end, test_start, test_end = map(_time, (
        plan["training_end"], plan["test_start"], plan["test_end"]))
    if not (_time(plan["training_start"]) < train_end < test_start < test_end
            and _time(plan["registered_at"]) < test_start and test_end <= _time(plan["cutoff"])
            <= datetime.now(timezone.utc)):
        raise ValueError("invalid windows or registration time")

    with closing(sqlite3.connect(db, timeout=5)) as con, con:
        con.execute("""CREATE TABLE IF NOT EXISTS trials(
            family TEXT PRIMARY KEY, protocol TEXT UNIQUE, start TEXT, end TEXT,
            input_hash TEXT, verdict TEXT, result TEXT)""")
        for verb in ("DELETE", "UPDATE"):
            con.execute(f"""CREATE TRIGGER IF NOT EXISTS no_{verb} BEFORE {verb} ON trials
                            BEGIN SELECT RAISE(ABORT, 'append only'); END""")
        con.execute("BEGIN IMMEDIATE")
        for row in con.execute("SELECT family, protocol, start, end, input_hash, verdict, result FROM trials ORDER BY rowid"):
            stored = json.loads(row[-1])
            if stored.pop("record_hash", None) != digest([list(row[:-1]), stored]):
                raise ValueError("unsealed or modified registry")
        start, end = test_start.isoformat(), test_end.isoformat()
        if con.execute("""SELECT 1 FROM trials WHERE family=? OR
                           (start<=? AND end>=?)""", (plan["family"], end, start)).fetchone():
            raise ValueError("already consumed family or holdout")
        result = {"trading_authorized": False, "protocol": registered_digest, "plan": plan,
                  "verdict": "INSUFFICIENT_EVIDENCE"}
        try:
            seen = set()
            for name, rows, lower, upper in (
                    ("train", train, _time(plan["training_start"]), train_end),
                    ("holdout", holdout, test_start, test_end)):
                if not rows or inventory(rows) != plan[name+"_inventory"]:
                    raise ValueError("incomplete inventory")
                for r in rows:
                    if (r["decision_id"] in seen or r["version"] != plan["version"]
                            or r["replay_method"] != plan["replay_method"]
                            or not lower <= _time(r["at"]) < _time(r["end"]) <= upper):
                        raise ValueError("contamination or boundary crossing")
                    seen.add(r["decision_id"])
                stats = paired_effect(plan["kind"], rows, cutoff=upper.isoformat())
                result[name] = stats
                if stats["sessions"] < days:
                    break
                # One-sided lower bound with Bonferroni across the registered family.
                # Reject overlapping outcome windows across sessions below.
                from statistics import NormalDist
                z = NormalDist().inv_cdf(1 - 0.05 / plan["family_size"])
                stats["lower_bp"] = stats["mean_session_bp"] - z * stats["se_bp"]
                if stats["lower_bp"] <= plan["min_bp"] or stats["median_session_bp"] <= 0:
                    result["verdict"] = "RETIRE_CANDIDATE"
                    break
            else:
                result["verdict"] = "INDEPENDENT_REVIEW_ONLY"
        except (ValueError, TypeError, KeyError, OverflowError, AttributeError) as exc:
            result["invalid_reason"] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            result["verdict"] = "INVALID_EVIDENCE"
        header = [plan["family"], registered_digest, start, end, digest([train, holdout]), result["verdict"]]
        result["record_hash"] = digest([header, result])
        con.execute("INSERT INTO trials VALUES(?,?,?,?,?,?,?)",
                    (*header, json.dumps(result, allow_nan=False)))
    return result

def replay_pair(event, *, with_price, without_price, with_cost_bp, without_cost_bp):
    """Long, unlevered, same notional. Prices are terminal wealth per initial unit,
    including cash on uninvested/closed legs. No prices inferred from adjacent bars.
    """
    initial = number(event["initial_price"])
    if initial <= 0 or number(event["notional"]) <= 0:
        raise ValueError("missing initial wealth")
    result = dict(event)
    for field, price, cost in (("with_rule", with_price, with_cost_bp),
                               ("without_rule", without_price, without_cost_bp)):
        if number(price) < 0 or number(cost) < 0:
            raise ValueError("invalid terminal wealth or cost")
        arm = {k: event[k] for k in ("decision_id", "ticker", "at", "end", "notional")}
        arm.update(gross_bp=(price / initial - 1) * 10000, cost_bp=cost)
        result[field] = arm
    return result
