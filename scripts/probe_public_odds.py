"""Read-only production health and logo audit, no paid calls or customer writes."""
import json, struct
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from concurrent.futures import ThreadPoolExecutor
BASE="https://line-sports-ai-bot.onrender.com"
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
def admin():
    try:
        with build_opener(NoRedirect()).open(BASE+"/admin/members",timeout=15) as r:
            return {"http":r.status,"login_required":False}
    except HTTPError as e:
        return {"http":e.code,"location":urlsplit(e.headers.get("Location","")).path}
def logo(t):
    name, old=t
    try:
        with urlopen(BASE+"/team-logo?"+urlencode({"name":name,"sport":"basketball","v":"2"}),timeout=15) as r:
            d=r.read(200000)
            png=d.startswith(b"\x89PNG\r\n\x1a\n")
            return {"team":name,"http":r.status,"size":list(struct.unpack(">II",d[16:24])) if png else [],"bytes":len(d),"different_from_old_fallback":len(d)!=old}
    except Exception as e: return {"team":name,"error":type(e).__name__}
with urlopen(BASE+"/health/features",timeout=30) as r: f=json.load(r)
out={k:f.get(k) for k in ("version","membership","line_message_validation","platform_odds","taiwan_odds","dated_analysis_probe","richmenu","line_webhook")}
out["provider_counts"]={k:v.get("cached_games") for k,v in f.get("providers",{}).items()}
out["refresh"]={k:f.get("background_refresh",{}).get(k) for k in ("active","last_fixture_slot","source_errors","source_successes")}
out["admin"]=admin()
teams={"臺北台新戰神":1399,"新北中信特攻":1399,"新北國王":1405,"桃園台啤永豐雲豹":1399,"新竹御嵿攻城獅":1399,"福爾摩沙夢想家":1405,"高雄全家海神":1399}
with ThreadPoolExecutor(max_workers=3) as p: out["logos"]=list(p.map(logo,teams.items()))
print(json.dumps(out,ensure_ascii=False))
