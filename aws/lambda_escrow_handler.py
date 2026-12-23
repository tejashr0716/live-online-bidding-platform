"""
AWS Lambda Escrow Settlement Handler (API Gateway Proxy Event).
Verifies HMAC-SHA256 webhook signatures, archives audit records to S3,
and emits structured JSON logs compatible with AWS CloudWatch Logs.
"""

import hashlib
import hmac
import json
import logging
import math
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

try:
    import boto3
except ImportError:  # pragma: no cover
    boto3 = None

logger = logging.getLogger("aws.lambda.escrow")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
logger.setLevel(logging.INFO)


def _log_cloudwatch(level: str, event_name: str, **fields: Any) -> str:
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "service": "auction-escrow-lambda",
        "event": event_name,
        **fields,
    }
    serialized = json.dumps(payload, separators=(",", ":"))
    if level == "ERROR":
        logger.error(serialized)
    elif level == "WARNING":
        logger.warning(serialized)
    else:
        logger.info(serialized)
    return serialized


def _verify_hmac(raw_body: str, signature_header: Optional[str], secret: str) -> bool:
    if not signature_header:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body.encode("utf-8"), hashlib.sha256).hexdigest()
    provided = signature_header.removeprefix("sha256=").strip()
    return hmac.compare_digest(expected, provided)


def _get_header(headers: Optional[Dict[str, str]], target: str) -> Optional[str]:
    if not headers:
        return None
    target_lower = target.lower()
    for key, value in headers.items():
        if key.lower() == target_lower:
            return value
    return None


def lambda_handler(
    event: Dict[str, Any],
    context: Any = None,
    s3_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """AWS Lambda entrypoint for API Gateway HTTP/REST proxy events."""
    secret = os.getenv("WEBHOOK_SECRET")
    bucket = os.getenv("AUDIT_S3_BUCKET")
    if not secret or not bucket:
        _log_cloudwatch("ERROR", "escrow_configuration_missing")
        return {"statusCode": 503, "body": json.dumps({"error": "Service unavailable"})}

    raw_body = event.get("body") or ""
    if not isinstance(raw_body, str):
        raw_body = json.dumps(raw_body)

    sig = _get_header(event.get("headers"), "X-Webhook-Signature")
    if not _verify_hmac(raw_body, sig, secret):
        _log_cloudwatch("WARNING", "escrow_webhook_rejected", reason="invalid_hmac_signature")
        return {
            "statusCode": 401,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"error": "Invalid HMAC-SHA256 webhook signature"}),
        }

    try:
        payload = json.loads(raw_body)
        event_id = str(payload["event_id"])
        auction_id = str(payload["auction_id"])
        bidder_id = str(payload["bidder_id"])
        amount = float(payload["amount"])
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError("amount must be finite and positive")
        if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
                   for value in (event_id, auction_id, bidder_id)):
            raise ValueError("invalid identifier")
    except Exception as exc:
        _log_cloudwatch("ERROR", "escrow_webhook_malformed", detail=str(exc))
        return {
            "statusCode": 400,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"error": f"Malformed payload: {exc}"}),
        }

    client = s3_client or (boto3.client("s3") if boto3 is not None else None)
    if client is None:
        raise RuntimeError("boto3 S3 client is unavailable")

    s3_key = f"settlements/{auction_id}/{event_id}.json"
    archive_record = {
        "event_id": event_id,
        "auction_id": auction_id,
        "bidder_id": bidder_id,
        "amount": amount,
        "archived_at": datetime.now(timezone.utc).isoformat(),
    }
    client.put_object(
        Bucket=bucket,
        Key=s3_key,
        Body=json.dumps(archive_record).encode("utf-8"),
        ContentType="application/json",
    )

    _log_cloudwatch(
        "INFO",
        "escrow_settlement_archived",
        event_id=event_id,
        auction_id=auction_id,
        s3_bucket=bucket,
        s3_key=s3_key,
        amount=amount,
    )

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({
            "status": "archived",
            "s3_bucket": bucket,
            "s3_key": s3_key,
            "event_id": event_id,
        }),
    }
