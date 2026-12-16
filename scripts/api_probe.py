"""Manual Auto.dev inventory feasibility probe; no credentials or results committed."""
import json
import os
import time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from urllib.error import HTTPError

BASE = "https://api.auto.dev/listings"
KEY = os.environ["AUTODEV_API_KEY"]
if not KEY.strip():
    raise SystemExit("Missing AUTODEV_API_KEY")
budget = int(os.environ.get("MAX_CALLS", "50"))
if not 1 <= budget <= 50:
    raise SystemExit("MAX_CALLS must be between 1 and 50")
calls = 0
results = {}
summaries = []
# Initial sample, not the final project shortlist.
models = [("Volkswagen", "Jetta"), ("Mazda", "Mazda3"), ("Jeep", "Compass")]
for make, model in models:
    rows = []
    total = None
    for page in range(1, 16):
        if calls >= budget:
            break
        query = dict(zip="98034", distance=50, limit=20, page=page, sort="updatedAt.desc", includes="total")
        query.update({"vehicle.make": make, "vehicle.model": model,
                      "vehicle.year": "2023-2027", "retailListing.price": "1-20000"})
        req = Request(BASE + "?" + urlencode(query), headers={"Authorization": "Bearer " + KEY, "Accept": "application/json"})
        calls += 1
        try:
            with urlopen(req, timeout=30) as response:
                payload = json.load(response)
        except HTTPError as exc:
            raise SystemExit(f"Auto.dev HTTP {exc.code}; stopped after {calls} attempted calls") from None
        batch = payload.get("data")
        if not isinstance(batch, list):
            raise SystemExit("Unexpected listing response shape")
        total = payload.get("total", total)
        rows.extend(batch)
        if not batch or not payload.get("links", {}).get("next"):
            break
        time.sleep(0.3)
    results[model] = rows
    vins = {r.get("vehicle", {}).get("vin") or r.get("vin") for r in rows}
    vins.discard(None)
    summaries.append({"make": make, "model": model, "reported_total": total, "rows": len(rows), "unique_vins": len(vins)})
    print(f"{make} {model}: {len(rows)} rows; {len(vins)} unique VINs; reported total {total}")
out = Path("probe-output")
out.mkdir(exist_ok=True)
(out / "listings.json").write_text(json.dumps(results, indent=2))
(out / "summary.json").write_text(json.dumps({"attempted_calls": calls, "models": summaries}, indent=2))
print(f"Attempted calls: {calls} of {budget}")
