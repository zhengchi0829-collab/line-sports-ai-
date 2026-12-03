"""Read-only inspection of exact college athletics sites for logo sources."""
from urllib.request import Request,urlopen
from urllib.parse import urljoin
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
import hashlib,json

SITES={
"Mitchell Mariners":"https://mitchellathletics.com/landing/index",
"Virginia Lynchburg Dragons":"https://athletics.vul.edu/landing/index",
"St. Francis (IL) Fighting Saints":"https://gofightingsaints.com/",
"Mission Patriots":"https://gopatriotathletics.com/",
"North Central (MN) Rams":"https://ncurams.com/",
"Jarvis Christian Bulldogs":"https://www.jarvis.edu/advancement/public-relations/brand-standards/",
}
COMMONS={
"Mitchell Mariners":"Mitchell_athletics_wmark.png",
"Virginia Lynchburg Dragons":"Vul_dragons_wordmark.png",
"North Central (MN) Rams":"Ncu_athletics_wmark.png",
}
class Logos(HTMLParser):
    def __init__(self): super().__init__(); self.images=[]
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="img":
            text=" ".join(str(a.get(k,"")) for k in ("alt","class","id","src"))
            if any(x in text.lower() for x in ("logo","brand","wordmark","bulldog")):
                self.images.append({k:a.get(k) for k in ("src","data-src","alt","class") if a.get(k)})
def inspect(item):
    team,url=item
    result={"team":team,"source":url}
    try:
        with urlopen(Request(url,headers={"User-Agent":"line-sports-ai-logo-check/1.0"}),timeout=10) as resp:
            data=resp.read(2000000);p=Logos();p.feed(data.decode("utf-8","replace"))
            result["candidates"]=[{**x,"resolved":urljoin(resp.url,x.get("src") or x.get("data-src") or "")} for x in p.images[:12]]
    except Exception as exc: result["error"]=type(exc).__name__
    if team in COMMONS:
        name=COMMONS[team];md5=hashlib.md5(name.encode()).hexdigest()
        candidate="https://upload.wikimedia.org/wikipedia/commons/"+md5[0]+"/"+md5[:2]+"/"+name
        try:
            with urlopen(Request(candidate,headers={"User-Agent":"line-sports-ai-logo-check/1.0"}),timeout=10) as resp:
                data=resp.read(1800001)
                if resp.status==200 and data.startswith(b"\x89PNG\r\n\x1a\n") and len(data)<=1800000: result["verified_commons"]=candidate
        except Exception as exc:result["commons_error"]=type(exc).__name__
    return result
with ThreadPoolExecutor(max_workers=3) as pool:
    for result in pool.map(inspect,SITES.items()):print("NCAA_ASSETS",json.dumps(result,ensure_ascii=False))
