"""Read-only production TPBL logo verification following format repair."""
import json, struct, time
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor
teams={"臺北台新戰神":1399,"新北中信特攻":1399,"新北國王":1405,"桃園台啤永豐雲豹":1399,"新竹御嵿攻城獅":1399,"福爾摩沙夢想家":1405,"高雄全家海神":1399}
def check(t):
    name, prior=t
    try:
        q=urlencode({"name":name,"src":"","sport":"basketball","v":"2"})
        with urlopen(Request("https://line-sports-ai-bot.onrender.com/team-logo?"+q),timeout=15) as r:
            d=r.read(200000)
            png=d.startswith(b"\x89PNG\r\n\x1a\n")
            return {"team":name,"http":r.status,"png":png,"size":list(struct.unpack(">II",d[16:24])) if png else [],"before_bytes":prior,"after_bytes":len(d),"changed":len(d)!=prior}
    except Exception as e:
        return {"team":name,"error":type(e).__name__}
for attempt in range(3):
    with ThreadPoolExecutor(max_workers=3) as p: rows=list(p.map(check,teams.items()))
    print(json.dumps(rows,ensure_ascii=False))
    if all(x.get("png") and x.get("size")==[128,128] and x.get("changed") for x in rows): break
    if attempt<2: time.sleep(12)
else:
    raise SystemExit(1)
