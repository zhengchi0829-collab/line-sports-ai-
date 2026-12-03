"""Read-only inspection of official Jarvis athletic logo section."""
from urllib.request import Request,urlopen
from html.parser import HTMLParser
from urllib.parse import urljoin
import re,json
url="https://www.jarvis.edu/advancement/public-relations/brand-standards/"
with urlopen(Request(url,headers={"User-Agent":"line-sports-ai-logo-check/1.0"}),timeout=10) as response:
    html=response.read(2000000).decode("utf-8","replace")
    for match in re.finditer(r"Athletic Logo",html,re.I):
        print("JARVIS_SECTION",html[max(0,match.start()-1800):match.start()+2400])
