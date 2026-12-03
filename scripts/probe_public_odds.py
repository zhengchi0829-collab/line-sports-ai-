"""Bounded read-only production image and market shape audit."""
import ast,json,struct
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta
from scripts.tw_playsport_fallback import TZ,fetch_public_league,TableRows,groups
tree=ast.parse((Path(__file__).resolve().parents[1]/"app/team_logos.py").read_text())
assets={}
for node in tree.body:
    if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id in ("TPBL_OFFICIAL_BADGES","NCAA_VERIFIED_BADGES") for t in node.targets):
        assets.update(ast.literal_eval(node.value))
def check(item):
    name,src=item
    url="https://line-sports-ai-bot.onrender.com/team-logo?"+urlencode({"name":name,"src":src,"sport":"basketball"})
    try:
        with urlopen(Request(url,headers={"User-Agent":"line-sports-ai-readonly-verification/1.0"}),timeout=15) as r:
            data=r.read(1000000)
            valid=r.status==200 and data[:8]==bytes.fromhex("89504e470d0a1a0a") and struct.unpack(">II",data[16:24])==(128,128)
            return {"name":name,"valid_png":valid,"bytes":len(data)}
    except Exception as exc:return {"name":name,"error":type(exc).__name__}
with ThreadPoolExecutor(max_workers=3) as pool:
    for result in pool.map(check,assets.items()):print("LIVE_BADGE",json.dumps(result,ensure_ascii=False))
now=datetime.now(TZ)
for day in (now.date(),now.date()+timedelta(days=1)):
    try:
        _,html=fetch_public_league(day,"足球");p=TableRows();p.feed(html)
        count=0
        for group in groups(p.rows):
            if not group[0]["id"].startswith(day.strftime("%Y%m%d")):continue
            cells=[c for row in group for c in row["cells"] if "td-bank-bet" in c["class"]]
            if not cells:continue
            print("FOOTBALL_MARKET_SHAPE",day,json.dumps(cells[:15],ensure_ascii=False));count+=1
            if count>=3:break
        print("FOOTBALL_SAMPLE_COUNT",day,count)
    except Exception as exc:print("FOOTBALL_SOURCE_ERROR",day,type(exc).__name__,str(exc))
