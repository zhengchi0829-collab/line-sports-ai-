"""Read-only production acceptance after transient fixture recovery repair."""
import json,time
from urllib.request import urlopen
BASE="https://line-sports-ai-bot.onrender.com"
def get(path):
 with urlopen(BASE+path,timeout=10) as r:
  return json.load(r)
for attempt in range(20):
 try:
  h=get("/health")
  if h.get("commit","").startswith("7305d708"):
   f=get("/health/features")
   b=f.get("background_refresh",{})
   if b.get("last_fixture_refresh_epoch") and b.get("source_successes"):
    print("HEALTH",json.dumps(h))
    print("FEATURES",json.dumps({k:f.get(k) for k in ("line_webhook","richmenu","line_message_validation","dated_analysis_probe","platform_odds","taiwan_odds","membership","background_refresh")},ensure_ascii=False))
    break
 except Exception as e:print("probe",type(e).__name__)
 time.sleep(5)
else:raise SystemExit("EXPECTED_COMMIT_OR_REFRESH_NOT_READY")
if h.get("status")!="ok" or f.get("line_webhook",{}).get("status")!="ready" or f.get("richmenu",{}).get("action_count")!=6 or f.get("line_message_validation")!=200 or len(b.get("source_successes",{}))!=16 or any(not v for v in b.get("source_successes",{}).values()) or any(b.get("source_errors",{}).values()):raise SystemExit("PRODUCTION_ACCEPTANCE_INCOMPLETE")
