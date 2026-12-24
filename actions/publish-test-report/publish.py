"""Publish a static HTML report once, committing the summary after all files."""

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit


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
        raise ValueError("Invalid structured report metadata") from exc
    days = int(env.get("REPORT_MAX_AGE_DAYS", "0"))
    if (
        days < 0
        or (days and completed <= time.time() - days * 86400)
        or completed > time.time() + 60
    ):
        raise ValueError("Report is expired or dated in the future")
    result = {
        "format": env.get("REPORT_FORMAT", "structured"),
        "run_id": report["run_id"],
        "completed": completed,
        "passed": passed,
        "total": total,
        "failed": failed,
        "status": "failed"
        if failed
        or counts.get("failed")
        or counts.get("error")
        or meta.get("exitstatus")
        else "passed",
    }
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
        raise ValueError("Invalid GitHub report path")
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


def publish(root, env, put):
    if root.is_symlink() or not (root.is_dir() or root.is_file()):
        raise ValueError("Expected a report directory or standalone HTML file")
    standalone = root.is_file()
    if standalone:
        files = [root]
        root = root.parent
    else:
        files = sorted(root.rglob("*"))
    if any(p.name == ".git" for p in files):
        raise ValueError("Use a dedicated report directory")
    if any(p.is_symlink() or not (p.is_dir() or p.is_file()) for p in files):
        raise ValueError("Only regular files and directories are allowed")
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
        raise ValueError("Provide index.html or exactly one top-level HTML file")
    path, result = metadata(env)
    result["entry"] = entry
    if not standalone:
        result.update(structured_metadata(root / "run.json", env))
    if len(json.dumps(result)) > 65536:
        raise ValueError("Report summary exceeds 64 KiB")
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
        raise ValueError(
            "Expected an HTTPS report URL without credentials, query or fragment"
        )
    namespace = env["REPORT_PREFIX"].strip("/")
    if any(
        not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", part)
        for part in namespace.split("/")
    ):
        raise ValueError("Invalid destination prefix")
    prefix = f"{namespace}/{path}/"

    def upload(file):
        put(prefix + "files/" + file.relative_to(root).as_posix(), file)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(upload, (p for p in files if p.is_file())))
    put(prefix + "summary.json", json.dumps(result).encode())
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
        }
        if isinstance(body, bytes):
            s3.put_object(**params, Body=body)
        else:
            with body.open("rb") as stream:
                s3.put_object(**params, Body=stream)

    try:
        url = publish(Path(os.environ["REPORT_PATH"]), os.environ, put_object)
    except (ValueError, OSError, BotoCoreError, ClientError):
        sys.exit(
            "Report publication failed. Check the report, destination and write permissions."
        )
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"url={url}", file=output)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            print(f"[Open test report]({url})", file=summary)
