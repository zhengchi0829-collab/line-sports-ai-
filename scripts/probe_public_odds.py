"""One-time read-only production verification; no customer actions or paid API requests."""
import json
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlencode
from concurrent.futures import ThreadPoolExecutor

BASE = "https://line-sports-ai-bot.onrender.com"
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def check_admin():
    try:
        with build_opener(NoRedirect()).open(Request(BASE + "/admin/members"), timeout=20) as r:
            return {"http": r.status, "login_required": False}
    except HTTPError as e:
        return {"http": e.code, "location_path": urlsplit(e.headers.get("Location", "")).path,
                "login_required": e.code in (301,302,303,307,308,401,403)}
    except Exception as e:
        return {"error": type(e).__name__}

def check_logo(name, url):
    try:
        q = urlencode({"name":name, "src":url, "sport":"basketball", "v":"2"})
        with urlopen(Request(BASE + "/team-logo?" + q), timeout=20) as r:
            data=r.read(200000)
            return {"name":name,"http":r.status,"png":data.startswith(b"\x89PNG\r\n\x1a\n"),"bytes":len(data)}
    except Exception as e:
        return {"name":name,"error":type(e).__name__}

def main():
    with urlopen(Request(BASE + "/health/features"), timeout=40) as r:
        f=json.load(r)
    safe={"version":f.get("version"),"line_message_validation":f.get("line_message_validation"),
          "richmenu":f.get("richmenu"),"membership":f.get("membership"),
          "platform_odds":f.get("platform_odds"),"taiwan_odds":f.get("taiwan_odds"),
          "dated_analysis_probe":f.get("dated_analysis_probe"),
          "provider_counts":{k:v.get("cached_games") for k,v in f.get("providers",{}).items()},
          "background_refresh":{k:f.get("background_refresh",{}).get(k) for k in ("active","last_fixture_slot","counts","source_successes")},
          "admin":check_admin()}
    # Only existing public image endpoints, no private user data.
    teams=[("臺北台新戰神",""),("新北中信特攻",""),("新北國王",""),("桃園台啤永豐雲豹",""),("新竹御嵿攻城獅",""),("福爾摩沙夢想家",""),("高雄全家海神","")]
    with ThreadPoolExecutor(max_workers=3) as pool:
        safe["logos"]=list(pool.map(lambda t:check_logo(*t),teams))
    print(json.dumps(safe,ensure_ascii=False))
if __name__=="__main__":
    main()
