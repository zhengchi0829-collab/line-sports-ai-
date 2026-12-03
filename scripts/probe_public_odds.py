"""Read-only inspect exact Jarvis athletics site branding and image assets."""
from urllib.request import Request,urlopen
from urllib.parse import urljoin
from html.parser import HTMLParser
import json
class Images(HTMLParser):
    def __init__(self):super().__init__();self.items=[]
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="img" and any(k in " ".join(str(a.get(x,"")) for x in ("src","alt","class")).lower() for k in ("logo","bulldog","jarvis")):
            self.items.append(a)
def get(url,limit=1800000):
    with urlopen(Request(url,headers={"User-Agent":"line-sports-ai-logo-check/1.0"}),timeout=8) as response:
        return response.read(limit+1),response.status,response.headers.get("Content-Type"),response.url
for site in ("https://jcubulldogs.com/landing/index","https://www.jcubulldogs.com/landing/index"):
    try:
        raw,_,_,final=get(site,2000000);p=Images();p.feed(raw.decode("utf-8","replace"))
        for a in p.items[:15]:
            url=urljoin(final,a.get("src") or a.get("data-src") or "")
            print("JARVIS_ASSET",json.dumps({"url":url,"alt":a.get("alt"),"class":a.get("class")}))
            if "logo" not in url.lower() and "logo" not in str(a.get("class","")).lower():continue
            try:
                data,status,ctype,actual=get(url)
                print("JARVIS_VERIFY",json.dumps({"url":url,"actual":actual,"status":status,"type":ctype,"bytes":len(data),"signature":data[:12].hex()}))
            except Exception as exc:print("JARVIS_ERROR",type(exc).__name__)
        break
    except Exception as exc:print("JARVIS_SITE_ERROR",type(exc).__name__)
