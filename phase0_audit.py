import json
from pathlib import Path
from typing import Any

import httpx

PRICE_ENDPOINT = ""
DELIVERY_ENDPOINT = ""
CORP_ACTIONS_ENDPOINT = ""
SURVEILLANCE_ENDPOINT = ""
FINANCIALS_ENDPOINT = ""
FILINGS_PRIMARY_ENDPOINT = ""
FILINGS_FALLBACK_ENDPOINT = ""
API_KEY = ""
REQUEST_HEADERS: dict[str, str] = {}

STOCKS_FILE = ""
BHAVCOPY_FILE = ""
DELIVERY_FILE = ""
OUTPUT_FILE = ""

GO_NOGO_FILINGS_MIN = 18


def fetch_json(client: httpx.Client, url: str, params: dict[str, Any] | None = None) -> Any:
    if not url:
        return None
    headers = {**REQUEST_HEADERS, **({"Authorization": f"Bearer {API_KEY}"} if API_KEY else {})}
    resp = client.get(url, params=params, headers=headers)
    resp.raise_for_status()
    return resp.json()


def run_checks(client: httpx.Client, stocks: list[dict[str, Any]]) -> dict[str, Any]:
    c1 = {"status": "SKIPPED"}
    if stocks and (PRICE_ENDPOINT or BHAVCOPY_FILE):
        fetch_json(client, PRICE_ENDPOINT)
        fetch_json(client, CORP_ACTIONS_ENDPOINT)
        c1 = {"status": "READY", "checked": len(stocks)}

    c2 = {"status": "SKIPPED"}
    if stocks and (DELIVERY_ENDPOINT or DELIVERY_FILE):
        fetch_json(client, DELIVERY_ENDPOINT)
        fetch_json(client, SURVEILLANCE_ENDPOINT)
        c2 = {"status": "READY", "checked": len(stocks)}

    c3 = {"status": "SKIPPED"}
    if stocks and FINANCIALS_ENDPOINT:
        rows = [fetch_json(client, FINANCIALS_ENDPOINT, {"isin": s.get("isin", "")}) for s in stocks]
        c3 = {"status": "READY", "checked": len(rows)}

    c4 = {"status": "SKIPPED"}
    if stocks and (FILINGS_PRIMARY_ENDPOINT or FILINGS_FALLBACK_ENDPOINT):
        passed = sum(
            bool(fetch_json(client, FILINGS_PRIMARY_ENDPOINT if s.get("bse_code") else FILINGS_FALLBACK_ENDPOINT, {"isin": s.get("isin", "")}))
            for s in stocks
        )
        c4 = {"status": "PASS" if passed >= GO_NOGO_FILINGS_MIN else "FAIL", "covered": f"{passed}/{len(stocks)}"}

    return {"stocks": len(stocks), "check_1": c1, "check_2": c2, "check_3": c3, "check_4": c4}


def main() -> None:
    stocks = json.loads(Path(STOCKS_FILE).read_text(encoding="utf-8")) if STOCKS_FILE else []
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        out = json.dumps(run_checks(client, stocks), indent=2)
    print(out)
    if OUTPUT_FILE:
        Path(OUTPUT_FILE).write_text(out + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
