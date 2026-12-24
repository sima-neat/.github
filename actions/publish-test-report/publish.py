"""Publish a static HTML report once, committing the summary after all files."""

import json
import mimetypes
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

SUMMARY_LIMIT = 65536


class ReportError(ValueError):
    """A problem described in our own words, which are safe to print in a public log."""


def structured_metadata(file, env):
    schema = env.get("REPORT_SCHEMA")
    if not schema or not file.is_file():
        return {}
    try:
        report = json.loads(file.read_bytes())
    except (ValueError, UnicodeError):
        return {}
    if not isinstance(report, dict) or report.get("schema") != schema:
        return {}
    try:
        completed = int(report["generated"])
        counts = report["summary"]
        passed, total = counts["passed"], counts["total"]
        if (
            type(passed) is not int
            or type(total) is not int
            or not 0 <= passed <= total
        ):
            raise ValueError
        failed = [
            t["test_id"] for t in report["tests"] if t["outcome"] in ("failed", "error")
        ]
        meta = report.get("meta") or {}
        if (
            not isinstance(meta, dict)
            or not isinstance(report["run_id"], str)
            or not all(isinstance(t, str) for t in failed)
        ):
            raise ValueError
    except (KeyError, ValueError, TypeError, OverflowError) as exc:
        raise ReportError("Invalid structured report metadata") from exc
    age_limit = env.get("REPORT_MAX_AGE_DAYS", "0")
    if not re.fullmatch("[0-9]{1,5}", age_limit):
        raise ReportError("max-age-days must be a whole number of days")
    days = int(age_limit)
    if (days and completed <= time.time() - days * 86400) or (
        completed > time.time() + 60
    ):
        raise ReportError("Report is expired or dated in the future")
    result = {
        "format": env.get("REPORT_FORMAT", "structured"),
        "run_id": report["run_id"],
        "completed": completed,
        "passed": passed,
        "total": total,
        "failed": failed,
    }
    # Only a clean exit proves that every test ran. An interrupted run has no exit
    # status, so it gets no result instead of a pass.
    exitstatus = meta.get("exitstatus")
    if failed or counts.get("failed") or counts.get("error") or exitstatus:
        result["status"] = "failed"
    elif type(exitstatus) is int and total:
        result["status"] = "passed"
    for field in ("target", "proto", "config", "container"):
        if isinstance(meta.get(field), str):
            result[field] = meta[field]
    return result


def metadata(env):
    repo = env["GITHUB_REPOSITORY"]
    workflow = re.sub("[^a-z0-9]+", "-", env["GITHUB_WORKFLOW"].lower()).strip("-")
    attempt = env["GITHUB_RUN_NUMBER"] + "-" + env["GITHUB_RUN_ATTEMPT"]
    path = f"{repo}/{workflow}/{attempt}"
    if not re.fullmatch(
        r"[\w-]+/[\w.-]+/[a-z0-9-]{1,128}/[0-9]+-[0-9]+", path, re.ASCII
    ):
        raise ReportError("Invalid GitHub report path")
    result = {
        "format": "html",
        "run_id": env.get("GITHUB_RUN_ID", ""),
        "workflow": env["GITHUB_WORKFLOW"],
        "completed": int(time.time()),
        "layout": "files-v1",
        "branch": env.get("GITHUB_HEAD_REF") or env.get("GITHUB_REF_NAME", ""),
        "commit": env.get("GITHUB_SHA", ""),
        "source": f"https://github.com/{repo}/actions/runs/{env['GITHUB_RUN_ID']}"
        if env.get("GITHUB_RUN_ID")
        else "",
    }
    return path, result


def summary_json(result):
    """Encode the discovery record, listing as many failed tests as fit."""
    room = SUMMARY_LIMIT - len(json.dumps(result))
    if room < 0 and result.get("failed"):
        failed = result["failed"]
        result = {**result, "failed": [], "failed_omitted": len(failed)}
        room = SUMMARY_LIMIT - len(json.dumps(result))
        for test in failed:
            room -= len(json.dumps(test)) + 2
            if room < 0:
                break
            result["failed"].append(test)
        result["failed_omitted"] -= len(result["failed"])
    encoded = json.dumps(result).encode()
    if len(encoded) > SUMMARY_LIMIT:
        raise ReportError("Report summary exceeds 64 KiB")
    return encoded


def content_type(name):
    kind, encoding = mimetypes.guess_type(name)
    return "application/octet-stream" if encoding or not kind else kind


def explain(exc):
    """Say what went wrong without printing the destination, which may be private."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str(response.get("Error", {}).get("Code", ""))
        if code in ("PreconditionFailed", "412"):
            return "A file already exists for this workflow attempt. Publish once per attempt, or rerun the job."
        if not re.fullmatch("[A-Za-z0-9]{1,64}", code):
            code = "unknown error"
        return f"S3 refused the upload: {code}"
    if isinstance(exc, ReportError):
        return str(exc)
    if isinstance(exc, OSError):
        return f"Could not read the report: {exc.strerror or type(exc).__name__}"
    return f"Could not upload the report: {type(exc).__name__}"


def publish(root, env, put):
    if root.is_symlink() or not (root.is_dir() or root.is_file()):
        raise ReportError("Expected a report directory or standalone HTML file")
    standalone = root.is_file()
    if standalone:
        files = [root]
        root = root.parent
    else:
        files = sorted(root.rglob("*"))
    if any(p.name == ".git" for p in files):
        raise ReportError("Use a dedicated report directory")
    if any(p.is_symlink() or not (p.is_dir() or p.is_file()) for p in files):
        raise ReportError("Only regular files and directories are allowed")
    pages = [
        p.name
        for p in files
        if p.is_file() and p.parent == root and p.suffix.lower() in (".html", ".htm")
    ]
    if "index.html" in pages:
        entry = "index.html"
    elif len(pages) == 1:
        entry = pages[0]
    else:
        raise ReportError("Provide index.html or exactly one top-level HTML file")
    path, result = metadata(env)
    result["entry"] = entry
    if not standalone:
        result.update(structured_metadata(root / "run.json", env))
    summary = summary_json(result)
    base = env["REPORT_BASE_URL"].rstrip("/")
    url = urlsplit(base)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not re.fullmatch(r"https://[A-Za-z0-9.:/_~-]+", base)
    ):
        raise ReportError(
            "Expected an HTTPS report URL without credentials, query or fragment"
        )
    namespace = env["REPORT_PREFIX"].strip("/")
    if any(
        not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", part)
        for part in namespace.split("/")
    ):
        raise ReportError("Invalid destination prefix")
    prefix = f"{namespace}/{path}/"

    def upload(file):
        put(prefix + "files/" + file.relative_to(root).as_posix(), file)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(upload, (p for p in files if p.is_file())))
    put(prefix + "summary.json", summary)
    return f"{base}/{path}/"


if __name__ == "__main__":
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    s3 = boto3.client("s3", region_name=os.environ["AWS_REGION"])

    def put_object(key, body):
        params = {
            "Bucket": os.environ["REPORT_BUCKET"],
            "Key": key,
            "ExpectedBucketOwner": os.environ["REPORT_OWNER"],
            "IfNoneMatch": "*",
            "ContentType": content_type(key),
        }
        if isinstance(body, bytes):
            s3.put_object(**params, Body=body)
        else:
            with body.open("rb") as stream:
                s3.put_object(**params, Body=stream)

    try:
        url = publish(Path(os.environ["REPORT_PATH"]), os.environ, put_object)
    except (ValueError, OSError, BotoCoreError, ClientError) as exc:
        print(f"::error title=Report not published::{explain(exc)}")
        sys.exit(1)
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"url={url}", file=output)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            print(f"[Open test report]({url})", file=summary)
