"""Per-review MCP endpoint. GitLab credentials stay in the Reviewd process."""

import hmac
import json
import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote

import httpx
from reviewd.providers.gitlab import GitlabReviewUnavailableError

MAX_REQUEST = 16 * 1024
MAX_RESPONSE = 64 * 1024
MAX_CALLS = 40
CI_STATES = {"manual", "created", "pending", "preparing", "running", "success", "failed",
             "canceled", "canceling", "skipped", "waiting_for_resource", "scheduled"}
SHA = re.compile(r"[0-9a-f]{40}")


class ContextError(ValueError):
    pass


@dataclass(frozen=True)
class ApprovedJob:
    project_id: int
    job_id: int
    pipeline_sha: str
    name: str

    @classmethod
    def from_args(cls, values):
        project, job, sha, name = values
        if (
            not re.fullmatch(r"[1-9][0-9]{0,14}", project)
            or not re.fullmatch(r"[1-9][0-9]{0,14}", job)
            or not SHA.fullmatch(sha)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}", name)
        ):
            raise ContextError("Expected a CI project ID, job ID, full pipeline SHA and job name")
        return cls(int(project), int(job), sha, name)


def git_path(path, *, allow_root=False):
    if allow_root and path == "":
        return path
    if (
        not isinstance(path, str) or len(path.encode("utf-8")) > 512 or "\\" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or any(part in {"", ".", "..", ".git"} for part in path.split("/"))
    ):
        raise ContextError("Expected a relative path within the GitLab commit")
    return path


def tool(name, description, properties, *, required=(), read_only=True):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": list(required), "additionalProperties": False,
    }, "annotations": {"readOnlyHint": read_only, "destructiveHint": False}}


PATH = {"type": "string", "description": "Path relative to the reviewed repository root"}
READ_TOOLS = (
    tool("list_files", "List one directory of the pinned GitLab commit. Use an empty path for its root.",
         {"path": PATH, "page": {"type": "integer", "minimum": 1, "maximum": 20}}, required=("path",)),
    tool("read_file", "Read one UTF-8 file at the pinned GitLab commit.", {"path": PATH}, required=("path",)),
    tool("test_report", "Read the status and JUnit totals of the latest GitLab MR pipeline on the pinned commit.", {}),
)
CI_TOOLS = (
    tool("run_tests", "Start the one test job authorized for this review. Takes no parameters.", {}, read_only=False),
    tool("test_status", "Read the current status of the authorized test job. Takes no parameters.", {}),
)


class GitLabContext:
    def __init__(self, provider, pr, revision, approval=None, *, tests=True):
        self.provider = provider
        self.pr = pr
        self.revision = revision
        self.approval = approval if tests else None
        self.tests = tests
        self.tools = tuple(tool for tool in READ_TOOLS if tests or tool["name"] != "test_report")
        self.tools += CI_TOOLS if self.approval else ()
        self.project_url = provider.project_url(pr.repo_slug)
        self.calls = 0
        self.files_read = 0
        self.attempted = False
        self.started = False
        self.observed_report = None

    def read_response(self, method, path, **options):
        with self.provider.client.stream(method, path, timeout=8, **options) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=8192):
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise ContextError("GitLab response exceeds the review context limit")
            return data, response.headers

    def list_files(self, path, page=1):
        path = git_path(path, allow_root=True)
        if type(page) is not int or not 1 <= page <= 20:
            raise ContextError("Invalid directory page")
        data, headers = self.read_response("GET", f"{self.project_url}/repository/tree", params={
            "ref": self.revision.head_sha, "path": path, "page": page, "per_page": 50,
        })
        next_page = page + 1 if page < 20 and headers.get("X-Next-Page") == str(page + 1) else None
        return {"entries": [{"path": entry["path"], "type": entry["type"]} for entry in json.loads(data)],
                "next_page": next_page}

    def read_file(self, path):
        path = git_path(path)
        data, _ = self.read_response("GET", f"{self.project_url}/repository/files/{quote(path, safe='')}/raw",
                                     params={"ref": self.revision.head_sha, "lfs": "false"})
        if b"\x00" in data:
            raise ContextError("Only UTF-8 source text can be read")
        text = data.decode("utf-8")
        self.files_read += 1
        return text

    def test_report(self):
        mr = self.provider._mr_url(self.pr.repo_slug, self.pr.pr_id)
        data, _ = self.read_response("GET", f"{mr}/pipelines", params={"per_page": 20})
        pipelines = [
            pipeline["id"] for pipeline in json.loads(data)
            if pipeline.get("sha") == self.revision.head_sha and type(pipeline.get("id")) is int
            and pipeline["id"] > 0
        ]
        if not pipelines:
            return {"status": "unavailable", "commit": self.revision.head_sha}
        pipeline_id = max(pipelines)
        url = f"{self.project_url}/pipelines/{pipeline_id}"
        data, _ = self.read_response("GET", url)
        pipeline = json.loads(data)
        status = pipeline.get("status")
        if pipeline.get("id") != pipeline_id or pipeline.get("sha") != self.revision.head_sha or status not in CI_STATES:
            raise ContextError("GitLab pipeline did not match the reviewed commit")
        report = {"commit": self.revision.head_sha, "pipeline_id": pipeline_id, "status": status}
        if status in {"success", "failed"}:
            data, _ = self.read_response("GET", f"{url}/test_report_summary", params={"per_page": 1})
            total = json.loads(data)["total"]
            keys = ("count", "success", "failed", "skipped", "error")
            if any(type(total.get(key)) is not int or total[key] < 0 for key in keys):
                raise ContextError("GitLab returned invalid test counts")
            report["tests"] = {key: total[key] for key in keys}
        self.observed_report = report
        return report

    def test_evidence(self):
        report = self.observed_report
        if not report:
            return None
        text = f"GitLab pipeline #{report['pipeline_id']}: {report['status']}."
        if totals := report.get("tests"):
            if not totals["count"]:
                return text + " No JUnit tests reported."
            text += (
                f" JUnit: {totals['success']} passed, {totals['failed']} failed, "
                f"{totals['error']} errors, {totals['skipped']} skipped."
            )
        return text

    def ci_status(self):
        data, _ = self.read_response("GET", self.job_url)
        job = json.loads(data)
        if (
            job["id"] != self.approval.job_id or job["name"] != self.approval.name
            or job["commit"]["id"] != self.approval.pipeline_sha or job.get("archived") is not False
            or job["status"] not in CI_STATES
        ):
            raise ContextError("GitLab did not return the preauthorized CI job")
        return {"job_id": self.approval.job_id, "status": job["status"],
                "requested_commit": self.revision.head_sha, "submitted_by_this_review": self.started}

    @property
    def job_url(self):
        return f"/projects/{self.approval.project_id}/jobs/{self.approval.job_id}"

    def run_tests(self):
        if self.attempted:
            raise ContextError("The job has already been requested by this review")
        if self.ci_status()["status"] != "manual":
            raise ContextError("The approved test job must be waiting for a manual start")
        data, _ = self.read_response("GET", self.project_url)
        source_id = json.loads(data)["id"]
        if type(source_id) is not int or source_id <= 0 or source_id == self.approval.project_id:
            raise ContextError("Use a separate trusted project for the CI job")
        self.provider.assert_review_current(self.pr.repo_slug, self.pr.pr_id)
        self.attempted = True  # Never retry an ambiguous POST.
        response, _ = self.read_response("POST", f"{self.job_url}/play", json={"job_variables_attributes": [
            {"key": "REVIEW_PROJECT_PATH", "value": self.pr.repo_slug},
            {"key": "REVIEW_COMMIT_SHA", "value": self.revision.head_sha},
        ]})
        if json.loads(response)["id"] != self.approval.job_id:
            raise ContextError("GitLab did not confirm the approved job ID")
        self.started = True
        return self.ci_status()

    def call(self, name, arguments):
        self.calls += 1
        if self.calls > MAX_CALLS:
            raise ContextError("Review context call limit exceeded")
        actions = {"list_files": self.list_files, "read_file": self.read_file}
        if self.tests:
            actions["test_report"] = self.test_report
        if self.approval:
            actions.update(run_tests=self.run_tests, test_status=self.ci_status)
        if name not in actions or not isinstance(arguments, dict):
            raise ContextError("Unknown review tool")
        if name == "test_status" and not self.started:
            raise ContextError("No CI job has been started by this review")
        return actions[name](**arguments)


class ContextHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *_):
        pass  # The endpoint carries a private per-review capability.

    def reply(self, status, payload=None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if body:
            self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        return (
            self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"
            and "Origin" not in self.headers and self.path.isascii()
            and hmac.compare_digest(self.path, self.server.endpoint)
        )

    def do_GET(self):
        self.reply(405 if self.authorized() else 404)

    def do_POST(self):
        if not self.authorized():
            self.reply(404)
            return
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= MAX_REQUEST or self.headers.get_content_type() != "application/json":
                raise ContextError("Invalid request body")
            request = json.loads(self.rfile.read(size))
            if request.get("jsonrpc") != "2.0":
                raise ContextError("Invalid JSON-RPC request")
            method = request["method"]
        except (ValueError, KeyError, AttributeError, RecursionError):
            self.reply(400)
            return
        if "id" not in request:
            self.reply(202)
            return
        response = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            response["result"] = self.dispatch(method, request.get("params", {}))
        except (ContextError, TypeError, KeyError):
            response["error"] = {"code": -32602, "message": "Review tool request was refused"}
        self.reply(200, response)

    def dispatch(self, method, params):
        context = self.server.context
        if method == "initialize":
            return {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "reviewd-context", "version": "1"}}
        if method == "tools/list":
            return {"tools": context.tools}
        if method == "resources/list":
            return {"resources": []}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "tools/call":
            try:
                output = context.call(params["name"], params.get("arguments", {}))
                text = output if isinstance(output, str) else json.dumps(output)
                return {"content": [{"type": "text", "text": text}]}
            except (httpx.HTTPError, GitlabReviewUnavailableError, ValueError, KeyError, TypeError,
                    RecursionError, AttributeError):
                return {"isError": True, "content": [{"type": "text", "text": "Review tool request was refused"}]}
        raise ContextError("Unknown MCP method")


@contextmanager
def serve_context(context):
    with HTTPServer(("127.0.0.1", 0), ContextHandler) as server:
        server.endpoint = f"/mcp/{secrets.token_hex(32)}"
        server.context = context
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{server.endpoint}", bool(context.approval)
        finally:
            server.shutdown()
            worker.join()
