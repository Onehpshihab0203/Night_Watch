"""Night Watch: real-time rule engine. Run with ONE worker (state is in memory)."""
import asyncio
import json
import re
from datetime import datetime, date

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import compiler as C
import rules as R

app = FastAPI()
sessions = {}

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ALL_TYPES = {"ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
             "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT",
             "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER"}
SEV = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


class Err(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


# ------------------------------------------------------------- validation
def _req(d, k):
    if not isinstance(d, dict):
        raise Err(400, "INVALID_FIELD")
    if k not in d or d[k] is None:
        raise Err(400, "MISSING_FIELD")
    return d[k]


def _str(d, k):
    v = _req(d, k)
    if not isinstance(v, str):
        raise Err(400, "INVALID_FIELD")
    return v


def _int(d, k, lo=None):
    v = _req(d, k)
    if not isinstance(v, int) or isinstance(v, bool) or (lo is not None and v < lo):
        raise Err(400, "INVALID_FIELD")
    return v


def _enum(d, k, allowed):
    v = _str(d, k)
    if v not in allowed:
        raise Err(400, "INVALID_FIELD")
    return v


def _bool(d, k):
    v = _req(d, k)
    if not isinstance(v, bool):
        raise Err(400, "INVALID_FIELD")


def _ts(v):
    if not isinstance(v, str) or not TS_RE.match(v):
        raise Err(400, "INVALID_FIELD")
    try:
        return int(datetime.fromisoformat(v).timestamp())
    except ValueError:
        raise Err(400, "INVALID_FIELD")


def _customer(p):
    c = _req(p, "customer")
    if not isinstance(c, dict):
        raise Err(400, "INVALID_FIELD")
    _str(c, "id")
    _enum(c, "segment", SEGMENTS)
    _enum(c, "age_band", AGE_BANDS)
    _int(c, "account_age_days", 0)
    _int(c, "last_active_days", 0)
    _int(c, "avg_monthly_out", 0)
    _str(c, "home_geo")


def _money(p, s):
    _customer(p)
    _str(p, "account_id")
    _int(p, "amount", 1)


def validate(p, s):
    t = p["type"]
    if t == "SESSION_END":
        return
    if t == "SESSION_START":
        cfg = _req(p, "config")
        if not isinstance(cfg, dict):
            raise Err(400, "INVALID_FIELD")
        _ts(_req(cfg, "night_start"))
        _ts(_req(cfg, "night_end"))
        _int(cfg, "hold_capacity_per_hour", 0)
        _int(cfg, "gap_timeout_ms", 0)
        accts = _req(cfg, "accounts")
        if not isinstance(accts, list):
            raise Err(400, "INVALID_FIELD")
        for a in accts:
            _str(a, "account_id")
            _str(a, "customer_id")
            _int(a, "balance")
        if not isinstance(_req(cfg, "rules"), dict):
            raise Err(400, "INVALID_FIELD")
        return
    if t == "RULES_UPDATE":
        if not isinstance(_req(p, "rules"), dict):
            raise Err(400, "INVALID_FIELD")
        return
    if t == "ANALYST_VERDICT":
        _int(p, "ref_seq", 1)
        _enum(p, "verdict", {"FRAUD", "LEGIT"})
        return
    _customer(p)
    if t in ("SIM_SWAP",):
        return
    if t == "LOGIN":
        _str(p, "device_id"); _str(p, "geo"); _bool(p, "success")
    elif t == "DEVICE_CHANGE":
        _str(p, "old_device_id"); _str(p, "new_device_id")
    elif t == "PASSWORD_RESET":
        _str(p, "device_id"); _str(p, "method")
    elif t == "BENEFICIARY_ADD":
        b = _req(p, "beneficiary")
        _str(b, "account_id"); _str(b, "bank"); _str(b, "name")
    else:  # money events
        _str(p, "account_id")
        _int(p, "amount", 1)
        if t == "TRANSFER":
            _enum(p, "rail", RAILS)
            _str(p, "device_id"); _str(p, "geo")
            cp = _req(p, "counterparty")
            _str(cp, "account_id"); _str(cp, "bank"); _str(cp, "name")
            if "first_seen" not in cp:
                raise Err(400, "MISSING_FIELD")
            fs = cp["first_seen"]
            if fs is not None and (not isinstance(fs, str) or not DATE_RE.match(fs)):
                raise Err(400, "INVALID_FIELD")
            if fs is not None:
                try:
                    date.fromisoformat(fs)
                except ValueError:
                    raise Err(400, "INVALID_FIELD")
            if p.get("memo") is not None and not isinstance(p["memo"], str):
                raise Err(400, "INVALID_FIELD")
        elif t == "MFS_CASHOUT":
            _str(p, "agent_id"); _str(p, "geo")
            if p.get("memo") is not None and not isinstance(p["memo"], str):
                raise Err(400, "INVALID_FIELD")
        elif t == "CARD_TXN":
            _str(p, "card_id")
            m = _req(p, "merchant")
            _str(m, "id"); _str(m, "category"); _str(m, "country")
            _enum(p, "entry_mode", {"ONLINE", "POS"})
        elif t == "BILL_PAY":
            _str(p, "biller_category")
        elif t == "SALARY_CREDIT":
            _str(p, "source")
        elif t == "REMITTANCE_IN":
            _str(p, "source_country")
        if p["account_id"] not in s.balances:
            raise Err(400, "UNKNOWN_ACCOUNT")
        if t == "TRANSFER" and p["rail"] == "INTERNAL" and p["counterparty"]["account_id"] not in s.balances:
            raise Err(400, "UNKNOWN_ACCOUNT")


# ---------------------------------------------------------------- session
class Session:
    def __init__(self, sid):
        self.sid = sid
        self.started = False
        self.next_seq = 1
        self.pending = {}          # seq -> (sig, payload, future)
        self.responses = {}        # seq -> (status, body, sig)
        self.history = []          # list[R.Rec]
        self.by_seq = {}
        self.balances = {}
        self.frozen = set()
        self.holds = {}            # seq -> dict
        self.hold_used = {}
        self.fraud_payees = set()
        self.cap = 0
        self.gap = 1.5
        self.ruleset = {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
        self.fact_names = set()
        self.draining = False
        self.timer = None          # (slot, task)


def sig_of(p):
    q = {k: v for k, v in p.items() if k != "received_at"}
    return json.dumps(q, sort_keys=True, ensure_ascii=False)


def err(status, code):
    return status, {"error": code}


async def handle_event(p):
    for k in ("session_id", "seq", "type", "ts", "received_at"):
        if k not in p or p[k] is None:
            return err(400, "MISSING_FIELD")
    try:
        if not isinstance(p["type"], str):
            raise Err(400, "INVALID_FIELD")
        if p["type"] not in ALL_TYPES:
            raise Err(400, "UNKNOWN_TYPE")
        if not isinstance(p["session_id"], str) or not p["session_id"]:
            raise Err(400, "INVALID_FIELD")
        if not isinstance(p["seq"], int) or isinstance(p["seq"], bool) or p["seq"] < 1:
            raise Err(400, "INVALID_FIELD")
        _ts(p["ts"]); _ts(p["received_at"])
        sid, t, seq = p["session_id"], p["type"], p["seq"]
        s = sessions.get(sid)
        if t == "SESSION_START":
            validate(p, s)
            if s is None:
                s = sessions[sid] = Session(sid)
        else:
            if s is None or not s.started:
                raise Err(400, "UNKNOWN_SESSION")
            validate(p, s)
    except Err as e:
        return err(e.status, e.code)

    sig = sig_of(p)
    if seq in s.responses:
        st, body, old = s.responses[seq]
        return (st, body) if old == sig else err(409, "PAYLOAD_MISMATCH")
    if seq in s.pending:
        old, _, fut = s.pending[seq]
        if old != sig:
            return err(409, "PAYLOAD_MISMATCH")
        return await asyncio.shield(fut)
    if seq < s.next_seq:
        return err(409, "STALE_SEQ")

    if t in ("SESSION_START", "RULES_UPDATE"):
        C.precompile(p["config"]["rules"] if t == "SESSION_START" else p["rules"])
    fut = asyncio.get_running_loop().create_future()
    s.pending[seq] = (sig, p, fut)
    asyncio.ensure_future(drain(s))
    return await asyncio.shield(fut)


async def drain(s):
    if s.draining:
        return
    s.draining = True
    try:
        while s.next_seq in s.pending:
            seq = s.next_seq
            sig, p, fut = s.pending.pop(seq)
            try:
                status, body = await process(s, p)
                s.responses[seq] = (status, body, sig)
            except Exception as e:  # noqa - never deadlock the night
                status, body = 500, {"error": "INTERNAL"}
                print("process error", repr(e))
            s.next_seq = seq + 1
            if not fut.done():
                fut.set_result((status, body))
        if s.pending:
            slot = s.next_seq
            if s.timer is None or s.timer[0] != slot or s.timer[1].done():
                s.timer = (slot, asyncio.ensure_future(give_up(s, slot)))
    finally:
        s.draining = False


async def give_up(s, slot):
    await asyncio.sleep(s.gap)
    if s.next_seq == slot and slot not in s.pending:
        s.next_seq = slot + 1          # slot is given up; a late copy gets STALE_SEQ
        asyncio.ensure_future(drain(s))


# ---------------------------------------------------------------- engine
def combine(default, matched):
    """Final decision = most severe matched decision; reasons = matched reasons in rule order."""
    if not matched:
        return default["decision"], [default["reason"]]
    decision = max((m["then"]["decision"] for m in matched), key=SEV.get)
    reasons = []
    for m in matched:
        if m["then"]["reason"] not in reasons:
            reasons.append(m["then"]["reason"])
    if len(reasons) > 1 and "NONE" in reasons:
        reasons.remove("NONE")
    return decision, reasons


async def set_rules(s, rs, initial):
    try:
        compiled = await C.compile_ruleset(rs)
    except Exception as e:  # noqa
        print("compile failed", repr(e))
        if initial:
            d = rs.get("default") if isinstance(rs.get("default"), dict) else None
            s.ruleset = {"default": d or {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
            s.fact_names = set()
        return False
    names = set()
    for r in compiled["rules"]:
        R.collect_facts(r["when"], names)
    s.ruleset = compiled
    s.fact_names = {n for n in names if not n.startswith("event.")}
    return True


def record(s, p, ts):
    rec = R.Rec(p["seq"], p["type"], ts, p)
    s.history.append(rec)
    s.by_seq[p["seq"]] = rec


async def process(s, p):
    t, ts = p["type"], _ts(p["ts"])
    if t == "SESSION_START":
        cfg = p["config"]
        if not s.started:
            s.balances = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
            s.cap, s.gap, s.started = cfg["hold_capacity_per_hour"], cfg["gap_timeout_ms"] / 1000, True
        ok = await set_rules(s, cfg["rules"], True)
        record(s, p, ts)
        return (200, dict(ACK)) if ok else err(422, "COMPILATION_FAILED")
    if t == "RULES_UPDATE":
        ok = await set_rules(s, p["rules"], False)
        record(s, p, ts)
        return (200, dict(ACK)) if ok else err(422, "COMPILATION_FAILED")
    if t == "ANALYST_VERDICT":
        verdict(s, p)
        record(s, p, ts)
        return 200, dict(ACK)
    if t in R.IN_TYPES or t in R.OUT_TYPES:
        body = money(s, p, ts)
        record(s, p, ts)
        return 200, body
    record(s, p, ts)
    return 200, dict(ACK)


def verdict(s, p):
    ref = p["ref_seq"]
    h = s.holds.get(ref)
    if h and h["open"]:
        h["open"] = False
        if p["verdict"] == "FRAUD":
            s.balances[h["acct"]] += h["amount"]
        elif h["cp"] in s.balances:
            s.balances[h["cp"]] += h["amount"]
    rec = s.by_seq.get(ref)
    if p["verdict"] == "FRAUD" and rec and rec.type == "TRANSFER":
        s.fraud_payees.add(rec.ev["counterparty"]["account_id"])


def money(s, p, ts):
    t, acct, amt = p["type"], p["account_id"], p["amount"]
    if t in R.IN_TYPES:
        s.balances[acct] += amt
        return {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                "balance_after": s.balances[acct], "facts": {},
                "explanation": f"Incoming {amt} Taka credited; no rules apply to money coming in."}

    def early(code, why):
        return {"decision": "DECLINE", "reason_codes": [code], "matched_rules": [], "actions": [],
                "balance_after": s.balances[acct], "facts": {}, "explanation": why}

    if acct in s.frozen:
        return early("ACCOUNT_FROZEN", "Declined: the source account is frozen.")
    if s.balances[acct] < amt:
        return early("INSUFFICIENT_FUNDS", "Declined: available balance is lower than the amount.")

    ctx = R.Ctx(s, p, ts)
    matched = []
    for r in s.ruleset["rules"]:
        if R.eval_cond(r["when"], ctx.get):
            matched.append(r)
            if r["stop"]:
                break
    decision, reasons = combine(s.ruleset["default"], matched)
    facts = {n: ctx.get(n) for n in s.fact_names}

    if decision == "HOLD":
        hk = p["ts"][:13]
        if s.hold_used.get(hk, 0) >= s.cap:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
        else:
            s.hold_used[hk] = s.hold_used.get(hk, 0) + 1

    actions = []
    if decision == "DECLINE" and any(m["then"]["decision"] == "DECLINE" and m["then"].get("freeze")
                                     for m in matched):
        actions = [{"type": "FREEZE", "account_id": acct}]
        s.frozen.add(acct)

    cp = p["counterparty"]["account_id"] if t == "TRANSFER" and p["rail"] == "INTERNAL" else None
    if decision == "APPROVE":
        s.balances[acct] -= amt
        if cp:
            s.balances[cp] += amt
    elif decision == "HOLD":
        s.balances[acct] -= amt
        s.holds[p["seq"]] = {"acct": acct, "amount": amt, "cp": cp, "open": True}

    ids = [m["id"] for m in matched]
    return {"decision": decision, "reason_codes": reasons, "matched_rules": ids, "actions": actions,
            "balance_after": s.balances[acct], "facts": facts,
            "explanation": f"{decision} because matched rules {ids or 'none'} "
                           f"gave reason(s) {reasons}; amount {amt} Taka."}


# ------------------------------------------------------------------- HTTP
@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        p = json.loads(raw)
    except Exception:
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    if not isinstance(p, dict):
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    status, body = await handle_event(p)
    return JSONResponse(body, status_code=status)
