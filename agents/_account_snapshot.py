"""只读: 账户资金全字段 + 持仓 + 当日订单 → logs/account_snapshot_last.json (2026-10-07).

为什么: 持仓市值合计 (~161 万) 与 total_assets (~128 万) 和 cash (~15 万) 对不上,
需要 moomoo accinfo 的全部字段 (各币种现金 / 负债 / 购买力) 才能判断是否在借钱.
只调用 *_query, 不下单、不改账户.

EVO-20261203-1: 额外记录环境 (SIMULATE) 与持仓/订单各自查询成功的 UTC 时间,
失败时时间留空并保留失败原因, 供 _stop_fail_monitor 做止损保护覆盖核验.
输出不写账户 ID; orders_scope_complete=None 表示 order_list_query 是否包含
跨日仍有效的保护单尚未核实 (此时缺单只能判"无法判断", 不能判"未覆盖").
"""
import json
import math
from datetime import datetime, timezone
from pathlib import Path

from moomoo import OpenSecTradeContext, SecurityFirm, TrdEnv, TrdMarket, RET_OK

from config import MOOMOO_ACC_ID, OPEND_HOST, OPEND_PORT

OUT = Path(__file__).resolve().parent / "logs" / "account_snapshot_last.json"


def _clean(v):
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if hasattr(v, "item"):
        try:
            return _clean(v.item())
        except Exception:
            pass
    return v if isinstance(v, (int, float, str, bool)) or v is None else str(v)


def _rows(df):
    if df is None or getattr(df, "empty", True):
        return []
    return [{k: _clean(v) for k, v in r.items()} for r in df.to_dict("records")]


def _now():
    return datetime.now(timezone.utc).isoformat()


def main():
    res = {"ts": _now(), "trd_env": "SIMULATE", "orders_scope_complete": None,
           "positions_queried_at": None, "orders_queried_at": None}
    ctx = OpenSecTradeContext(filter_trdmarket=TrdMarket.US, host=OPEND_HOST, port=OPEND_PORT,
                              security_firm=SecurityFirm.FUTUSECURITIES)
    try:
        for cur in ("USD", "JPY", "HKD"):
            try:
                ret, info = ctx.accinfo_query(trd_env=TrdEnv.SIMULATE, acc_id=MOOMOO_ACC_ID, currency=cur)
                res[f"accinfo_{cur}"] = _rows(info) if ret == RET_OK else f"error: {info}"
            except Exception as e:
                res[f"accinfo_{cur}"] = f"exception: {e}"
        try:
            ret, acc = ctx.get_acc_list()
            res["acc_list"] = _rows(acc) if ret == RET_OK else f"error: {acc}"
        except Exception as e:
            res["acc_list"] = f"exception: {e}"
        ret, pos = ctx.position_list_query(trd_env=TrdEnv.SIMULATE, acc_id=MOOMOO_ACC_ID)
        res["positions"] = _rows(pos) if ret == RET_OK else f"error: {pos}"
        # 查询成功才记采样时间; 失败时保持 None, 覆盖核验据此判"无法判断"
        res["positions_queried_at"] = _now() if ret == RET_OK else None
        ret, od = ctx.order_list_query(trd_env=TrdEnv.SIMULATE, acc_id=MOOMOO_ACC_ID)
        res["orders_today"] = _rows(od) if ret == RET_OK else f"error: {od}"
        res["orders_queried_at"] = _now() if ret == RET_OK else None
    finally:
        ctx.close()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print("written", OUT)


if __name__ == "__main__":
    main()
