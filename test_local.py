import asyncio, json, time
import httpx
import compiler as C
import main

ATO02 = {"when": {"all": [
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    {"fact": "counterparty.is_new", "op": "eq", "value": True},
    {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
             {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}
ATO03 = {"when": {"all": [
    {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}


async def fake_compile(text):
    await asyncio.sleep(0.05)
    if "BAD" in text:
        raise ValueError("cannot")
    return json.loads(json.dumps(ATO03 if "log in" in text else ATO02))

C.compile_rule = fake_compile

T0 = "2026-12-10T{:02d}:{:02d}:00+06:00"
CUST = {"id": "C-113", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1460,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}


def base(sid, seq, typ, mm, **kw):
    d = {"session_id": sid, "seq": seq, "type": typ, "ts": T0.format(23, mm),
         "received_at": T0.format(23, mm)}
    d.update(kw)
    return d


def rs(version, rules):
    return {"version": version, "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": i, "priority": pr, "enabled": True, "text": tx} for i, pr, tx in rules]}


R1 = rs("R-1", [("R-ATO-02", 10, "If the customer's SIM was swapped ... then decline it")])
R2 = rs("R-2", [("R-ATO-02", 10, "Decline it ... swapped"), ("R-ATO-03", 20, "failed to log in ...hold it")])


def transfer(sid, seq, mm, amt=15000, first=None, rail="NPSB", cp="X-771"):
    return base(sid, seq, "TRANSFER", mm, customer=CUST, account_id="A-113", amount=amt, rail=rail,
                device_id="D1", geo="Dhaka",
                counterparty={"account_id": cp, "bank": "EB", "name": "R", "first_seen": first}, memo="x")


async def main_test():
    tr = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        async def post(p):
            r = await c.post("/decide", json=p)
            return r.status_code, r.json()

        sid = "S-1"
        cfg = {"night_start": T0.format(22, 0), "night_end": T0.format(23, 59), "hold_capacity_per_hour": 1,
               "gap_timeout_ms": 1500,
               "accounts": [{"account_id": "A-113", "customer_id": "C-113", "balance": 100000},
                            {"account_id": "A-200", "customer_id": "C-200", "balance": 0}],
               "rules": R1}
        # unknown session
        print("unknown session:", await post(transfer(sid, 6, 20)))
        print("start:", await post(base(sid, 1, "SESSION_START", 0, config=cfg)))
        print("dup start:", await post(base(sid, 1, "SESSION_START", 0, config=cfg)))
        # out of order wave: seq 4 and 3 concurrently (+ rules update at 5 afterward)
        swap = base(sid, 2, "SIM_SWAP", 5, customer=CUST)
        print("swap:", await post(swap))
        l3 = base(sid, 3, "LOGIN", 6, customer=CUST, device_id="D1", geo="Dhaka", success=False)
        l4 = base(sid, 4, "LOGIN", 7, customer=CUST, device_id="D1", geo="Dhaka", success=False)
        async def late(p, d):
            await asyncio.sleep(d); return await post(p)
        a, b = await asyncio.gather(late(l4, 0), late(l3, 0.08))
        print("ooo 4,3:", a[0], b[0])
        print("rules update:", await post(base(sid, 5, "RULES_UPDATE", 8, rules=R2)))
        # rule ATO-02 matches? new payee, amount 15000, no out_count -> no. ATO-03 matches -> HOLD
        r6 = await post(transfer(sid, 6, 10, first=None))
        print("t6 (expect HOLD):", r6)
        # second hold same hour -> capacity exceeded -> APPROVE
        r7 = await post(transfer(sid, 7, 11, 1000, first="2026-12-01", cp="X-9"))
        print("t7 (expect HOLD_CAPACITY_EXCEEDED):", r7[1]["decision"], r7[1]["reason_codes"], r7[1]["balance_after"])
        # verdict FRAUD on 6 -> release; payee confirmed
        print("verdict:", await post(base(sid, 8, "ANALYST_VERDICT", 12, ref_seq=6, verdict="FRAUD")))
        r9 = await post(transfer(sid, 9, 13, 60000, first=None))
        print("t9 (expect DECLINE+FREEZE):", r9[1]["decision"], r9[1]["actions"], r9[1]["facts"])
        r10 = await post(transfer(sid, 10, 14, 10))
        print("t10 (expect ACCOUNT_FROZEN):", r10[1]["reason_codes"])
        # dropped seq 11, send 12 -> waits ~1.5s, then 12 processed; late 11 -> STALE
        t = time.time()
        r12 = await post(base(sid, 12, "SALARY_CREDIT", 16, customer=CUST, account_id="A-113", amount=500, source="X"))
        print("gap wait %.2fs" % (time.time() - t), r12[1]["balance_after"])
        print("late 11:", await post(base(sid, 11, "SIM_SWAP", 15, customer=CUST)))
        # dup returns same, mismatch 409
        print("dup 6 same:", (await post(transfer(sid, 6, 10, first=None)))[1]["decision"])
        print("dup 6 diff:", await post(transfer(sid, 6, 10, 777, first=None)))
        # validation
        bad = transfer(sid, 13, 20); bad["amount"] = -5
        print("invalid amount:", await post(bad))
        bad = transfer(sid, 13, 20); del bad["device_id"]
        print("missing:", await post(bad))
        bad = transfer(sid, 13, 20); bad["account_id"] = "A-999"
        print("unknown acct:", await post(bad))
        print("unknown type:", await post(base(sid, 13, "FOO", 20)))
        r = await c.post("/decide", content=b"{nope"); print("malformed:", r.status_code, r.json())
        # compile fail on update -> 422, previous rules stay; dup gets same 422
        bu = base(sid, 13, "RULES_UPDATE", 21, rules=rs("R-3", [("X", 1, "BAD")]))
        print("422:", await post(bu), await post(bu))

        # concurrency: 30 simultaneous withdrawals vs balance for isolated session
        sid2 = "S-2"
        cfg2 = dict(cfg, accounts=[{"account_id": "A-113", "customer_id": "C-113", "balance": 10000}],
                    rules=rs("R-0", []))
        await post(base(sid2, 1, "SESSION_START", 0, config=cfg2))
        res = await asyncio.gather(*[post(transfer(sid2, 2 + i, 1 + i, 1000)) for i in range(30)])
        ok = [r for r in res if r[1]["decision"] == "APPROVE"]
        print("approved of 30 (expect 10):", len(ok), "final:", res[-1][1]["balance_after"])

asyncio.run(main_test())
