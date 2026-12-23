"""
Unit Tests for AWS Lambda Escrow Settlement Handler (API Gateway -> Lambda -> S3 + CloudWatch Logs).
"""

import hashlib
import hmac
import json
import logging
import os
import sys
import pytest
from unittest.mock import MagicMock

AWS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "aws"))
if AWS_DIR not in sys.path:
    sys.path.insert(0, AWS_DIR)

from lambda_escrow_handler import lambda_handler  # noqa: E402


@pytest.fixture(autouse=True)
def lambda_config(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "whsec_dev_auction_escrow_2026")
    monkeypatch.setenv("AUDIT_S3_BUCKET", "test-audit-bucket")


def _sign(body: str, secret: str = "whsec_dev_auction_escrow_2026") -> str:
    sig = hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"sha256={sig}"


def test_lambda_valid_settlement_archives_to_s3_and_logs_cloudwatch_json(caplog):
    mock_s3 = MagicMock()
    payload = {
        "event_id": "evt_lambda_100",
        "auction_id": "auc_shelby_gt500",
        "bidder_id": "user-42",
        "amount": 150000.0,
    }
    raw_body = json.dumps(payload)
    apigw_event = {
        "headers": {"X-Webhook-Signature": _sign(raw_body)},
        "body": raw_body,
    }

    with caplog.at_level(logging.INFO, logger="aws.lambda.escrow"):
        resp = lambda_handler(apigw_event, s3_client=mock_s3)

    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["status"] == "archived"
    assert body["s3_key"] == "settlements/auc_shelby_gt500/evt_lambda_100.json"

    mock_s3.put_object.assert_called_once()
    call_kwargs = mock_s3.put_object.call_args.kwargs
    assert call_kwargs["Key"] == "settlements/auc_shelby_gt500/evt_lambda_100.json"

    # Verify structured CloudWatch JSON log emitted
    assert len(caplog.records) >= 1
    log_json = json.loads(caplog.records[-1].message)
    assert log_json["service"] == "auction-escrow-lambda"
    assert log_json["event"] == "escrow_settlement_archived"
    assert log_json["auction_id"] == "auc_shelby_gt500"


def test_lambda_invalid_hmac_returns_401():
    mock_s3 = MagicMock()
    apigw_event = {
        "headers": {"X-Webhook-Signature": "sha256=bad_sig"},
        "body": json.dumps({"event_id": "e1", "auction_id": "a1", "bidder_id": "b1", "amount": 100}),
    }
    resp = lambda_handler(apigw_event, s3_client=mock_s3)
    assert resp["statusCode"] == 401
    mock_s3.put_object.assert_not_called()


def test_lambda_malformed_payload_returns_400():
    mock_s3 = MagicMock()
    raw_body = json.dumps({"event_id": "e1"})  # missing auction_id, bidder_id, amount
    apigw_event = {
        "headers": {"X-Webhook-Signature": _sign(raw_body)},
        "body": raw_body,
    }
    resp = lambda_handler(apigw_event, s3_client=mock_s3)
    assert resp["statusCode"] == 400
    mock_s3.put_object.assert_not_called()


def test_aws_template_declares_all_documented_services():
    template_path = os.path.join(AWS_DIR, "template.yaml")
    assert os.path.exists(template_path)
    with open(template_path, "r", encoding="utf-8") as f:
        content = f.read()
    for resource_type in [
        "AWS::Serverless::HttpApi",
        "AWS::Serverless::Function",
        "AWS::EC2::Instance",
        "AWS::S3::Bucket",
        "AWS::ECS::TaskDefinition",
        "AWS::ECR::Repository",
        "AWS::RDS::DBInstance",
        "AWS::Logs::LogGroup",
        "AWS::IAM::Role",
    ]:
        assert resource_type in content, f"Missing {resource_type} in aws/template.yaml"


def test_lambda_fails_closed_without_configuration(monkeypatch):
    monkeypatch.delenv("WEBHOOK_SECRET")
    assert lambda_handler({"body": "{}"}, s3_client=MagicMock())["statusCode"] == 503


@pytest.mark.parametrize("amount", ["NaN", "Infinity", -1, 0])
def test_rejects_invalid_amount(amount):
    body = json.dumps({"event_id": "e1", "auction_id": "a1", "bidder_id": "b1", "amount": amount})
    client = MagicMock()
    response = lambda_handler({"headers": {"X-Webhook-Signature": _sign(body)}, "body": body}, s3_client=client)
    assert response["statusCode"] == 400
    client.put_object.assert_not_called()


def test_rejects_unsafe_object_key():
    body = json.dumps({"event_id": "../other", "auction_id": "a1", "bidder_id": "b1", "amount": 10})
    client = MagicMock()
    response = lambda_handler({"headers": {"X-Webhook-Signature": _sign(body)}, "body": body}, s3_client=client)
    assert response["statusCode"] == 400
    client.put_object.assert_not_called()
