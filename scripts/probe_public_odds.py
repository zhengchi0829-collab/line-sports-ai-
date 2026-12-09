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


# Inspect official MLB fixture identity and actual five-game history; no odds APIs.
from datetime import date, timedelta
from urllib.parse import urlencode
def mlb(path, params):
    with urlopen("https://statsapi.mlb.com/api/v1/"+path+"?"+urlencode(params),timeout=15) as res:
        return json.load(res)
def games(payload):
    return [g for d in payload.get("dates",[]) for g in d.get("games",[])]
def pair(g):
    return [g["teams"][side]["team"] for side in ("home","away")]
def brief(g):
    return {"gamePk":g.get("gamePk"),"date":g.get("officialDate"),"type":g.get("gameType"),"teams":pair(g)}
try:
    teams={t["id"] for t in mlb("teams",{"sportId":1}).get("teams",[])}
    upcoming=games(mlb("schedule",{"sportId":1,"startDate":"2027-02-19","endDate":"2027-03-31"}))
    exhibition=next((g for g in upcoming if any("Northeastern" in t["name"] for t in pair(g))),None)
    regular=next((g for g in upcoming if g.get("gameType")=="R" and all(t["id"] in teams for t in pair(g))),None)
    if not regular:
        regular=next((g for g in upcoming if all(t["id"] in teams for t in pair(g))),None)
    result={"mlb_team_count":len(teams),"exhibition":brief(exhibition) if exhibition else None,"representative":brief(regular) if regular else None}
    if exhibition:
        result["exhibition_membership"]=[t["id"] in teams for t in pair(exhibition)]
    if regular:
        end=date(2026,12,9); start=end-timedelta(days=240)
        evidence=[]
        for t in pair(regular):
            history=games(mlb("schedule",{"sportId":1,"teamId":t["id"],"startDate":start.isoformat(),"endDate":end.isoformat()}))
            finished=[g for g in history if g.get("status",{}).get("abstractGameState")=="Final" and all("score" in g["teams"][s] for s in ("home","away"))]
            finished=sorted(finished,key=lambda g:g.get("gameDate",""),reverse=True)
            roster=mlb("teams/"+str(t["id"])+"/roster",{"rosterType":"active"}).get("roster",[])
            evidence.append({"team":t,"completed_count":len(finished),"last_five":[{"gamePk":g.get("gamePk"),"date":g.get("officialDate"),"scores":[g["teams"][s]["score"] for s in ("home","away")]} for g in finished[:5]],"active_roster_count":len(roster)})
        result["history"]=evidence
    print("MLB_SOURCE_AUDIT "+json.dumps(result,ensure_ascii=False))
except Exception as exc:
    print("MLB_SOURCE_AUDIT "+json.dumps({"error":type(exc).__name__,"http":getattr(exc,"code",None)}))

# Exercise the identical deployed analysis module, not just the upstream source.
import sys, subprocess, asyncio, pathlib, hashlib
try:
    import httpx
except ImportError:
    subprocess.check_call([sys.executable,"-m","pip","install","--disable-pip-version-check","httpx>=0.27,<1"])
    import httpx
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from app.baseball_analysis import verified_baseball_analysis, UNAVAILABLE
async def model_check():
    if not regular or not exhibition:
        raise RuntimeError("required actual fixture missing")
    async with httpx.AsyncClient() as client:
        regular_pair=pair(regular)
        result=await verified_baseball_analysis(client,"MLB",regular_pair[0]["name"],regular_pair[1]["name"],as_of=date.fromisoformat(regular["officialDate"]))
        exhibit_pair=pair(exhibition)
        blocked=await verified_baseball_analysis(client,"MLB",exhibit_pair[0]["name"],exhibit_pair[1]["name"],as_of=date.fromisoformat(exhibition["officialDate"]))
    metrics=result[3] or {}
    evidence={"module_sha256":hashlib.sha256((pathlib.Path(__file__).resolve().parents[1]/"app/baseball_analysis.py").read_bytes()).hexdigest(),"regular_form_available":result!=UNAVAILABLE,"form_games":metrics.get("form_games"),"both_rosters_present":result[1].count("目前登錄球員（非確定先發）") == 2,"total_model_present":metrics.get("total") is not None,"handicap_model_present":metrics.get("handicap") is not None,"expected_total_present":metrics.get("expected_total") is not None,"exhibition_unverified":blocked==UNAVAILABLE}
    print("MLB_MODEL_AUDIT "+json.dumps(evidence,ensure_ascii=False))
    if not all([evidence["regular_form_available"],evidence["form_games"]==5,evidence["both_rosters_present"],evidence["total_model_present"],evidence["handicap_model_present"],evidence["expected_total_present"],evidence["exhibition_unverified"]]):
        raise AssertionError("model or exhibition safety check failed")
asyncio.run(model_check())
