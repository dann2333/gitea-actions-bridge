"""Gitea workflow_job -> GitHub workflow_dispatch. Python standard library only."""
import hashlib
import hmac
import json
import os
import signal
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

DEFAULT_RUNNER_LABELS = "ubuntu-latest,ubuntu-24.04-arm,windows-latest,macos-latest"
DEFAULT_WORKFLOW = "runner.yml"
DEFAULT_REF = "main"


def _log(event, **fields):
    """Emit concise, secret-free operational logs to stdout."""
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    parts = [f"ts={ts}", f"event={event}"]
    for key, value in fields.items():
        parts.append(f"{key}={value}")
    print(" ".join(parts), flush=True)


def parse_label_map(raw_labels, fallback_label="github-hosted"):
    if raw_labels is None:
        return {fallback_label: fallback_label} if fallback_label else {}
    mapping = {}
    for entry in raw_labels.split(","):
        item = entry.strip()
        if not item:
            continue
        if ":" in item:
            source, target = item.split(":", 1)
            source, target = source.strip(), target.strip()
        else:
            source = target = item
        if source and target and source not in mapping:
            mapping[source] = target
    return mapping


def config_from_env(environ=None):
    env = os.environ if environ is None else environ
    required = ("WEBHOOK_SECRET", "GITHUB_TOKEN", "GITHUB_REPOSITORY")
    missing = [name for name in required if not env.get(name)]
    if missing:
        raise SystemExit("Missing environment variables: " + ", ".join(missing))
    raw_labels = env.get("RUNNER_LABELS")
    legacy_label = env.get("RUNNER_LABEL")
    if raw_labels is None:
        raw_labels = legacy_label if legacy_label else DEFAULT_RUNNER_LABELS
    return {
        "secret": env["WEBHOOK_SECRET"],
        "token": env["GITHUB_TOKEN"],
        "repository": env["GITHUB_REPOSITORY"],
        "workflow": env.get("GITHUB_WORKFLOW") or DEFAULT_WORKFLOW,
        "ref": env.get("GITHUB_REF") or DEFAULT_REF,
        "label": legacy_label or "github-hosted",
        "db_path": env.get("SQLITE_PATH") or "bridge.db",
        "labels": raw_labels,
        "input_name": env.get("RUNNER_INPUT_NAME", "runner").strip(),
        "host": env.get("HOST") or "0.0.0.0",
        "port": int(env.get("PORT") or "8080"),
    }


def make_handler(secret, token, repository, workflow=DEFAULT_WORKFLOW, ref=DEFAULT_REF,
                 label="github-hosted", db_path="bridge.db", labels=None, input_name=None):
    parts = repository.split("/")
    if len(parts) != 2 or not all(parts):
        raise ValueError("GITHUB_REPOSITORY must be in owner/repo format")
    owner, repo = parts
    url = "https://api.github.com/repos/{}/{}/actions/workflows/{}/dispatches".format(
        quote(owner, safe=""), quote(repo, safe=""), quote(workflow, safe="")
    )
    target = url + "#" + ref
    input_name = (input_name or "").strip()
    label_map = parse_label_map(labels, fallback_label=label)
    if not label_map:
        raise ValueError("At least one runner label must be configured")
    with closing(sqlite3.connect(db_path, timeout=5)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""CREATE TABLE IF NOT EXISTS dispatches (
            target TEXT, repo INTEGER, job INTEGER, attempt INTEGER,
            state TEXT NOT NULL, PRIMARY KEY (target, repo, job, attempt)
        )""")

    def claim(key):
        with closing(sqlite3.connect(db_path, timeout=5)) as db, db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO dispatches VALUES (?, ?, ?, ?, 'pending')", key
            ).rowcount
            state = db.execute(
                "SELECT state FROM dispatches WHERE target=? AND repo=? AND job=? AND attempt=?",
                key,
            ).fetchone()[0]
        return inserted, state

    def finish(key, accepted):
        with closing(sqlite3.connect(db_path, timeout=5)) as db, db:
            if accepted:
                db.execute("UPDATE dispatches SET state='sent' "
                           "WHERE target=? AND repo=? AND job=? AND attempt=?", key)
            else:
                db.execute("DELETE FROM dispatches "
                           "WHERE target=? AND repo=? AND job=? AND attempt=?", key)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(15)

        def log_message(self, *_):
            pass  # Never log webhook payloads, request paths or credentials.

        def reply(self, status, message):
            body = (message + "\n").encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(200 if self.path == "/health" else 404,
                       "ok" if self.path == "/health" else "not found")

        def do_POST(self):
            if self.path != "/webhook":
                return self.reply(404, "not found")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                _log("invalid_content_length", status=400)
                return self.reply(400, "invalid content length")
            if not 0 < length <= 1024 * 1024:
                _log("invalid_body_size", status=413, length=length)
                return self.reply(413, "invalid body size")
            body = self.rfile.read(length)
            expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            signature = self.headers.get("X-Gitea-Signature", "")
            if not hmac.compare_digest(expected.encode(), signature.encode()):
                _log("invalid_signature", status=401)
                return self.reply(401, "invalid signature")
            if self.headers.get("X-Gitea-Event") != "workflow_job":
                return self.reply(200, "ignored")
            try:
                payload = json.loads(body)
                job = payload["workflow_job"]
                job_labels = job.get("labels", [])
                if not isinstance(job_labels, list):
                    raise ValueError()
                matched_runner = next(
                    (label_map[item] for item in job_labels if isinstance(item, str) and item in label_map),
                    None,
                )
                if payload.get("action") != "queued" or matched_runner is None:
                    return self.reply(200, "ignored")
                # Job identity catches repeated deliveries with new delivery IDs.
                repo_id = int(payload["repository"]["id"])
                job_id = int(job["id"])
                attempt = int(job.get("run_attempt", 1))
                key = (target, repo_id, job_id, attempt)
            except (ValueError, TypeError, KeyError, AttributeError):
                _log("invalid_payload", status=400)
                return self.reply(400, "invalid payload")
            try:
                inserted, state = claim(key)
            except sqlite3.Error:
                _log("db_unavailable", status=503, repo=repo_id, job=job_id, attempt=attempt)
                return self.reply(503, "database unavailable")
            if not inserted:
                if state == "sent":
                    _log("duplicate", status=200, repo=repo_id, job=job_id, attempt=attempt)
                    return self.reply(200, "duplicate")
                _log("pending_conflict", status=409, repo=repo_id, job=job_id, attempt=attempt)
                return self.reply(409, "dispatch pending or uncertain; check GitHub before clearing record")
            dispatch_body = {"ref": ref}
            if input_name:
                dispatch_body["inputs"] = {input_name: matched_runner}
            request = Request(url, data=json.dumps(dispatch_body).encode(), headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "gitea-gh-bridge",
                "X-GitHub-Api-Version": "2022-11-28",
            })
            try:
                with urlopen(request, timeout=10) as response:
                    if not 200 <= response.status < 300:
                        _log("dispatch_uncertain", status=502, upstream=response.status,
                             repo=repo_id, job=job_id, attempt=attempt)
                        return self.reply(502, "dispatch uncertain; check GitHub before clearing record")
            except HTTPError as error:
                with closing(error):
                    # Explicit client rejection can be retried after fixing the request.
                    # 408/5xx and transport failures may follow an accepted dispatch.
                    if 400 <= error.code < 500 and error.code != 408:
                        try:
                            finish(key, False)
                        except sqlite3.Error:
                            _log("db_cleanup_failed", status=503, upstream=error.code,
                                 repo=repo_id, job=job_id, attempt=attempt)
                            return self.reply(503, "database unavailable; check dispatch record")
                        _log("github_rejected", status=502, upstream=error.code,
                             repo=repo_id, job=job_id, attempt=attempt, runner=matched_runner)
                        return self.reply(502, "GitHub rejected dispatch; fix configuration before retrying")
                    _log("dispatch_uncertain", status=502, upstream=error.code,
                         repo=repo_id, job=job_id, attempt=attempt)
                    return self.reply(502, "dispatch uncertain; check GitHub before clearing record")
            except (URLError, TimeoutError, OSError):
                _log("dispatch_uncertain", status=502, reason="transport_error",
                     repo=repo_id, job=job_id, attempt=attempt)
                return self.reply(502, "dispatch uncertain; check GitHub before clearing record")
            try:
                finish(key, True)
            except sqlite3.Error:
                _log("db_commit_failed_after_accept", status=503,
                     repo=repo_id, job=job_id, attempt=attempt)
                return self.reply(503, "GitHub accepted dispatch but database update failed; do not retry blindly")
            _log("dispatched", status=202, repo=repo_id, job=job_id, attempt=attempt, runner=matched_runner)
            self.reply(202, "dispatched")

    return Handler


def run_server(cfg=None):
    cfg = config_from_env() if cfg is None else cfg
    handler = make_handler(
        cfg["secret"],
        cfg["token"],
        cfg["repository"],
        workflow=cfg["workflow"],
        ref=cfg["ref"],
        label=cfg["label"],
        db_path=cfg["db_path"],
        labels=cfg["labels"],
        input_name=cfg["input_name"],
    )
    server = ThreadingHTTPServer((cfg["host"], cfg["port"]), handler)
    shutdown_event = threading.Event()
    received_signal = []

    def handle_signal(signum, _frame):
        if not received_signal:
            received_signal.append(signum)
            shutdown_event.set()

    def wait_for_shutdown():
        shutdown_event.wait()
        if not received_signal:
            return
        _log("shutdown_requested", signal=received_signal[0])
        server.shutdown()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handle_signal)

    threading.Thread(target=wait_for_shutdown, daemon=True).start()
    _log("listening", host=cfg["host"], port=server.server_address[1],
         workflow=cfg["workflow"], ref=cfg["ref"])
    try:
        server.serve_forever()
    finally:
        shutdown_event.set()
        server.server_close()
        _log("stopped")


if __name__ == "__main__":
    run_server()
