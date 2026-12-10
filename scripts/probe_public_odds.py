"""Read-only acceptance for seven exact NCAA badge URLs and current health."""
import json,time,hashlib,struct
from urllib.request import urlopen
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor
BASE="https://line-sports-ai-bot.onrender.com"
def get(path):
 with urlopen(BASE+path,timeout=12) as r: return r.read(1000000),r.headers.get("Content-Type")
for attempt in range(12):
 try:
  raw,_=get("/health")
  health=json.loads(raw)
  if health.get("commit","").startswith("8ed1d030"):
   print("LIVE_HEALTH",json.dumps(health));break
 except Exception as e: print("health",type(e).__name__)
 time.sleep(5)
else:
 print("EXPECTED_COMMIT_NOT_LIVE");raise SystemExit(1)
logos=json.loads("{\"Bluefield Ramblin' Rams\":\"https://images.sidearmdev.com/convert?url=https%3a%2f%2fdxbhsrqyrr690.cloudfront.net%2fsidearm.nextgen.sites%2fbluefield.sidearmsports.com%2fimages%2flogos%2fsite%2fsite.png&type=jpeg\",\"Brescia Bearcats\":\"https://images.sidearmdev.com/fit?url=https%3a%2f%2fdxbhsrqyrr690.cloudfront.net%2fsidearm.nextgen.sites%2fcumberlandu.sidearmsports.com%2fimages%2flogos%2fBResliaUNiv.png&height=150&width=150&type=webp\",\"Cumberland Phoenix\":\"https://images.sidearmdev.com/convert?url=https%3a%2f%2fdxbhsrqyrr690.cloudfront.net%2fsidearm.nextgen.sites%2fcumberlandu.sidearmsports.com%2fimages%2flogos%2fsite%2fsite.png&type=jpeg\",\"Justice Lions\":\"https://images.sidearmdev.com/fit?url=https%3a%2f%2fdxbhsrqyrr690.cloudfront.net%2fsidearm.nextgen.sites%2fdixieathletics.com%2fimages%2f2025%2f9%2f16%2fJusticeUniversity.png&height=80&width=80&type=webp\",\"Kentucky Christian Knights\":\"https://images.sidearmdev.com/crop?url=https%3A%2F%2Fdxbhsrqyrr690.cloudfront.net%2Fsidearm.nextgen.sites%2Flibertyuni.sidearmsports.com%2Fimages%2Flogos%2FKentucky_christian.png&width=100&height=100&type=webp\",\"Nelson American Indian Warriors\":\"https://images.sidearmdev.com/fit?url=https%3a%2f%2fdxbhsrqyrr690.cloudfront.net%2fsidearm.nextgen.sites%2fnau.sidearmsports.com%2fimages%2flogos%2fsitelogo.png&height=80&width=80&type=webp\",\"Spalding Pelicans\":\"https://images.sidearmdev.com/convert?url=https%3a%2f%2fdxbhsrqyrr690.cloudfront.net%2fsidearm.nextgen.sites%2fspalding.sidearmsports.com%2fimages%2flogos%2fsite%2fsite.png&type=jpeg\"}")
def verify(pair):
 name,src=pair
 try:
  a,ct=get("/team-logo?"+urlencode({"name":name,"src":src,"sport":"basketball_ncaa","v":"2"}))
  b,_=get("/team-logo?"+urlencode({"name":name,"src":"","sport":"basketball_ncaa","v":"2"}))
  return {"team":name,"png":a.startswith(b"\x89PNG\r\n\x1a\n"),"size":struct.unpack(">II",a[16:24]),"bytes":len(a),"fallback_bytes":len(b),"different_from_fallback":hashlib.sha256(a).digest()!=hashlib.sha256(b).digest(),"mime":ct}
 except Exception as e:return {"team":name,"error":type(e).__name__}
with ThreadPoolExecutor(max_workers=3) as p:
 results=list(p.map(verify,logos.items()))
 for x in results: print(json.dumps(x,ensure_ascii=False))
try:
 a,_=get("/health/features");f=json.loads(a)
 print("FEATURES",json.dumps({k:f.get(k) for k in ("line_webhook","membership","richmenu","line_message_validation","dated_analysis_probe","platform_odds","taiwan_odds")},ensure_ascii=False))
except Exception as e:print("FEATURES",type(e).__name__)
if not all(x.get("png") and x.get("size")== (128,128) and x.get("different_from_fallback") for x in results):raise SystemExit(1)
