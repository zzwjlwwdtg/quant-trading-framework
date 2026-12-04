"""AI CLI 通道持续故障告警 (2026-11-02).

背景: Claude CLI 的登录在 2026-10-21 过期, 之后 12 天每次调用都 401,
系统一直靠 Codex 兜底, 没有任何告警; 自我进化开发 (只用 Claude) 全部停摆.

本模块只读 signals/ai_calls.jsonl (每次 AI 调用都会记一行), 判断每个通道
是否"连续失败超过 STREAK_MIN 分钟且至少 MIN_CALLS 次", 是则每个 ET 日推送一次
告警 (走 notifications.send_alert → critical_alerts.jsonl → 机器人推送).
通道恢复后推送一次恢复通知. 不改任何交易逻辑, 不调用 AI.

EVO-20261203-2: 认证过期另记一份故障事件 (signals/ai_channel_incidents.json):
起止时间、切换时间、实际通道、恢复检查结果、降级期间调用的关联标识.
备用通道接手成功不算主通道恢复; 只有主通道自己的真实调用或探测成功才结束事件.

用法: python ai_channel_monitor.py tick   (由 _webui_watchdog 每 ~30 分钟触发)
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import SIGNALS_DIR

STATE_PATH = Path(SIGNALS_DIR) / "ai_channel_monitor.json"
# 事件记录只由本模块 tick 写; 探测记录只由 _ai_cli_diag 追加写, 两个进程互不覆盖
INCIDENT_PATH = Path(SIGNALS_DIR) / "ai_channel_incidents.json"
PROBE_LOG_PATH = Path(SIGNALS_DIR) / "ai_channel_probes.jsonl"
STREAK_MIN = 60          # 连续失败超过 60 分钟才告警 (偶发失败不打扰)
MIN_CALLS = 3            # 且至少 3 次失败调用
TAIL_LINES = 3000
CHANNELS = ("claude", "codex")
MAX_INCIDENTS = 100
MAX_CALLS_PER_INCIDENT = 500
MAX_CHECKS_PER_INCIDENT = 50

_FIX_HINT = {
    "auth": "登录已失效，需要在交易电脑上运行 `claude` 并输入 `/login` 重新登录",
    "quota": "额度用完，等额度恢复（或检查订阅）",
}

# ai_prompt._redact_cli_text 只覆盖长 sk- 密钥和环境变量赋值, 认证报错里还可能带这些形式
_EXTRA_SECRET_PATTERNS = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*"), "[REDACTED]"),
    (re.compile(r"\b(bearer)\s+[A-Za-z0-9._~+/=\-]{8,}", re.I), r"\1 [REDACTED]"),
    (re.compile(r"((?:access|refresh|id)_?token|api[_\-]?key|client_secret|authorization)"
                r"([\"']?\s*[:=]\s*[\"']?)(?!bearer\b)[^\s\"',;{}]{8,}", re.I), r"\1\2[REDACTED]"),
)


def scrub(text: str | None) -> str:
    """去掉文本里的令牌/密钥. 必须先脱敏再截断."""
    from ai_prompt import _redact_cli_text
    out = _redact_cli_text(text or "")
    for pattern, repl in _EXTRA_SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _read_tail(path: Path, n: int = TAIL_LINES) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _is_ok(row: dict) -> bool:
    return str(row.get("status") or "").strip().lower() == "ok"


def _is_cache_hit(row: dict) -> bool:
    # 缓存命中没有真正调用 CLI, 不能当作通道健康或已恢复的证据
    return str(row.get("status") or "").strip().lower() == "cache_hit"


def record_probe(channel: str, ok: bool, failure_class: str | None = None,
                 now: datetime | None = None) -> None:
    """_ai_cli_diag 的恢复检查结果. 只存分类, 不存原始报错. 静默失败."""
    try:
        PROBE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(PROBE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": (now or datetime.now(timezone.utc)).isoformat(),
                "channel": channel,
                "ok": bool(ok),
                "failure_class": None if ok else failure_class,
            }) + "\n")
    except Exception:
        pass


def channel_status(rows: list[dict], provider: str, now: datetime) -> dict:
    """返回某通道当前状态: ok / failing / degraded(未达阈值) / no_data."""
    from claude_gate import classify_cli_failure
    calls = []
    for r in rows:
        if str(r.get("provider") or "").lower() != provider or _is_cache_hit(r):
            continue
        ts = _parse_ts(r.get("ts"))
        if ts is not None and ts <= now:
            calls.append((ts, r))
    if not calls:
        return {"state": "no_data"}
    calls.sort(key=lambda x: x[0])
    last_ts, last = calls[-1]
    if _is_ok(last):
        return {"state": "ok", "last_ok_at": last_ts.isoformat()}
    streak = []
    last_ok_at = None
    for ts, r in reversed(calls):
        if _is_ok(r):
            last_ok_at = ts.isoformat()
            break
        streak.append((ts, r))
    first_fail = streak[-1][0]
    classes = {}
    for _, r in streak:
        c = classify_cli_failure(str(r.get("status") or ""))
        classes[c] = classes.get(c, 0) + 1
    main_class = max(classes, key=classes.get)
    minutes = (now - first_fail).total_seconds() / 60
    state = "failing" if (minutes >= STREAK_MIN and len(streak) >= MIN_CALLS) else "degraded"
    return {
        "state": state, "failure_class": main_class, "fail_count": len(streak),
        "failing_since": first_fail.isoformat(), "minutes": round(minutes),
        "last_ok_at": last_ok_at, "last_status": scrub(str(last.get("status") or ""))[:160],
    }


def _observations(rows: list[dict], probes: list[dict], channel: str, now: datetime) -> list[tuple]:
    """主通道自身的健康证据 (真实调用 + 探测): [(ts, ok, failure_class, source)]."""
    from claude_gate import classify_cli_failure
    out = []
    for r in rows:
        if str(r.get("provider") or "").lower() != channel or _is_cache_hit(r):
            continue
        ts = _parse_ts(r.get("ts"))
        if ts is not None and ts <= now:
            ok = _is_ok(r)
            out.append((ts, ok, None if ok else classify_cli_failure(str(r.get("status") or "")), "call"))
    for p in probes:
        ts = _parse_ts(p.get("ts"))
        if p.get("channel") == channel and ts is not None and ts <= now:
            out.append((ts, bool(p.get("ok")), p.get("failure_class"), "probe"))
    out.sort(key=lambda x: x[0])
    return out


def _trace_incident(inc: dict, rows: list[dict], observations: list[tuple], now: datetime) -> None:
    """补齐事件的恢复检查结果、切换时间、实际通道和受影响调用."""
    channel = inc["channel"]
    start = _parse_ts(inc["started_at"])
    end = _parse_ts(inc.get("ended_at")) or now

    checks = {c["ts"]: c for c in inc.get("recovery_checks") or []}
    for ts, ok, cls, source in observations:
        if source == "probe" and start <= ts <= end:
            checks[ts.isoformat()] = {"ts": ts.isoformat(), "ok": ok, "failure_class": cls}
    inc["recovery_checks"] = [checks[k] for k in sorted(checks)][-MAX_CHECKS_PER_INCIDENT:]

    calls = {c["ref"]: c for c in inc.get("calls") or []}
    for r in rows:
        ts = _parse_ts(r.get("ts"))
        if ts is None or not start <= ts <= end:
            continue
        provider = str(r.get("provider") or "").lower()
        cached = _is_cache_hit(r)
        switched = provider != channel and str(r.get("fallback_reason") or "").lower().startswith(f"{channel}:")
        if not (switched or cached):
            continue
        caller = str(r.get("caller") or "")
        # 关联标识 = ai_calls.jsonl 里这一行的时间/通道/调用方, 可据此回查对应决策
        ref = f"{r.get('ts')}|{provider}|{caller}"
        calls[ref] = {"ref": ref, "ts": ts.isoformat(), "provider": provider, "caller": caller,
                      "ok": cached or _is_ok(r), "cached": cached}
    ordered = sorted(calls.values(), key=lambda c: c["ts"])
    if len(ordered) > MAX_CALLS_PER_INCIDENT:
        inc["calls_truncated"] = True
        ordered = ordered[-MAX_CALLS_PER_INCIDENT:]
    inc["calls"] = ordered

    switches = [c for c in ordered if not c["cached"]]
    if switches:
        first = switches[0]["ts"]
        inc["switched_at"] = min(inc.get("switched_at") or first, first)
        last = switches[-1]
        inc["last_switch_ok"] = last["ok"]
        inc["actual_channel"] = last["provider"] if last["ok"] else "none"
    inc["switch_ok_count"] = sum(1 for c in switches if c["ok"])
    inc["switch_failed_count"] = sum(1 for c in switches if not c["ok"])


def update_incidents(incidents: list[dict], rows: list[dict], probes: list[dict],
                     now: datetime) -> list[dict]:
    """按时间顺序推进认证过期事件: auth_expired → recovered. 重复执行结果不变."""
    incidents = [dict(i) for i in incidents]
    for channel in CHANNELS:
        observations = _observations(rows, probes, channel, now)
        mine = [i for i in incidents if i["channel"] == channel]
        current = next((i for i in mine if i["state"] == "auth_expired"), None)
        cursor = max((_parse_ts(i.get("ended_at")) for i in mine if i.get("ended_at")), default=None)
        touched = [current] if current else []
        for ts, ok, cls, source in observations:
            if cursor is not None and ts <= cursor:
                continue
            if current is None:
                if not ok and cls == "auth":
                    current = {
                        "incident_id": f"{channel}-auth-{ts.strftime('%Y%m%dT%H%M%SZ')}",
                        "channel": channel, "state": "auth_expired",
                        "started_at": ts.isoformat(), "ended_at": None, "recovered_by": None,
                        "switched_at": None, "actual_channel": None,
                    }
                    incidents.append(current)
                    touched.append(current)
            elif ok and ts > _parse_ts(current["started_at"]):
                current.update(state="recovered", ended_at=ts.isoformat(), recovered_by=source)
                current = None
                cursor = ts
        for inc in touched:
            _trace_incident(inc, rows, observations, now)
    return incidents[-MAX_INCIDENTS:]


def _incident_note(inc: dict) -> str:
    """告警里附带的事件摘要 (不含任何原始报错文本)."""
    if inc.get("actual_channel") is None:
        switch = "尚未观察到切换调用"
    else:
        result = "成功" if inc.get("last_switch_ok") else "失败"
        switch = (f"切换时间 {inc['switched_at']}，最近一次切换{result}，实际通道 {inc['actual_channel']}"
                  f"（成功 {inc.get('switch_ok_count', 0)} / 失败 {inc.get('switch_failed_count', 0)}）")
    checks = inc.get("recovery_checks") or []
    if checks:
        last = checks[-1]
        check = f"{last['ts']} " + ("成功" if last["ok"] else f"仍失败（{last.get('failure_class')}）")
    else:
        check = "尚无"
    return f"事件 {inc['incident_id']}，起始 {inc['started_at']}；{switch}；最近恢复检查: {check}"


def _load_state() -> dict:
    try:
        d = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_incidents() -> list[dict]:
    try:
        d = json.loads(INCIDENT_PATH.read_text(encoding="utf-8"))
        return [i for i in d["incidents"]
                if isinstance(i, dict) and {"incident_id", "channel", "state", "started_at"} <= set(i)]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def tick(now: datetime | None = None, send=None) -> dict:
    now = now or datetime.now(timezone.utc)
    import ai_prompt
    import notifications
    from atomic_io import atomic_write_json
    send = send or notifications.send_alert
    rows = _read_tail(Path(ai_prompt.AI_CALL_LOG_PATH))
    prev = _load_state()
    result = {"ts": now.isoformat(), "channels": {}, "alerts": []}
    probes, incidents = [], []
    try:   # 事件留痕出错不能影响原有的故障告警
        probes = _read_tail(PROBE_LOG_PATH)
        incidents = update_incidents(_load_incidents(), rows, probes, now)
    except Exception as e:  # noqa: BLE001
        result["incident_error"] = type(e).__name__
    # 探测成功也是恢复证据 (之后可能暂时没有业务调用); 探测失败不计入告警次数阈值
    probe_ok_rows = [{"ts": p.get("ts"), "provider": p.get("channel"), "status": "ok"}
                     for p in probes if p.get("ok")]
    for ch in CHANNELS:
        st = channel_status(rows + probe_ok_rows, ch, now)
        result["channels"][ch] = st
        prev_ch = (prev.get("channels") or {}).get(ch) or {}
        mine = [i for i in incidents if i["channel"] == ch]
        current = next((i for i in mine if i["state"] == "auth_expired"), None)
        # 已告过警、已恢复、但恢复通知还没送达的事件
        pending = [i for i in mine if i["state"] == "recovered"
                   and i.get("alerted") and not i.get("recovery_notified")]
        if st["state"] == "failing":
            cls = st["failure_class"]
            event = f"ai_channel:{ch}:{cls}"
            if not notifications._alert_sent_today(event, "warning"):
                hint = _FIX_HINT.get(cls, "检查 CLI 安装/网络")
                since_h = st["minutes"] / 60
                cover = (f"{_incident_note(current)}。" if current else "期间由另一通道兜底；")
                msg = (f"⚠️ AI 通道 {ch} 连续失败 {since_h:.1f} 小时（{st['fail_count']} 次，类型 {cls}）。"
                       f"{hint}。{cover}自我进化开发只用 Claude，会停摆。"
                       f"\n最近错误: {st['last_status'][:120]}")
                res = send(msg, level="warning", dedup=False)
                if notifications.alert_delivered(res):
                    notifications._record_alert_sent(event, "warning")
                    if current:
                        current["alerted"] = True
                result["alerts"].append(event)
            elif current:
                current["alerted"] = True
        elif st["state"] == "ok" and not current and (pending or prev_ch.get("state") == "failing"):
            msg = f"✅ AI 通道 {ch} 已恢复（之前类型 {prev_ch.get('failure_class') or 'auth'}）"
            if pending:
                inc = pending[-1]
                msg += (f"\n{_incident_note(inc)}；结束 {inc['ended_at']}"
                        f"（依据: {'恢复探测' if inc.get('recovered_by') == 'probe' else '实际调用'}）")
            res = send(msg, level="recovery", dedup=False)
            if notifications.alert_delivered(res):
                for inc in pending:
                    inc["recovery_notified"] = True
            result["alerts"].append(f"ai_channel:{ch}:recovered")
    try:
        atomic_write_json(STATE_PATH, result)
    except Exception:
        pass
    if incidents:
        try:
            atomic_write_json(INCIDENT_PATH, {"updated_at": now.isoformat(), "incidents": incidents})
        except Exception:
            pass
    return result


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "tick":
        print(json.dumps(tick(), ensure_ascii=False, indent=1))
    else:
        print("usage: python ai_channel_monitor.py tick")
