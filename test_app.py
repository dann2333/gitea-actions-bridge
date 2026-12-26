import hashlib
import hmac
import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import tempfile
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from app import (
    DEFAULT_REF,
    DEFAULT_RUNNER_LABELS,
    DEFAULT_WORKFLOW,
    config_from_env,
    make_handler,
    parse_label_map,
)

API_BASE = "https://" + "api.github.com"
DISPATCH_URL = API_BASE + "/repos/owner/bridge/actions/workflows/runner.yml/dispatches"


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "bridge.db")
        self.start_server()
        self.payload = {"action": "queued", "repository": {"id": 1},
                        "workflow_job": {"id": 2, "run_attempt": 1,
                                         "labels": ["github-hosted"]}}
        self.upstream = patch("app.urlopen").start()
        response = MagicMock(status=204)
        self.upstream.return_value.__enter__.return_value = response

    def tearDown(self):
        patch.stopall()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def start_server(self, **kwargs):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(
            "test-secret", "test-token", "owner/bridge", "runner.yml",
            db_path=self.db_path, **kwargs))
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(0.05), daemon=True)
        self.thread.start()

    def restart(self, **kwargs):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.start_server(**kwargs)

    def send(self, payload=None, signature=None, event="workflow_job"):
        body = json.dumps(self.payload if payload is None else payload).encode()
        signature = signature if signature is not None else hmac.new(
            b"test-secret", body, hashlib.sha256).hexdigest()
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        connection.request("POST", "/webhook", body, {
            "X-Gitea-Signature": signature, "X-Gitea-Event": event})
        response = connection.getresponse()
        result = response.status, response.read().decode()
        connection.close()
        return result

    def test_config_from_env_defaults(self):
        cfg = config_from_env({
            "WEBHOOK_SECRET": "s",
            "GITHUB_TOKEN": "t",
            "GITHUB_REPOSITORY": "owner/runner",
        })
        self.assertEqual(cfg["workflow"], DEFAULT_WORKFLOW)
        self.assertEqual(cfg["ref"], DEFAULT_REF)
        self.assertEqual(cfg["labels"], DEFAULT_RUNNER_LABELS)
        self.assertEqual(cfg["input_name"], "runner")
        self.assertEqual(cfg["host"], "0.0.0.0")
        self.assertEqual(cfg["port"], 8080)
        self.assertEqual(cfg["db_path"], "bridge.db")

    def test_config_from_env_overrides_and_legacy_label(self):
        cfg = config_from_env({
            "WEBHOOK_SECRET": "s",
            "GITHUB_TOKEN": "t",
            "GITHUB_REPOSITORY": "owner/runner",
            "GITHUB_WORKFLOW": "custom.yml",
            "GITHUB_REF": "dev",
            "RUNNER_LABEL": "legacy-only",
            "RUNNER_INPUT_NAME": "",
            "HOST": "127.0.0.1",
            "PORT": "9090",
            "SQLITE_PATH": "/tmp/custom.db",
        })
        self.assertEqual(cfg["workflow"], "custom.yml")
        self.assertEqual(cfg["ref"], "dev")
        self.assertEqual(cfg["labels"], "legacy-only")
        self.assertEqual(cfg["input_name"], "")
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["port"], 9090)
        self.assertEqual(cfg["db_path"], "/tmp/custom.db")

        cfg_precedence = config_from_env({
            "WEBHOOK_SECRET": "s",
            "GITHUB_TOKEN": "t",
            "GITHUB_REPOSITORY": "owner/runner",
            "RUNNER_LABELS": "ubuntu-latest,macos-latest",
            "RUNNER_LABEL": "legacy-only",
        })
        self.assertEqual(cfg_precedence["labels"], "ubuntu-latest,macos-latest")

    def test_config_from_env_missing_required(self):
        with self.assertRaises(SystemExit) as ctx:
            config_from_env({"WEBHOOK_SECRET": "s"})
        self.assertIn("GITHUB_TOKEN", str(ctx.exception))
        self.assertIn("GITHUB_REPOSITORY", str(ctx.exception))

    def test_config_strips_whitespace_input_name_and_validates_repo(self):
        cfg = config_from_env({
            "WEBHOOK_SECRET": "s",
            "GITHUB_TOKEN": "t",
            "GITHUB_REPOSITORY": "owner/runner",
            "RUNNER_INPUT_NAME": "   ",
        })
        self.assertEqual(cfg["input_name"], "")
        for bad_repo in ("owner", "owner/", "/repo", "a/b/c"):
            with self.assertRaises(ValueError):
                make_handler("s", "t", bad_repo, db_path=self.db_path)

    def test_sqlite_wal_mode_enabled(self):
        with closing(sqlite3.connect(self.db_path, timeout=5)) as db:
            mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            busy_timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(busy_timeout, 5000)

    def test_dispatch_only_fixed_ref(self):
        self.assertEqual(self.send()[0], 202)
        request = self.upstream.call_args.args[0]
        self.assertEqual(json.loads(request.data), {"ref": "main"})
        self.assertEqual(request.full_url, DISPATCH_URL)
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")

    def test_parse_label_map(self):
        self.assertEqual(parse_label_map(None), {"github-hosted": "github-hosted"})
        self.assertEqual(parse_label_map(None, fallback_label="custom"), {"custom": "custom"})
        self.assertEqual(parse_label_map(None, fallback_label=""), {})
        self.assertEqual(
            parse_label_map("ubuntu-latest, gitea-arm:ubuntu-24.04-arm, , bad:, :bad"),
            {"ubuntu-latest": "ubuntu-latest", "gitea-arm": "ubuntu-24.04-arm"},
        )
        self.assertEqual(parse_label_map("dup:first, dup:second"), {"dup": "first"})
        self.assertEqual(
            parse_label_map(DEFAULT_RUNNER_LABELS),
            {
                "ubuntu-latest": "ubuntu-latest",
                "ubuntu-24.04-arm": "ubuntu-24.04-arm",
                "windows-latest": "windows-latest",
                "macos-latest": "macos-latest",
            },
        )

    def test_empty_labels_rejected(self):
        with self.assertRaises(ValueError):
            make_handler("test-secret", "test-token", "owner/bridge", "runner.yml",
                         db_path=self.db_path, labels=" , ")

    def test_multi_label_routing_and_input(self):
        self.restart(labels="ubuntu-latest,gitea-arm:ubuntu-24.04-arm", input_name="runner")
        self.payload["workflow_job"]["labels"] = ["other", "gitea-arm"]
        self.assertEqual(self.send()[0], 202)
        self.assertEqual(
            json.loads(self.upstream.call_args.args[0].data),
            {"ref": "main", "inputs": {"runner": "ubuntu-24.04-arm"}},
        )

        self.payload["workflow_job"]["id"] = 3
        self.payload["workflow_job"]["labels"] = ["ubuntu-latest"]
        self.assertEqual(self.send()[0], 202)
        self.assertEqual(
            json.loads(self.upstream.call_args.args[0].data),
            {"ref": "main", "inputs": {"runner": "ubuntu-latest"}},
        )

        self.payload["workflow_job"]["id"] = 4
        self.payload["workflow_job"]["labels"] = ["unknown"]
        self.assertEqual(self.send(), (200, "ignored\n"))
        self.assertEqual(self.upstream.call_count, 2)

    def test_multi_label_without_input_name(self):
        self.restart(labels="ubuntu-latest,windows-latest", input_name="")
        self.payload["workflow_job"]["labels"] = ["windows-latest"]
        self.assertEqual(self.send()[0], 202)
        self.assertEqual(json.loads(self.upstream.call_args.args[0].data), {"ref": "main"})

    def test_invalid_signature(self):
        self.assertEqual(self.send(signature="bad")[0], 401)
        self.upstream.assert_not_called()

    def test_ignore_other_event(self):
        self.assertEqual(self.send(event="push")[0], 200)
        self.upstream.assert_not_called()

    def test_ignore_other_state_or_label(self):
        self.payload["action"] = "completed"
        self.assertEqual(self.send()[0], 200)
        self.payload["action"] = "queued"
        self.payload["workflow_job"]["labels"] = ["local"]
        self.assertEqual(self.send()[0], 200)
        self.upstream.assert_not_called()

    def test_dedup_and_rerun(self):
        self.assertEqual(self.send()[0], 202)
        self.assertEqual(self.send(), (200, "duplicate\n"))
        self.assertEqual(self.upstream.call_count, 1)
        self.payload["workflow_job"]["run_attempt"] = 2
        self.assertEqual(self.send()[0], 202)
        self.assertEqual(self.upstream.call_count, 2)

    def test_failure_not_cached_or_leaked(self):
        self.upstream.side_effect = HTTPError(API_BASE, 403, "private secret", {}, None)
        status, message = self.send()
        self.assertEqual(status, 502)
        self.assertNotIn("private secret", message)
        self.upstream.side_effect = None
        self.assertEqual(self.send()[0], 202)

    def test_success_survives_restart(self):
        self.assertEqual(self.send()[0], 202)
        self.restart()
        self.assertEqual(self.send(), (200, "duplicate\n"))
        self.assertEqual(self.upstream.call_count, 1)

    def test_ambiguous_failure_survives_restart(self):
        for error in (TimeoutError(), HTTPError(API_BASE, 500, "secret", {}, None)):
            self.payload["workflow_job"]["id"] += 1
            self.upstream.side_effect = error
            self.assertEqual(self.send()[0], 502)
            self.restart()
            calls = self.upstream.call_count
            self.upstream.side_effect = None
            self.assertEqual(self.send()[0], 409)
            self.assertEqual(self.upstream.call_count, calls)

    def test_crashed_pending_record_not_retried(self):
        target = DISPATCH_URL + "#main"
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("INSERT INTO dispatches VALUES (?, 1, 2, 1, 'pending')", (target,))
        self.restart()
        self.assertEqual(self.send()[0], 409)
        self.upstream.assert_not_called()

    def test_rejection_can_retry_after_restart(self):
        self.upstream.side_effect = HTTPError(API_BASE, 403, "secret", {}, None)
        self.assertEqual(self.send()[0], 502)
        self.restart()
        self.upstream.side_effect = None
        self.assertEqual(self.send()[0], 202)

    def test_same_key_concurrent_only_dispatches_once(self):
        entered, release = threading.Event(), threading.Event()
        response = self.upstream.return_value

        def wait(*args, **kwargs):
            entered.set()
            release.wait(3)
            return response

        self.upstream.side_effect = wait
        with ThreadPoolExecutor() as pool:
            first = pool.submit(self.send)
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.send()[0], 409)
            finally:
                release.set()
            self.assertEqual(first.result()[0], 202)
        self.assertEqual(self.upstream.call_count, 1)

    def test_different_keys_dispatch_concurrently(self):
        barrier = threading.Barrier(2)
        response = self.upstream.return_value

        def wait(*args, **kwargs):
            barrier.wait(2)  # Fails if a global lock spans the network request.
            return response

        self.upstream.side_effect = wait
        other = json.loads(json.dumps(self.payload))
        other["workflow_job"]["id"] = 3
        with ThreadPoolExecutor() as pool:
            first = pool.submit(self.send)
            second = pool.submit(self.send, other)
            self.assertEqual(first.result()[0], 202)
            self.assertEqual(second.result()[0], 202)

    def test_database_failure_prevents_dispatch(self):
        with patch("app.sqlite3.connect", side_effect=sqlite3.OperationalError("disk full")):
            self.assertEqual(self.send()[0], 503)
        self.upstream.assert_not_called()

    def test_database_failure_after_acceptance_does_not_redispatch(self):
        response = self.upstream.return_value

        def accepted(*args, **kwargs):
            self.failure = patch("app.sqlite3.connect", side_effect=sqlite3.OperationalError("disk full"))
            self.failure.start()
            return response

        self.upstream.side_effect = accepted
        try:
            self.assertEqual(self.send()[0], 503)
        finally:
            self.failure.stop()
        self.upstream.side_effect = None
        self.restart()
        self.assertEqual(self.send()[0], 409)
        self.assertEqual(self.upstream.call_count, 1)

    def test_bad_payload(self):
        for payload in ({}, [], {"workflow_job": None}):
            self.assertEqual(self.send(payload=payload)[0], 400)
        self.upstream.assert_not_called()

    def test_health(self):
        connection = http.client.HTTPConnection(*self.server.server_address)
        connection.request("GET", "/health")
        response = connection.getresponse()
        self.assertEqual((response.status, response.read()), (200, b"ok\n"))
        connection.close()

    def test_run_server_graceful_sigterm(self):
        env = dict(
            os.environ,
            WEBHOOK_SECRET="s",
            GITHUB_TOKEN="t",
            GITHUB_REPOSITORY="owner/bridge",
            HOST="127.0.0.1",
            PORT="0",
            SQLITE_PATH=str(Path(self.temp.name) / "sigterm.db"),
        )
        proc = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve().parent / "app.py")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            listening_line = proc.stdout.readline()
            self.assertIn("event=listening", listening_line)
            proc.send_signal(signal.SIGTERM)
            rest, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, msg=err)
            self.assertIn("event=shutdown_requested", rest)
            self.assertIn("event=stopped", rest)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
