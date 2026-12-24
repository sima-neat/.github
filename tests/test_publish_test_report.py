import json
import runpy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
publisher = runpy.run_path(str(ROOT / "actions/publish-test-report/publish.py"))


class TestReports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.env = {
            "GITHUB_REPOSITORY": "org/repo",
            "GITHUB_WORKFLOW": "Example Suite",
            "GITHUB_RUN_NUMBER": "42",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_RUN_ID": "123",
            "REPORT_PREFIX": "results",
            "REPORT_BASE_URL": "https://example.invalid/reports/",
            "REPORT_SCHEMA": "example/1",
            "REPORT_MAX_AGE_DAYS": "7",
        }
        report = {
            "schema": "example/1",
            "generated": time.time(),
            "run_id": "example",
            "tests": [{"test_id": "map", "outcome": "failed"}],
            "summary": {"passed": 0, "total": 1},
            "meta": {
                "exitstatus": 1,
                "target": "browser",
                "config": "sample.yaml",
                "private": "omit",
            },
        }
        (self.directory / "run.json").write_text(json.dumps(report))
        (self.directory / "index.html").write_text("report")
        (self.directory / "logs").mkdir()
        (self.directory / "logs/test.log").write_text("example")
        self.storage = {}
        self.path = "org/repo/example-suite/42-1"
        self.prefix = "results/" + self.path + "/"

    def put(self, key, body):
        self.storage[key] = body if isinstance(body, bytes) else body.read_bytes()

    def test_publish_failed_result_and_retry(self):
        url = publisher["publish"](self.directory, self.env, self.put)
        self.assertTrue(url.endswith("/reports/" + self.path + "/"))
        self.assertEqual(list(self.storage)[-1], self.prefix + "summary.json")
        self.assertEqual(
            json.loads(self.storage[self.prefix + "summary.json"])["failed"], ["map"]
        )
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        self.assertTrue(
            publisher["publish"](self.directory, self.env, self.put).endswith("/42-2/")
        )

        marker = json.loads(self.storage[self.prefix + "summary.json"])
        self.assertEqual(marker["target"], "browser")
        self.assertEqual(marker["config"], "sample.yaml")
        self.assertNotIn("private", marker)

    def test_generic_directory_preserves_generator_files(self):
        (self.directory / "index.html").rename(self.directory / "results.htm")
        (self.directory / "summary.json").write_text("generator-owned")
        for content in [None, '{"schema":"other"}', "not json"]:
            path = self.directory / "run.json"
            if content is None:
                path.unlink()
            else:
                path.write_text(content)
            self.storage.clear()
            publisher["publish"](self.directory, self.env, self.put)
            record = json.loads(self.storage[self.prefix + "summary.json"])
            self.assertEqual(record["format"], "html")
            self.assertEqual(record["entry"], "results.htm")
            self.assertEqual(record["run_id"], "123")
            self.assertNotIn("status", record)
            self.assertEqual(
                self.storage[self.prefix + "files/summary.json"], b"generator-owned"
            )
            self.assertEqual(
                self.storage[self.prefix + "files/logs/test.log"], b"example"
            )

    def test_standalone_upload_does_not_include_neighbors(self):
        single = self.directory / "report.html"
        single.write_text("standalone")
        publisher["publish"](single, self.env, self.put)
        self.assertEqual(
            set(self.storage),
            {self.prefix + "summary.json", self.prefix + "files/report.html"},
        )

    def test_ambiguous_missing_and_expired_reports_are_rejected(self):
        (self.directory / "index.html").unlink()
        with self.assertRaises(ValueError):
            publisher["publish"](self.directory, self.env, self.put)
        for name in ["a.html", "b.html"]:
            (self.directory / name).write_text("report")
        with self.assertRaises(ValueError):
            publisher["publish"](self.directory, self.env, self.put)
        (self.directory / "a.html").rename(self.directory / "index.html")
        with (
            patch("time.time", return_value=time.time() + 8 * 86400),
            self.assertRaisesRegex(ValueError, "expired"),
        ):
            publisher["publish"](self.directory, self.env, self.put)
        self.assertFalse(self.storage)

    def test_failed_upload_and_symlinks_do_not_publish(self):
        def broken(key, body):
            if key.endswith(".log"):
                raise OSError("interrupted")
            self.put(key, body)

        with self.assertRaises(OSError):
            publisher["publish"](self.directory, self.env, broken)
        self.assertNotIn(self.prefix + "summary.json", self.storage)
        (self.directory / "link").symlink_to(self.directory / "index.html")
        with self.assertRaises(ValueError):
            publisher["publish"](self.directory, self.env, self.put)

    def test_metadata_is_opt_in(self):
        self.env.pop("REPORT_SCHEMA")
        publisher["publish"](self.directory, self.env, self.put)
        record = json.loads(self.storage[self.prefix + "summary.json"])
        self.assertEqual(record["format"], "html")
        self.assertNotIn("status", record)

    def test_invalid_destination_fails_before_upload(self):
        for key, value in [
            ("REPORT_PREFIX", "/"),
            ("REPORT_PREFIX", "../other"),
            ("REPORT_BASE_URL", "http://example.invalid"),
            ("REPORT_BASE_URL", "https://example.invalid/?key=example"),
            ("REPORT_BASE_URL", "https://example.invalid/\nextra"),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                publisher["publish"](self.directory, {**self.env, key: value}, self.put)
            self.assertFalse(self.storage)

    def test_refuses_a_checkout_directory(self):
        (self.directory / ".git").mkdir()
        with self.assertRaises(ValueError):
            publisher["publish"](self.directory, self.env, self.put)
        self.assertFalse(self.storage)

    def record(self, **changes):
        report = json.loads((self.directory / "run.json").read_text())
        (self.directory / "run.json").write_text(json.dumps({**report, **changes}))
        self.storage.clear()
        publisher["publish"](self.directory, self.env, self.put)
        return self.storage[self.prefix + "summary.json"]

    def test_only_a_clean_exit_counts_as_passed(self):
        passed = [{"test_id": "map", "outcome": "passed"}]
        full, partial = {"passed": 1, "total": 1}, {"passed": 1, "total": 2}
        for tests, summary, meta, status in [
            (passed, full, {"exitstatus": 0}, "passed"),
            (passed, full, {"exitstatus": 1}, "failed"),
            (passed, full, {}, None),
            (passed, partial, {}, None),
            ([], {"passed": 0, "total": 0}, {"exitstatus": 0}, None),
            ([{"test_id": "x", "outcome": ""}], {"passed": 0, "total": 1}, {}, None),
        ]:
            with self.subTest(summary=summary, meta=meta):
                record = json.loads(
                    self.record(tests=tests, summary=summary, meta=meta)
                )
                self.assertEqual(record.get("status"), status)

    def test_many_failures_are_shortened_not_refused(self):
        tests = [
            {"test_id": f"suite::test[{i:05}]-" + "é" * 20, "outcome": "failed"}
            for i in range(3000)
        ]
        summary = self.record(tests=tests, summary={"passed": 0, "total": 3000})
        self.assertLessEqual(len(summary), 65536)
        self.assertGreater(len(summary), 65000)
        record = json.loads(summary)
        self.assertEqual(record["failed"][0], tests[0]["test_id"])
        self.assertEqual(len(record["failed"]) + record["failed_omitted"], 3000)
        self.assertEqual((record["status"], record["total"]), ("failed", 3000))

    def test_an_oversized_record_without_failures_is_refused(self):
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            self.record(run_id="x" * 70000)
        self.assertFalse(self.storage)

    def test_errors_name_the_cause_but_not_the_destination(self):
        class ServiceError(Exception):
            def __init__(self, code):
                super().__init__("https://private-bucket.example refused")
                self.response = {"Error": {"Code": code, "Message": "private-bucket"}}

        explain = publisher["explain"]
        for error, expected in [
            (ServiceError("AccessDenied"), "AccessDenied"),
            (ServiceError("PreconditionFailed"), "already exists"),
            (ServiceError("private-bucket"), "unknown error"),
            (publisher["ReportError"]("Report is expired"), "expired"),
            (ValueError("Invalid endpoint: private-bucket"), "ValueError"),
            (PermissionError(13, "Permission denied", "/private-bucket"), "denied"),
            (RuntimeError("private-bucket"), "RuntimeError"),
        ]:
            with self.subTest(expected=expected):
                self.assertIn(expected, explain(error))
                self.assertNotIn("private-bucket", explain(error))

    def test_content_types(self):
        for name, expected in [
            ("a/index.html", "text/html"),
            ("summary.json", "application/json"),
            ("style.css", "text/css"),
            ("page.html.gz", "application/octet-stream"),
            ("noextension", "application/octet-stream"),
        ]:
            self.assertEqual(publisher["content_type"](name), expected)
