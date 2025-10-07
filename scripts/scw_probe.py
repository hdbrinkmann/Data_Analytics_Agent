#!/usr/bin/env python3
"""
Scaleway Chat API probe (no external deps beyond httpx)

What it does
- Reads credentials and IDs from environment:
  - SCW_API_KEY or SCW_SECRET_KEY or SCW_ACCESS_KEY (token)
  - SCW_BASE_URL or SCW_ENDPOINT (default https://api.scaleway.ai)
  - SCW_DEFAULT_PROJECT_ID (optional)
  - SCW_DEFAULT_ORGANIZATION_ID (optional)
- Tries multiple endpoint forms and header combinations:
  1) https://api.scaleway.ai/v1/chat/completions
  2) https://api.scaleway.ai/<PROJECT_ID>/v1/chat/completions  (if project id present)
- Sends Authorization: Bearer <token> as documented, and also tries optional scoping headers.
- Tests two common models: gpt-oss-120b and mistral-small-3.2-24b-instruct-2506
- Prints a concise matrix of attempts with status and first 200 chars of body.

Usage
  source .venv/bin/activate
  python scripts/scw_probe.py

Optional env overrides
  SCW_API_KEY / SCW_SECRET_KEY / SCW_ACCESS_KEY
  SCW_BASE_URL (or SCW_ENDPOINT)  e.g. https://api.scaleway.ai
  SCW_DEFAULT_PROJECT_ID
  SCW_DEFAULT_ORGANIZATION_ID
"""

import os
import json
import sys
from typing import Dict, Any, List
# import httpx


def get_env(name: str, default: str | None = None) -> str | None:
    v = os.getenv(name, default)
    return v if v and str(v).strip() != "" else None


def mask(s: str | None) -> str:
    if not s:
        return ""
    s = str(s)
    if len(s) <= 6:
        return "***"
    return s[:3] + "***" + s[-3:]


def build_headers(token: str, project_id: str | None, org_id: str | None, variant: int) -> Dict[str, str]:
    # Variant 0: Strict doc (Authorization only)
    # Variant 1: Authorization + X-Project-Id
    # Variant 2: Authorization + X-Organization-Id
    # Variant 3: Authorization + X-Auth-Token
    # Variant 4: Authorization + X-API-Key
    # Variant 5: Authorization + X-Project-Id + X-Organization-Id
    # Variant 6: Authorization + X-Auth-Token + X-API-Key (+ IDs if present)
    base = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if variant == 0:
        return base
    if variant == 1:
        if project_id:
            base["X-Project-Id"] = project_id
        return base
    if variant == 2:
        if org_id:
            base["X-Organization-Id"] = org_id
        return base
    if variant == 3:
        base["X-Auth-Token"] = token
        return base
    if variant == 4:
        base["X-API-Key"] = token
        return base
    if variant == 5:
        if project_id:
            base["X-Project-Id"] = project_id
        if org_id:
            base["X-Organization-Id"] = org_id
        return base
    if variant == 6:
        base["X-Auth-Token"] = token
        base["X-API-Key"] = token
        if project_id:
            base["X-Project-Id"] = project_id
        if org_id:
            base["X-Organization-Id"] = org_id
        return base
    return base


def main() -> int:
    token = (
        get_env("SCW_API_KEY")
        or get_env("SCW_SECRET_KEY")
        or get_env("SCW_ACCESS_KEY")
    )
    base = get_env("SCW_ENDPOINT") or get_env("SCW_BASE_URL") or "https://api.scaleway.ai"
    base = base.rstrip("/")
    # Root without trailing /v1 (if present)
    root = base[:-3] if base.endswith("/v1") else base
    project_id = get_env("SCW_DEFAULT_PROJECT_ID")
    org_id = get_env("SCW_DEFAULT_ORGANIZATION_ID")

    print("Scaleway Chat API Probe")
    print(f"- Base URL         : {base}")
    print(f"- Project ID       : {project_id or 'None'}")
    print(f"- Org ID           : {org_id or 'None'}")
    print(f"- Token present    : {bool(token)} ({mask(token)})")
    print()

    if not token:
        print("ERROR: No token found in env (set SCW_API_KEY or SCW_SECRET_KEY or SCW_ACCESS_KEY)")
        return 2

    # Build endpoints avoiding double /v1
    endpoints: List[str] = []
    if base.endswith("/v1"):
        endpoints.append(f"{base}/chat/completions")  # e.g. https://api.scaleway.ai/v1/chat/completions
        if project_id:
            endpoints.append(f"{root}/{project_id}/v1/chat/completions")  # e.g. https://api.scaleway.ai/<proj>/v1/chat/completions
    else:
        endpoints.append(f"{base}/v1/chat/completions")  # e.g. https://api.scaleway.ai/v1/chat/completions
        if project_id:
            endpoints.append(f"{base}/{project_id}/v1/chat/completions")

    models = ["gpt-oss-120b", "mistral-small-3.2-24b-instruct-2506"]
    headers_variants = list(range(0, 7))  # 0..6 (see build_headers)

    payload_template = {
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "ping"},
        ],
        "max_tokens": 8,
        "temperature": 0.0,
    }

    results: List[Dict[str, Any]] = []
    with httpx.Client(timeout=10) as client:
        for url in endpoints:
            for model in models:
                payload = payload_template | {"model": model}
                for hv in headers_variants:
                    headers = build_headers(token, project_id, org_id, hv)
                    try:
                        r = client.post(url, json=payload, headers=headers)
                        body = r.text or ""
                        ok = r.status_code >= 200 and r.status_code < 300
                        entry = {
                            "endpoint": url,
                            "model": model,
                            "headers": list(headers.keys()),
                            "status": r.status_code,
                            "ok": ok,
                            "body": body[:200],
                        }
                    except Exception as e:
                        entry = {
                            "endpoint": url,
                            "model": model,
                            "headers": list(headers.keys()),
                            "error": str(e),
                        }
                    results.append(entry)

    # Print concise table
    print("Attempt results (first matching 2xx is typically sufficient):")
    for rec in results:
        hdrs = ",".join(rec.get("headers", []))
        if "status" in rec:
            print(f"- {rec['endpoint']} | {rec['model']} | [{hdrs}] -> {rec['status']} | {rec.get('body','')}")
        else:
            print(f"- {rec['endpoint']} | {rec['model']} | [{hdrs}] -> EXC {rec.get('error')}")

    # Final hint
    any_success = any(bool(rec.get("ok")) for rec in results)
    print()
    if any_success:
        print("SUCCESS: At least one combination returned 2xx. Use that endpoint/header combo in the app.")
        return 0
    else:
        print("FAILED: No combination returned 2xx. This usually means the token lacks Generative AI permissions or the endpoint requires project scoping different from provided IDs.")
        print("Tips:")
        print("- Verify the key is the same one used in the working app and has Generative AI permissions.")
        print("- If your working app uses a project-scoped base URL, ensure SCW_DEFAULT_PROJECT_ID is set, or use that base explicitly.")
        print("- Try both models; some accounts only allow a subset.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
