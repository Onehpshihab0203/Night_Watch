import asyncio, json, sys, httpx
import compiler as C, main
import test_local_mock  # sets mock compiler
d=json.load(open(sys.argv[1]))
async def run():
    tr=httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        async def post(ev):
            r=await c.post("/decide", json=ev); return r.status_code, r.json()
        dl=d['deliveries']; i=0; bad=0; tot=0
        while i<len(dl):
            if dl[i]['wave']=='ooo':
                grp=[]; 
                while i<len(dl) and dl[i]['wave']=='ooo': grp.append(dl[i]); i+=1
                order=d['waves'][0]['order']
                grp.sort(key=lambda x: order.index(x['event']['seq']))
                async def late(x,k):
                    await asyncio.sleep(0.03*k); return await post(x['event'])
                res=await asyncio.gather(*[late(x,k) for k,x in enumerate(grp)])
                pairs=list(zip(grp,res))
            else:
                pairs=[(dl[i], await post(dl[i]['event']))]; i+=1
            for x,(st,b) in pairs:
                exp=x['body']; tot+=1
                diffs=[]
                if st!=x['status']: diffs.append(('status',st,x['status']))
                for k in ('decision','reason_codes','matched_rules','actions','balance_after'):
                    if k in exp and b.get(k)!=exp[k]: diffs.append((k,b.get(k),exp[k]))
                for k,v in exp.get('facts',{}).items():
                    if b.get('facts',{}).get(k)!=v: diffs.append(('facts.'+k,b.get('facts',{}).get(k),v))
                print(x['event']['seq'], x['event']['type'], 'OK' if not diffs else diffs)
                bad+=bool(diffs)
        print('mismatching events:',bad,'of',tot)
asyncio.run(run())
