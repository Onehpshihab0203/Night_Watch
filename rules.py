"""Rule evaluation: operators, conditions, built-in facts, features."""
import unicodedata
from datetime import date

OUT_TYPES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
IN_TYPES = ("SALARY_CREDIT", "REMITTANCE_IN")
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}


# ---------------------------------------------------------------- operators
def _jt(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    return None


def _same(a, b):
    ta = _jt(a)
    return ta is not None and ta == _jt(b) and a == b


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def leaf(op, fact, value):
    if op == "is_missing":
        return fact is None
    if fact is None:
        return False
    if op in ("eq", "neq"):
        if _jt(fact) is None or _jt(fact) != _jt(value):
            return False
        return fact == value if op == "eq" else fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if _jt(fact) != "num" or _jt(value) != "num":
            return False
        return {"gt": fact > value, "gte": fact >= value,
                "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        found = any(_same(fact, x) for x in value)
        return found if op == "in" else not found
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        f = _norm(fact)
        return any(_norm(x) in f for x in value if isinstance(x, str))
    return False


def eval_cond(c, get):
    if "all" in c:
        return all(eval_cond(x, get) for x in c["all"])
    if "any" in c:
        return any(eval_cond(x, get) for x in c["any"])
    if "not" in c:
        return not eval_cond(c["not"], get)
    return leaf(c["op"], get(c["fact"]), c.get("value"))


def collect_facts(c, out):
    if "all" in c:
        for x in c["all"]:
            collect_facts(x, out)
    elif "any" in c:
        for x in c["any"]:
            collect_facts(x, out)
    elif "not" in c:
        collect_facts(c["not"], out)
    else:
        out.add(c["fact"])


# ----------------------------------------------------------------- features
def key_of(kind, ev):
    if kind == "acct":
        return ev.get("account_id")
    if kind == "cust":
        return (ev.get("customer") or {}).get("id")
    if kind == "card":
        return ev.get("card_id")
    if kind == "dev":
        return ev.get("device_id")
    if kind == "cp":
        return (ev.get("counterparty") or {}).get("account_id")
    return None


class F:
    def __init__(self, types, key, agg, win=None, inc=False, field=None, flt=None):
        self.types, self.key, self.agg = types, key, agg
        self.win, self.inc, self.field, self.flt = win, inc, field, flt


def _amt(e):
    a = e.get("amount")
    return a if isinstance(a, int) and not isinstance(a, bool) else None


def _first_seen_null(e):
    return (e.get("counterparty") or {}).get("first_seen") is None


FEATURES = {}


def _add(name, *a, **k):
    FEATURES[name] = F(*a, **k)


_CASH, _CARD, _TR, _LOGIN = ("MFS_CASHOUT",), ("CARD_TXN",), ("TRANSFER",), ("LOGIN",)
_add("f.agents_90m", _CASH, "acct", "distinct", 90, True, lambda e: e.get("agent_id"))
_add("f.bills_20m", ("BILL_PAY",), "acct", "count", 20)
_add("f.card_30m", _CARD, "card", "count", 30)
_add("f.card_cnt_5m", _CARD, "card", "count", 5)
_add("f.card_count_10m", _CARD, "card", "count", 10)
_add("f.card_txn_15m", _CARD, "card", "count", 15)
_add("f.card_max_120m", _CARD, "card", "max", 120, True)
_add("f.card_max_30m", _CARD, "card", "max", 30)
_add("f.cash_count_60m", _CASH, "cust", "count", 60)
_add("f.cash_max_45m", _CASH, "acct", "max", 45)
_add("f.cashouts_10m", _CASH, "acct", "count", 10)
_add("f.cp_senders_30m", _TR, "cp", "distinct", 30, True, lambda e: e.get("account_id"))
_add("f.cust_amt_60m", _TR + _LOGIN, "cust", "sum", 60)
_add("f.dev_big_60m", _TR + _CASH, "dev", "count", 60,
     flt=lambda e: _amt(e) is not None and _amt(e) >= 10000)
_add("f.dev_fail_30m", _LOGIN, "dev", "count", 30, flt=lambda e: e.get("success") is False)
_add("f.dev_people_60m", _LOGIN + _TR, "dev", "distinct", 60,
     field=lambda e: (e.get("customer") or {}).get("id"))
_add("f.devices_60m", _LOGIN, "cust", "distinct", 60, field=lambda e: e.get("device_id"))
_add("f.failed_25m", _LOGIN, "cust", "count", 25, flt=lambda e: e.get("success") is False)
for _n in (20, 30, 45, 60):
    _add(f"f.failed_logins_{_n}m", _LOGIN, "cust", "count", _n,
         flt=lambda e: e.get("success") is False)
_add("f.last_memo", _TR, "acct", "latest", field=lambda e: e.get("memo"))
_add("f.last_out_memo", _TR + _CASH, "acct", "latest", field=lambda e: e.get("memo"))
_add("f.last_reset_method", ("PASSWORD_RESET",), "cust", "latest", field=lambda e: e.get("method"))
_add("f.mins_since_device_change", ("DEVICE_CHANGE",), "cust", "mins")
_add("f.mins_since_fail", _LOGIN, "cust", "mins", flt=lambda e: e.get("success") is False)
_add("f.mins_since_login", _LOGIN, "cust", "mins", flt=lambda e: e.get("success") is True)
_add("f.mins_since_out", OUT_TYPES, "acct", "mins")
_add("f.mins_since_reset", ("PASSWORD_RESET",), "cust", "mins")
_add("f.mins_since_sim_swap", ("SIM_SWAP",), "cust", "mins")
_add("f.new_device", ("DEVICE_CHANGE",), "cust", "latest", field=lambda e: e.get("new_device_id"))
_add("f.out_cnt_60m", OUT_TYPES, "acct", "count", 60)
for _n in (10, 15, 20, 25, 30):
    _add(f"f.out_count_{_n}m", OUT_TYPES, "acct", "count", _n)
_add("f.out_new_sum_90m", _TR, "acct", "sum", 90, flt=_first_seen_null)
_add("f.out_sum_30m_inc", OUT_TYPES, "acct", "sum", 30, True)
for _n in (15, 30, 60, 90):
    _add(f"f.out_sum_{_n}m", OUT_TYPES, "acct", "sum", _n)
_add("f.payers_60m", _TR, "cp", "distinct", 60, field=lambda e: e.get("account_id"))
_add("f.senders_15m", _TR, "cp", "distinct", 15, True, lambda e: e.get("account_id"))
_add("f.senders_to_cp_60m", _TR, "cp", "distinct", 60, True, lambda e: e.get("account_id"))
_add("f.small_card_10m", _CARD, "card", "count", 10,
     flt=lambda e: _amt(e) is not None and _amt(e) <= 100)
_add("f.tr_max_60m", _TR, "acct", "max", 60)


class Rec:
    __slots__ = ("seq", "type", "ts", "ev")

    def __init__(self, seq, type_, ts, ev):
        self.seq, self.type, self.ts, self.ev = seq, type_, ts, ev


def compute_feature(name, hist, ev, ts):
    spec = FEATURES.get(name)
    if spec is None:
        return None
    k = key_of(spec.key, ev)
    if k is None:
        return None
    cands = []
    for rec in hist:
        e = rec.ev
        if rec.type not in spec.types or key_of(spec.key, e) != k:
            continue
        if spec.win is not None and not (ts - spec.win * 60 <= rec.ts <= ts):
            continue
        if spec.flt and not spec.flt(e):
            continue
        cands.append(rec)
    if spec.inc and ev["type"] in spec.types and (spec.flt is None or spec.flt(ev)):
        cands.append(Rec(0, ev["type"], ts, ev))
    a = spec.agg
    if a == "count":
        return len(cands)
    if a == "sum":
        return sum(_amt(r.ev) or 0 for r in cands)
    if a == "max":
        v = [_amt(r.ev) for r in cands if _amt(r.ev) is not None]
        return max(v) if v else None
    if a == "distinct":
        vals = set()
        for r in cands:
            v = spec.field(r.ev) if spec.field else None
            if v is not None:
                vals.add((_jt(v), v if _jt(v) else str(v)))
        return len(vals)
    if a == "latest":
        return spec.field(cands[-1].ev) if cands else None
    if a == "mins":
        return (ts - cands[-1].ts) // 60 if cands else None
    return None


# ------------------------------------------------------------------ context
class Ctx:
    """Lazy, memoised fact lookup for one event."""

    def __init__(self, session, p, ts):
        self.s, self.p, self.ts, self.memo = session, p, ts, {}

    def get(self, name):
        if name not in self.memo:
            try:
                self.memo[name] = self._get(name)
            except Exception:
                self.memo[name] = None
        return self.memo[name]

    def _get(self, name):
        p, t = self.p, self.p["type"]
        if name.startswith("event."):
            cur = p
            for part in name[6:].split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return None
                cur = cur[part]
            return cur if not isinstance(cur, (list, dict)) else None
        if name.startswith("f."):
            return compute_feature(name, self.s.history, p, self.ts)
        if t not in OUT_TYPES:
            return None
        cust = p.get("customer") or {}
        if name == "account.balance":
            return self.s.balances.get(p["account_id"])
        if name == "txn.hour":
            return int(p["ts"][11:13])
        if name == "txn.geo_is_home":
            return (p["geo"] == cust.get("home_geo")) if "geo" in p else None
        if name == "txn.amount_pct_of_monthly_avg":
            return p["amount"] * 100 // max(1, cust.get("avg_monthly_out", 0))
        if t != "TRANSFER" or not name.startswith("counterparty."):
            return None
        cp = p.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return None
            return (date.fromisoformat(p["ts"][:10]) - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in self.s.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            for rec in reversed(self.s.history):
                if rec.type == "BENEFICIARY_ADD" and \
                        (rec.ev.get("customer") or {}).get("id") == cust.get("id") and \
                        (rec.ev.get("beneficiary") or {}).get("account_id") == cp.get("account_id"):
                    return (self.ts - rec.ts) // 60
            return None
        return None
