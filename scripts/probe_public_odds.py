"""Temporary read-only NCAA missing logo audit; no cache or quota writes."""
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from urllib.request import Request,urlopen
from urllib.parse import urlencode
import json
from concurrent.futures import ThreadPoolExecutor

def fetch(url,limit=3000000):
    with urlopen(Request(url,headers={"User-Agent":"line-sports-ai-source-check/1.0"}),timeout=8) as response:
        return response.read(limit+1),response.headers.get("Content-Type",""),response.status,response.url

def main():
    now=datetime.now(ZoneInfo("Asia/Taipei"))
    missing={}
    base="https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball"
    for offset in (0,1):
        day=now+timedelta(days=offset)
        raw,_,_,_=fetch(base+"/scoreboard?"+urlencode({"dates":day.strftime("%Y%m%d"),"groups":"50","limit":"100"}))
        data=json.loads(raw)
        for event in data.get("events",[]):
            for comp in event.get("competitions",[]):
                for competitor in comp.get("competitors",[]):
                    team=competitor.get("team",{})
                    if not team.get("logo") and not team.get("logos"):
                        missing[str(team.get("id",""))]=team.get("displayName","")
    print("NCAA_MISSING",json.dumps(missing,ensure_ascii=False))
    def inspect(item):
        ident,name=item
        if not ident.isdigit(): return {"id":ident,"name":name,"status":"invalid_id"}
        result={"id":ident,"name":name}
        try:
            raw,_,_,_=fetch(base+"/teams/"+ident)
            team=json.loads(raw).get("team",{})
            result["identity"]=team.get("displayName")
            result["logos"]=[x.get("href") for x in team.get("logos",[]) if isinstance(x,dict)]
            for url in result["logos"][:2]:
                if not isinstance(url,str) or not url.startswith("https://a.espncdn.com/"): continue
                data,ctype,status,final=fetch(url,1800000)
                if status==200 and final==url and ctype.startswith("image/") and 60<len(data)<=1800000:
                    result["verified_logo"]=url;break
        except Exception as exc: result["error"]=type(exc).__name__
        return result
    with ThreadPoolExecutor(max_workers=3) as pool:
        for row in pool.map(inspect,list(missing.items())[:20]): print("NCAA_LOGO",json.dumps(row,ensure_ascii=False))
    return 0
if __name__=="__main__":raise SystemExit(main())
