"""Shared helpers for Lambda handlers."""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

METRICS_NAMESPACE = "GridShift"
STARTED_BY_PREFIX = "gridshift-"


def utcnow() -> datetime:
    return datetime.now(UTC)


def home_region() -> str:
    return os.environ["HOME_REGION"]


def worker_regions() -> list[str]:
    return [r for r in os.environ["WORKER_REGIONS"].split(",") if r]


@cache
def _dynamodb():
    return boto3.resource("dynamodb")


def jobs_table():
    return _dynamodb().Table(os.environ["JOBS_TABLE"])


def forecasts_table():
    return _dynamodb().Table(os.environ["FORECASTS_TABLE"])


def to_dynamo(value):
    """Convert floats (which DynamoDB rejects) to Decimal, recursively."""
    return json.loads(json.dumps(value), parse_float=Decimal)


def from_dynamo(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: from_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_dynamo(v) for v in value]
    return value


def load_job(job_id: str) -> dict:
    item = jobs_table().get_item(Key={"job_id": job_id}).get("Item")
    if item is None:
        raise KeyError(f"job {job_id} not found")
    return from_dynamo(item)


def stop_abandoned_task(job: dict) -> None:
    """Stop the job's last ECS task if the workflow gave up on it while it was still running.

    A task token that was never claimed means no completion event arrived, i.e. the attempt
    timed out. Step Functions doesn't stop the task itself, so it would keep running and billing.
    """
    task_arn = job.get("task_arn")
    if not task_arn or not job.get("task_token"):
        return
    region, cluster = task_arn.split(":")[3], task_arn.split("/")[1]
    try:
        boto3.client("ecs", region_name=region).stop_task(
            cluster=cluster, task=task_arn, reason="GridShift: attempt timed out"
        )
        logger.warning("stopped abandoned task %s", task_arn)
    except ClientError as exc:
        # Best effort: the task may have just stopped, and this must not block the retry.
        logger.warning("could not stop task %s: %s", task_arn, exc)


def http_response(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body, default=str),
    }


def emit_metrics(dimensions: dict[str, str], **metrics: float) -> None:
    """Write CloudWatch metrics using the Embedded Metric Format (no API calls needed)."""
    print(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {
                            "Namespace": METRICS_NAMESPACE,
                            "Dimensions": [list(dimensions)],
                            "Metrics": [{"Name": name} for name in metrics],
                        }
                    ],
                },
                **dimensions,
                **metrics,
            }
        )
    )
