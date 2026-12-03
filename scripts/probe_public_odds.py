"""Read-only check of the exact Athletic Logo image identified on Jarvis official brand page."""
from urllib.request import Request,urlopen
import json
for url in ("https://jarvis.edu/wp-content/uploads/2025/07/download-2025-07-21T142917.995.jpg","https://www.jarvis.edu/wp-content/uploads/2025/07/download-2025-07-21T142917.995-480x457.jpg"):
    try:
        with urlopen(Request(url,headers={"User-Agent":"line-sports-ai-logo-check/1.0"}),timeout=8) as r:
            b=r.read(1800001)
            print("JARVIS_DIRECT",json.dumps({"url":url,"actual":r.url,"status":r.status,"type":r.headers.get("Content-Type"),"bytes":len(b),"jpeg":b.startswith(bytes.fromhex("ffd8ff"))}))
    except Exception as exc:print("JARVIS_DIRECT_ERROR",url,type(exc).__name__)
