"""Read only team-logo source diagnosis."""
import json, re
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from concurrent.futures import ThreadPoolExecutor
urls=["https://assets.tpbl.basketball/frontend/_nuxt/"+x+".webp" for x in ("mars.BbDWfkG6","dea.BEfNfG39","kings.DsunMN-K","leopards.BGzlSG8M","lioneers.DTfkuEJZ","dreamers.8uP5AliT","aquas.CB-Rq9NB")]
def probe(url):
    try:
        with urlopen(Request(url,headers={"User-Agent":"LINE-Sports-Logo-Audit/1.0"}),timeout=12) as r:
            body=r.read(1800001)
            return {"url":url,"status":r.status,"type":r.headers.get("Content-Type"),"size":len(body),"header":body[:12].hex()}
    except HTTPError as e: return {"url":url,"status":e.code}
    except Exception as e: return {"url":url,"error":type(e).__name__}
with ThreadPoolExecutor(max_workers=7) as p: print(json.dumps(list(p.map(probe,urls))))
