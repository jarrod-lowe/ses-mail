"""
SES Raw Email Link Lambda Function

Gives jmail a short-lived link to one raw email, so that jmail needs no permission
on the bucket. Answers GET /v1/emails/{id}/link, where the ID is the SES message ID.

Triggered by an API Gateway HTTP API, which has already checked the request's
signature. Any role in the account that is allowed to call APIs gets that far, so
this function lets in only the one role that it is told to.

The link opens the email for anyone who holds it. Never log it.
"""

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import boto3
from aws_lambda_powertools import Logger
from botocore.config import Config

# Configure structured JSON logging
logger = Logger(service="ses-mail-raw-email-link")

# Environment configuration
EMAIL_BUCKET = os.environ.get('EMAIL_BUCKET')

# If either is empty, everybody is refused
ALLOWED_ACCOUNT_ID = os.environ.get('ALLOWED_ACCOUNT_ID')
ALLOWED_ROLE_NAME = os.environ.get('ALLOWED_ROLE_NAME')

# Also in the IAM policy in raw-email.tf
KEY_PREFIX = 'emails/'

LINK_SECONDS = 600

# Also in docs/openapi/raw-email.yaml
MESSAGE_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')

# How AWS names a caller that uses a role. The role's path is never in it.
ASSUMED_ROLE = re.compile(
    r'arn:[a-z0-9-]+:sts::(?P<account>[0-9]{12}):assumed-role/(?P<role>[\w+=,.@-]+)/[\w+=,.@-]+', re.ASCII
)

S3_CONFIG = Config(
    signature_version='s3v4',
    # Without this, links go to S3's global address and not the bucket's Region
    s3={'addressing_style': 'virtual'},
    # Give up in time to answer before the Lambda's own timeout of 10 seconds
    connect_timeout=2,
    read_timeout=2,
    retries={'mode': 'standard', 'total_max_attempts': 2},
)

# Initialize AWS clients
s3 = boto3.client('s3', config=S3_CONFIG)

from aws_xray_sdk.core import patch_all
patch_all()


def lambda_handler(event, context):
    """
    Lambda handler for giving a link to one raw email.

    Args:
        event: API Gateway HTTP API request, payload format 2.0
        context: Lambda context object

    Returns:
        dict: API Gateway response. docs/openapi/raw-email.yaml describes each one
    """
    # First, so that anyone else learns nothing, not even whether an email exists
    caller = ASSUMED_ROLE.fullmatch(caller_arn(event))
    if not is_allowed(caller):
        logger.warning("Refused a caller", extra={
            "outcome": "forbidden",
            "callerRole": caller['role'] if caller else None
        })
        return error(403, 'forbidden', "This role may not ask for raw emails.")

    message_id = (event.get('pathParameters') or {}).get('id')
    if not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
        # The ID could be anything, so leave it out
        logger.warning("Refused a malformed message ID", extra={"outcome": "invalidId"})
        return error(400, 'invalidId', "This is not an SES message ID.")

    try:
        key = f"{KEY_PREFIX}{message_id}"
        if not email_exists(key):
            logger.warning("No such email", extra={"messageId": message_id, "outcome": "notFound"})
            return error(404, 'notFound', "There is no raw email with this ID.")
        link = make_link(key)
    except Exception:
        # Not only passing faults: S3 refusing this Lambda is our mistake, and must not
        # look as if the email were missing, as jmail would then stop asking for it
        logger.exception("Error making a link", extra={"messageId": message_id, "outcome": "unavailable"})
        return error(503, 'unavailable', "The raw email can't be reached now. Try again later.")

    logger.info("Gave a link", extra={"messageId": message_id, "outcome": "linked"})
    return answer(200, link)


def caller_arn(event: Dict[str, Any]) -> str:
    """Return the ARN of the caller that API Gateway verified, or an empty string."""
    value: Any = event
    for name in ('requestContext', 'authorizer', 'iam', 'userArn'):
        value = (value or {}).get(name)
    return value if isinstance(value, str) else ''


def is_allowed(caller: Optional[re.Match]) -> bool:
    """Return whether this is the one role in this account that may ask."""
    return bool(
        caller and ALLOWED_ACCOUNT_ID and ALLOWED_ROLE_NAME
        and caller['account'] == ALLOWED_ACCOUNT_ID
        and caller['role'] == ALLOWED_ROLE_NAME
    )


def email_exists(key: str) -> bool:
    """
    Return whether the bucket holds this key.

    HeadObject can't tell: without permission to list, it answers 403 for a missing
    key, and that permission can't be limited to a prefix for HeadObject.
    """
    # The key itself sorts before any longer key that starts with it, so one is enough
    found = s3.list_objects_v2(Bucket=EMAIL_BUCKET, Prefix=key, MaxKeys=1)
    return any(item['Key'] == key for item in found.get('Contents', []))


def make_link(key: str) -> Dict[str, str]:
    """
    Return a link that reads this one object, and when it stops working.

    Args:
        key: S3 key of the raw email

    Returns:
        dict: The url, and expiresAt in UTC
    """
    # Taken before signing, so that it is never later than the link's real end
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=LINK_SECONDS)

    # A link also stops working when the credentials that signed it do. This is where
    # boto3 reads their end from. If it isn't set, their end is not known.
    credentials_end = os.environ.get('AWS_CREDENTIAL_EXPIRATION')
    if credentials_end:
        expires_at = min(expires_at, datetime.fromisoformat(credentials_end))

    url = s3.generate_presigned_url(
        'get_object', Params={'Bucket': EMAIL_BUCKET, 'Key': key}, ExpiresIn=LINK_SECONDS
    )
    return {'url': url, 'expiresAt': f"{expires_at.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"}


def error(status: int, code: str, message: str) -> Dict[str, Any]:
    """Return an API Gateway response for a request that got no link."""
    return answer(status, {'error': {'code': code, 'message': message}})


def answer(status: int, body: Dict[str, Any]) -> Dict[str, Any]:
    """Return an API Gateway response. No cache may keep it, as it can hold a link."""
    return {
        'statusCode': status,
        'headers': {'Content-Type': 'application/json', 'Cache-Control': 'no-store'},
        'body': json.dumps(body)
    }
