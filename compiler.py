"""Turns the desk's spoken English rules into compiled rules using Claude.

Each rule text is compiled by one API call; calls run in parallel and results
are cached by text. Set ANTHROPIC_API_KEY (and optionally CLAUDE_MODEL).
"""
import asyncio
import json
import os

import httpx

import rules as R

API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
_cache = {}
_client = None

SYSTEM = r'''You compile a bank fraud rule, spoken in English by a risk desk, into exact JSON.
Output ONLY one JSON object, no prose, no markdown fences:
{"when": CONDITION, "then": {"decision": "APPROVE|HOLD|DECLINE", "reason": REASON, "freeze": bool}, "stop": bool}
CONDITION is one of:
 {"fact": KEYWORD, "op": OP, "value": VALUE} | {"all": [CONDITION,...]} | {"any": [CONDITION,...]} | {"not": CONDITION}
OP: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing. (value is an array for in/not_in/contains_any; ignored (use null) for is_missing.)
REASON: ACCOUNT_TAKEOVER, MULE_ACTIVITY, SOCIAL_ENGINEERING_SCAM, CARD_TESTING, DORMANT_REACTIVATION, NONE.

CONVENTIONS THE DESK ALWAYS FOLLOWS (so the text has exactly one meaning):
- Facts are named by meaning, never by code. Link each phrase to exactly one keyword below.
- Numbers are digits; keep them as JSON integers (negative allowed). "Taka"/"minutes" may follow.
- Open text values (memo words, names, places, categories, methods) are in double quotes: copy exactly (case, spacing, Bangla).
- Enum values may be said in plain words: "sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY";
  "aged 60 or more" -> event.customer.age_band eq "60+"; "paid online" -> event.entry_mode eq "ONLINE". Verdicts FRAUD/LEGIT.
- Types are strict. If the text says "the number 1" the value is the integer 1; "the string \"7000\"" is the string "7000"; true/false are booleans; null is null. Copy the type the text names even if it cannot match the fact.
- Boundaries: "X or more"/"at least X" = gte; "no more than X"/"X or less" = lte; "more than X" = gt; "less than X" = lt. "N minutes ago or less" on a "minutes since" fact = lte N.
- "is not equal to"/"is something other than" = neq. "it is not the case that ..." = not over the whole group it covers. "is missing or null" = is_missing. "is one of" = in, "is none of" = not_in (also for one element). "contains any of these, ignoring case" = contains_any.
- An empty list: "one of an empty list of values, which is never true" -> in with []. "all of an empty list of conditions are met, which is always true" -> {"all": []}; empty any is false.
- Grouping: "both X and Y", "all of these: ..", "three things: .." (or "two"/"four" etc.) = all; "either X or Y", "any one of these: .." = any. Nested groups are possible. Respect the nesting exactly as spoken; never invent extra conditions.
- Outcome: "approve it" / "hold it (for the analysts)" / "decline it". Reason: "as an account takeover", "as mule activity", "as a social engineering scam", "as card testing", "as a dormant reactivation", "with no fraud reason" (NONE). "and freeze the account" => freeze true, otherwise freeze false. "don't check any further rules" => stop true; "keep checking the rest" => stop false. Outcome may appear before or after the condition, in a separate sentence, e.g. "Once that matches, don't check any further rules." applies to the stop flag.
- If the text mentions something NOT in the keyword list (a risk score, a window not listed such as 7 minutes), still emit a leaf with an invented fact name such as "x.risk_score" or "f.out_count_7m" using the stated operator and value. Never substitute a listed keyword. Never add fraud checks of your own.

KEYWORDS
Event fields (event.<path>, read from the current event): event.type (LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT),
 event.amount, event.account_id, event.customer.id, event.customer.segment (STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL), event.customer.age_band (18-25, 26-35, 36-45, 46-59, 60+),
 event.customer.account_age_days, event.customer.last_active_days (days since last active before tonight), event.customer.avg_monthly_out, event.customer.home_geo,
 event.geo (where a transfer/cash-out/login was made), event.device_id, event.rail (NPSB, BEFTN, RTGS, INTERNAL), event.memo (free text on transfer/cash-out),
 event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen (date or null), event.agent_id, event.card_id,
 event.merchant.id, event.merchant.category, event.merchant.country, event.entry_mode (ONLINE, POS), event.biller_category, event.source (salary payer), event.source_country (remittance),
 event.success (login worked, boolean), event.old_device_id, event.new_device_id, event.method (password reset method), event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict.
Built-in facts (money-out events): account.balance (what the customer could still spend just before this event), txn.hour (0-23, Dhaka clock), txn.geo_is_home (bool: geo equals customer's home city),
 txn.amount_pct_of_monthly_avg (int: amount as whole percent of the customer's average monthly outgoing), counterparty.is_new (bool: transfer to a payee never paid before),
 counterparty.first_seen_days (days since the customer first paid this payee), counterparty.confirmed_fraud (bool: analysts confirmed the payee as a fraudster),
 counterparty.mins_since_beneficiary_add (full minutes since the customer last added this payee as a beneficiary).
Features ("outgoing payments" ALWAYS means transfers, MFS cash-outs, card payments or bill payments; "earlier" = before this event, this event not counted unless stated):
 f.agents_90m: number of different MFS agents among cash-outs of the same account in the last 90 minutes (this cash-out counts too)
 f.bills_20m: earlier bill payments from the same account, last 20 minutes
 f.card_30m / f.card_cnt_5m / f.card_count_10m / f.card_txn_15m: earlier card payments with the same card in the last 30 / 5 / 10 / 15 minutes
 f.card_max_120m: largest amount among card payments with the same card in the last 120 minutes (this one counts too; missing if none)
 f.card_max_30m: largest amount among earlier card payments with the same card in the last 30 minutes (missing if none)
 f.cash_count_60m: earlier MFS cash-outs by the same customer, last 60 minutes
 f.cash_max_45m: largest amount among earlier MFS cash-outs from the same account, last 45 minutes (missing if none)
 f.cashouts_10m: earlier MFS cash-outs from the same account, last 10 minutes
 f.cp_senders_30m: number of different sender accounts that paid the same payee account by transfer in the last 30 minutes (this transfer counts too)
 f.cust_amt_60m: sum of amounts of earlier transfers or logins of the same customer, last 60 minutes
 f.dev_big_60m: earlier transfers or MFS cash-outs on the same device of 10000 or more, last 60 minutes
 f.dev_fail_30m: earlier failed logins on the same device, last 30 minutes
 f.dev_people_60m: number of different customers among earlier logins or transfers on the same device, last 60 minutes
 f.devices_60m: number of different devices among earlier logins of the same customer, last 60 minutes
 f.failed_25m: earlier failed logins of the same customer in the last 25 minutes
 f.failed_logins_20m / f.failed_logins_30m / f.failed_logins_45m / f.failed_logins_60m: earlier failed logins of the same customer in the last N minutes (only N=20,30,45,60 exist)
 f.last_memo: memo of the latest earlier transfer from the same account
 f.last_out_memo: memo of the latest earlier transfer or MFS cash-out from the same account
 f.last_reset_method: method of the customer's latest earlier password reset
 f.mins_since_device_change: whole minutes since the customer's latest device change
 f.mins_since_fail: whole minutes since the customer's latest failed login
 f.mins_since_login: whole minutes since the customer's latest successful login
 f.mins_since_out: whole minutes since the latest earlier outgoing payment from the same account
 f.mins_since_reset: whole minutes since the customer's latest password reset
 f.mins_since_sim_swap: whole minutes since the customer's latest SIM swap
 f.new_device: the new device id of the customer's latest device change
 f.out_cnt_60m: earlier outgoing payments from the same account, last 60 minutes
 f.out_count_10m / f.out_count_15m / f.out_count_20m / f.out_count_25m / f.out_count_30m: earlier outgoing payments from the same account in the last N minutes (only N=10,15,20,25,30 exist; 60 is f.out_cnt_60m)
 f.out_new_sum_90m: sum of earlier transfers from the same account to never-before-paid payees, last 90 minutes
 f.out_sum_30m_inc: sum of outgoing payments from the same account in the last 30 minutes INCLUDING this payment
 f.out_sum_15m / f.out_sum_30m / f.out_sum_60m / f.out_sum_90m: sum of earlier outgoing payments from the same account in the last N minutes, this payment NOT included (only N=15,30,60,90 exist)
 f.payers_60m: number of different sender accounts among earlier transfers to the same payee, last 60 minutes (this one not counted)
 f.senders_15m: different sender accounts paying the same payee in the last 15 minutes (this transfer counts too)
 f.senders_to_cp_60m: different sender accounts paying the same payee in the last 60 minutes (this transfer counts too)
 f.small_card_10m: earlier card payments with the same card of 100 or less, last 10 minutes
 f.tr_max_60m: largest amount among earlier transfers from the same account, last 60 minutes (missing if none)

EXAMPLE 1 text: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
->
{"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true}
EXAMPLE 2 text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
->
{"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"then":{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false},"stop":false}
'''


def _check(c, depth=0):
    if depth > 8 or not isinstance(c, dict):
        raise ValueError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise ValueError("bad group")
        for x in c[k]:
            _check(x, depth + 1)
    elif "not" in c:
        _check(c["not"], depth + 1)
    else:
        if not isinstance(c.get("fact"), str) or c.get("op") not in R.OPS:
            raise ValueError("bad leaf")
        c.setdefault("value", None)


def _validate(r):
    _check(r["when"])
    t = r["then"]
    if t["decision"] not in ("APPROVE", "HOLD", "DECLINE"):
        raise ValueError("bad decision")
    if t["reason"] not in ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
                           "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"):
        raise ValueError("bad reason")
    t["freeze"] = bool(t.get("freeze", False)) and t["decision"] == "DECLINE"
    r["stop"] = bool(r["stop"])
    return r


async def compile_rule(text):
    """One LLM call. Tests monkeypatch this."""
    global _client
    if not API_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    if _client is None:
        _client = httpx.AsyncClient(timeout=20)
    resp = await _client.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": MODEL, "max_tokens": 1500, "system": SYSTEM,
              "messages": [{"role": "user", "content": "Rule text:\n" + text}]})
    resp.raise_for_status()
    out = "".join(b.get("text", "") for b in resp.json()["content"])
    return json.loads(out[out.index("{"): out.rindex("}") + 1])


async def _compile_checked(text):
    err = None
    for _ in range(2):
        try:
            return _validate(await compile_rule(text))
        except Exception as e:  # noqa
            err = e
    raise err


def _task_for(text):
    t = _cache.get(text)
    if t is None or (t.done() and (t.cancelled() or t.exception() is not None)):
        t = asyncio.ensure_future(_compile_checked(text))
        _cache[text] = t
    return t


def precompile(rs):
    """Start compiling as soon as a ruleset arrives (even if it is still waiting its turn)."""
    try:
        for r in rs.get("rules", []):
            if r.get("enabled"):
                _task_for(r["text"])
    except Exception:
        pass


async def compile_ruleset(rs, timeout=6.5):
    rules = [r for r in rs["rules"] if r.get("enabled")]
    tasks = [_task_for(r["text"]) for r in rules]
    res = await asyncio.wait_for(
        asyncio.gather(*[asyncio.shield(t) for t in tasks]), timeout)
    out = []
    for r, c in zip(rules, res):
        out.append({"id": r["id"], "priority": r["priority"], "enabled": True,
                    "when": c["when"], "then": c["then"], "stop": c["stop"]})
    out.sort(key=lambda x: (x["priority"], x["id"]))
    return {"default": rs["default"], "rules": out}
