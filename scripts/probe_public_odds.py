"""Read-only check official school athletic image links, no odds API or production writes."""
import json,re
from html.parser import HTMLParser
from urllib.request import Request,urlopen
from urllib.parse import urljoin
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
class Links(HTMLParser):
 def __init__(self): super().__init__(); self.images=[]
 def handle_starttag(self,tag,attrs):
  a=dict(attrs)
  if tag=="img":
   src=a.get("src") or a.get("data-src") or ""
   alt=a.get("alt") or ""
   if src and re.search(r"logo|brand|badge|wordmark|mascot|ram|bearcat|phoenix|knight|lion|warrior|nelson|sagu",src+" "+alt,re.I):
    self.images.append((src,alt[:100]))
  if tag=="meta" and a.get("property")=="og:image": self.images.append((a.get("content",""),"og:image"))
def read(url,lim):
 with urlopen(Request(url,headers={"User-Agent":"Mozilla/5.0 (compatible; athletics asset verification)"}),timeout=12) as r:
  return r.url,r.headers.get("Content-Type",""),r.read(lim+1)
def audit(pair):
 name,site=pair
 try:
  url,ct,body=read(site,4_000_000)
  if len(body)>4_000_000: return {"name":name,"error":"page too large"}
  p=Links();p.feed(body.decode("utf-8","replace"))
  out=[]
  for src,alt in list(dict.fromkeys(p.images))[:40]:
   u=urljoin(url,src)
   if not u.startswith("https://"):continue
   if not re.search(r"logo|brand|badge|wordmark|mascot|nelson|sagu",src+" "+alt,re.I) and alt!="og:image": continue
   try:
    target,mime,blob=read(u,1800000)
    sig="png" if blob.startswith(b"\x89PNG\r\n\x1a\n") else "jpeg" if blob.startswith(b"\xff\xd8") else "webp" if blob[:4]==b"RIFF" and blob[8:12]==b"WEBP" else "other"
    out.append({"url":target,"alt":alt,"mime":mime,"bytes":len(blob),"sig":sig,"sha":sha256(blob).hexdigest()[:12]})
   except Exception as e: out.append({"url":u,"alt":alt,"error":type(e).__name__})
  return {"name":name,"page":url,"assets":out}
 except Exception as e:return {"name":name,"error":type(e).__name__}
sites={"Nelson American Indian Warriors":"https://nauathletics.com/sports/mens-basketball/schedule/2026-27","Nelson NCCAA member":"https://thenccaa.org/sports/2017/7/7/SAGU_American_Indian_College.aspx"}
with ThreadPoolExecutor(max_workers=3) as pool:
 for item in pool.map(audit,sites.items()):print(json.dumps(item,ensure_ascii=False))
from urllib.parse import urlencode
from struct import unpack
try:
 _,_,blob=read("https://thenccaa.org/common/controls/image_handler.aspx?thumb_id=0&image_path=/images/2026/5/27/Mascot.png",1800000)
 print("NELSON_DIMENSIONS",unpack(">II",blob[16:24]))
except Exception as e: print("NELSON_DIMENSIONS",type(e).__name__)
def live(pair):
 name,src=pair
 try:
  _,mime,blob=read("https://line-sports-ai-bot.onrender.com/team-logo?"+urlencode({"name":name,"src":src,"sport":"basketball_ncaa","v":"2"}),1000000)
  return {"live":name,"mime":mime,"size":unpack(">II",blob[16:24]),"bytes":len(blob)}
 except Exception as e:return {"live":name,"error":type(e).__name__}
try:
 _,_,b=read("https://line-sports-ai-bot.onrender.com/health",100000)
 print("LIVE_HEALTH",b.decode())
except Exception as e: print("LIVE_HEALTH",type(e).__name__)
logos={"Bluefield Ramblin' Rams":"https://images.sidearmdev.com/convert?url=https%3a%2f%2fdxbhsrqyrr690.cloudfront.net%2fsidearm.nextgen.sites%2fbluefield.sidearmsports.com%2fimages%2flogos%2fsite%2fsite.png&type=jpeg","Cumberland Phoenix":"https://images.sidearmdev.com/convert?url=https%3a%2f%2fdxbhsrqyrr690.cloudfront.net%2fsidearm.nextgen.sites%2fcumberlandu.sidearmsports.com%2fimages%2flogos%2fsite%2fsite.png&type=jpeg","Justice Lions":"https://images.sidearmdev.com/fit?url=https%3a%2f%2fdxbhsrqyrr690.cloudfront.net%2fsidearm.nextgen.sites%2fdixieathletics.com%2fimages%2f2025%2f9%2f16%2fJusticeUniversity.png&height=80&width=80&type=webp","Nelson American Indian Warriors":"https://thenccaa.org/common/controls/image_handler.aspx?thumb_id=0&image_path=/images/2026/5/27/Mascot.png"}
with ThreadPoolExecutor(max_workers=4) as p:
 for item in p.map(live,logos.items()):print(json.dumps(item,ensure_ascii=False))
