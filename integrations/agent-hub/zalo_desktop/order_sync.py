"""Read legacy policy, and save the Hub's evidence on the existing NAS share."""

import base64
import json
import time
from pathlib import Path

import httpx

from hub.evidence_document import erp_evidence_png, save_document
from hub.order_policy import sanitize


def synchronize(reader):
    path = reader.cfg.get("order_policy_file")
    if not path or time.monotonic() - getattr(reader, "last_order_sync", 0) < 30:
        return
    reader.last_order_sync = time.monotonic()
    # No credentials or unrelated legacy settings leave the Windows host.
    raw_config = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    policy = sanitize(raw_config)
    if reader.cfg['account']=='zalo-personal-1' and 'erp_customer_mappings' in raw_config:
        policy['erp_customer_mappings']=raw_config['erp_customer_mappings']
    if not reader.cfg.get("order_policy"):
        reader.cfg["order_policy"] = policy
    scope_cache = getattr(reader, "home", None)
    scope_file = Path(scope_cache) / "order-scope.json" if scope_cache else None
    if not reader.cfg.get("order_intake") and scope_file and scope_file.is_file():
        try:
            cached = json.loads(scope_file.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and "enabled_after" in cached:
                reader.cfg["order_intake"] = cached
        except (OSError, ValueError):
            pass

    prefix = f"/adapters/{reader.cfg['account']}"
    response = reader.http.post(prefix + "/order-policy", json=policy)
    response.raise_for_status()
    reader.cfg["order_policy"] = policy
    scope = response.json()["scope"]
    reader.cfg["order_intake"] = scope
    if scope_file:
        try:
            tmp = scope_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(scope, ensure_ascii=False), encoding="utf-8")
            tmp.replace(scope_file)
        except OSError:
            pass
    from .slip_sync import synchronize as sync_slips
    sync_slips(reader)
    response = reader.http.get(prefix + "/order-evidence")
    response.raise_for_status()
    job = response.json().get("job")
    if not job:
        return
    try:
        from .order_screenshot import prepare
        messages, prepared = prepare(job['messages'],job['id'],reader.cfg['archive']['root'],Path(__file__).resolve().parents[2]/'state')
        result = save_document(messages, job["reference"], reader.cfg["archive"]["root"], prepared=prepared)
        image = erp_evidence_png(result)
        payload = {**result, "image_base64": base64.b64encode(image).decode()}
    except Exception as exc:
        reader.http.post(
            prefix + "/order-evidence/" + job["id"], json={"error": type(exc).__name__}
        ).raise_for_status()
        raise
    post_url = prefix + "/order-evidence/" + job["id"]
    for attempt in range(2):
        try:
            reader.http.post(
                post_url,
                json=payload,
                headers={"Connection": "close"},
                timeout=60,
            ).raise_for_status()
            return
        except httpx.TransportError:
            if attempt == 0:
                continue
            raise
        except Exception as exc:
            err = "EvidenceRejected422" if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 422 else type(exc).__name__
            reader.http.post(
                post_url, json={"error": err}, headers={"Connection": "close"}
            ).raise_for_status()
            raise
