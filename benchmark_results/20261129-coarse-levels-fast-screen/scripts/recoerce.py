"""Re-apply fast_screen.coerce_payload to saved llm_payloads (no new LLM calls)."""
import json, sys
from app.services.fast_screen import coerce_payload
src, dst = sys.argv[1], sys.argv[2]
with open(src) as f, open(dst, "w") as g:
    for line in f:
        r = json.loads(line)
        if r.get("status") == "ok" and isinstance(r.get("llm_payload"), dict):
            c = coerce_payload(r["llm_payload"])
            r["body_sites"], r["conditions"] = c["body_sites"], c["conditions"]
            r["body_regions"] = sorted({s["region"] for s in c["body_sites"] if s["region"]})
            r["condition_categories"] = sorted({x["category"] for x in c["conditions"] if x["category"]})
        g.write(json.dumps(r) + "\n")
