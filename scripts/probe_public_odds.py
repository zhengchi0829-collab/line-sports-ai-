"""Bounded read-only verification of exact NCAA athletics logo candidates."""
from urllib.request import Request,urlopen
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor
import json,struct
ASSETS={
"Mitchell Mariners":"https://upload.wikimedia.org/wikipedia/commons/b/ba/Mitchell_athletics_wmark.png",
"Virginia Lynchburg Dragons":"https://upload.wikimedia.org/wikipedia/commons/1/14/Vul_dragons_wordmark.png",
"North Central (MN) Rams":"https://upload.wikimedia.org/wikipedia/commons/2/23/Ncu_athletics_wmark.png",
"St. Francis (IL) Fighting Saints":"https://dxbhsrqyrr690.cloudfront.net/sidearm.nextgen.sites/stfsill.sidearmsports.com/images/logos/site/site.png",
"Mission Patriots":"https://dxbhsrqyrr690.cloudfront.net/sidearm.nextgen.sites/bapt.sidearmsports.com/images/logos/site/site.png",
}
def check(item):
    team,url=item
    result={"team":team,"url":url,"valid":False}
    try:
        with urlopen(Request(url,headers={"User-Agent":"line-sports-ai-logo-check/1.0"}),timeout=8) as resp:
            data=resp.read(1800001)
            ct=resp.headers.get("Content-Type","").split(";")[0]
            w,h=struct.unpack(">II",data[16:24]) if data.startswith(b"\x89PNG\r\n\x1a\n") else (0,0)
            result.update(status=resp.status,content_type=ct,width=w,height=h,bytes=len(data),valid=resp.status==200 and resp.url==url and ct=="image/png" and 60<=len(data)<=1800000 and 0<w<=4096 and 0<h<=4096)
    except Exception as exc:result["error"]=type(exc).__name__
    return result
with ThreadPoolExecutor(max_workers=3) as pool:
    for result in pool.map(check,ASSETS.items()):
        print("NCAA_PNG",json.dumps(result,ensure_ascii=False))
