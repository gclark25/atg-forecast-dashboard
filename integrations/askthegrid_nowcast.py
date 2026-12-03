"""
Client helpers for askthegrid.com's Nowcast area (SCED-level estimates of BESS
state of charge, base points and other SCED fields).

Built against the area's real OpenAPI spec (GET /api/v1/openapi.json?area=nowcast):

  GET  /api/v1/grid/nowcast/assets   listNowcastAssets  -- find resources by kind
  POST /api/v1/grid/nowcast          getNowcast         -- one resource: latest
                                     SCED fields (p10/p50/p90) plus optional
                                     5-minute history for ONE metric, max 48 hours

Reuses key handling and the error base class from integrations/askthegrid.py so
there is one place that knows about ASKTHEGRID_API_KEY. It has its own request
function because the Nowcast guide requires a User-Agent header (a request
without one can be refused before it reaches the API) and because this area
uses POST.
"""

import logging
import time

import requests

from integrations.askthegrid import (
    BASE_URL,
    AskTheGridError,
    _get_api_key,
)

log = logging.getLogger("askthegrid.nowcast")

USER_AGENT = "hen-atg-forecast-dashboard-nowcast/0.1"
SPEC_PATH = "/api/v1/openapi.json"
ASSETS_PATH = "/api/v1/grid/nowcast/assets"
NOWCAST_PATH = "/api/v1/grid/nowcast"
RETRYABLE = (429, 500, 502, 504)  # 503 is documented as "no model run yet": not worth retrying


class NowcastHTTPError(AskTheGridError):
    """Non-200 from the Nowcast API. `status` lets callers decide skip vs abort."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def request(path: str, params: dict | None = None, json_body: dict | None = None, max_retries: int = 5):
    """GET (or POST when json_body is given) with backoff on 429/5xx. Error bodies say what to change."""
    headers = {
        "Authorization": f"Bearer {_get_api_key()}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    method = "GET"
    if json_body is not None:
        method = "POST"
        headers["Content-Type"] = "application/json"
    url = path if path.startswith("http") else f"{BASE_URL}{path}"

    for attempt in range(max_retries):
        resp = requests.request(method, url, headers=headers, params=params, json=json_body, timeout=60)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code in RETRYABLE and attempt < max_retries - 1:
            wait = float(resp.headers.get("Retry-After", 2 ** attempt))
            log.warning("nowcast %s on %s, retrying in %ss", resp.status_code, path, wait)
            time.sleep(wait)
            continue
        raise NowcastHTTPError(resp.status_code, f"nowcast API error {resp.status_code} on {method} {url}: {resp.text[:1500]}")
    raise NowcastHTTPError(0, f"nowcast API: exhausted retries on {path}")


def get_spec() -> dict:
    return request(SPEC_PATH, {"area": "nowcast"})


def summarize_spec(spec: dict) -> str:
    lines = []
    for tag in spec.get("tags", []):
        lines.append(f"## TAG {tag.get('name')}\n{tag.get('description', '')}\n")
    lines.append("## OPERATIONS")
    for path, item in spec.get("paths", {}).items():
        for method, op in item.items():
            if method.lower() not in ("get", "post", "put", "patch", "delete"):
                continue
            params = [
                f"{p['name']}({p.get('in')}{',req' if p.get('required') else ''})"
                for p in op.get("parameters", [])
            ]
            lines.append(
                f"{method.upper():6} {path}\n"
                f"       id={op.get('operationId')}  {op.get('summary', '')}\n"
                f"       params: {', '.join(params) or '-'}"
            )
    return "\n".join(lines)


def list_assets(kind: str = "battery", q: str | None = None, mode: str = "model"):
    """Yield every {kind, id, name} asset, following nextCursor."""
    params = {"iso": "ERCOT", "kind": kind, "mode": mode}
    if q:
        params["q"] = q
    cursor = None
    while True:
        p = dict(params)
        if cursor:
            p["cursor"] = cursor
        payload = request(ASSETS_PATH, p)
        yield from payload.get("assets", [])
        cursor = payload.get("nextCursor")
        if not cursor:
            return


def get_nowcast(kind: str, asset_id: str, metric: str | None = None, hours: int | None = None, mode: str = "model") -> dict:
    """
    Latest SCED fields for one resource. Pass metric + hours (1-48) to also get
    five-minute history for that one metric (e.g. metric="soc_mwh" for a battery).
    """
    body = {"iso": "ERCOT", "asset": {"kind": kind, "id": asset_id}, "mode": mode}
    if metric:
        body["history"] = {"metric": metric, "hours": hours or 48}
    return request(NOWCAST_PATH, json_body=body)
