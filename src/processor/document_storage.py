"""
Keeps the files of an accepted guide in the private Fordist bucket, next to the invoices,
so nobody has to get them back from the SUNAT portal.
"""
import logging
import os

import boto3
import requests

logger = logging.getLogger(__name__)

_FILES = (
    ("pdf", ".pdf", "application/pdf"),
    ("xml", ".zip", "application/zip"),  # apisunat gives the XML zipped
    ("cdr", "-cdr.zip", "application/zip"),
)


def store_guia(file_name: str, urls: dict) -> bool:
    """file_name: {ruc}-09-{number}. Never raises: the guide is already accepted."""
    bucket = os.environ.get("DOCUMENTS_BUCKET")
    if not bucket:
        return False
    ruc, doc_type, _ = file_name.split("-", 2)
    s3 = boto3.client("s3", region_name="us-west-2")
    is_complete = True
    for name, suffix, content_type in _FILES:
        try:
            resp = requests.get(urls[name], timeout=15)
            resp.raise_for_status()
            if name == "pdf" and not resp.content.startswith(b"%PDF"):
                raise ValueError("not a PDF")
            s3.put_object(Bucket=bucket, Key=f"{ruc}/{doc_type}/{file_name}{suffix}",
                          Body=resp.content, ContentType=content_type)
        except Exception as e:
            logger.error(f"Could not store the {name} of {file_name}: {type(e).__name__}")
            is_complete = False
    return is_complete
