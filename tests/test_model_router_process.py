from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ROUTER = (
    PROJECT_ROOT
    / "skills"
    / "task-model-routing"
    / "scripts"
    / "model-router.py"
)


class MockOpenAIHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    def send_json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path != "/v1/models":
            self.send_json(404, {"error": {"code": "not_found"}})
            return
        self.send_json(200, {"data": self.server.model_catalogue})

    def do_POST(self) -> None:
        if self.path != "/v1/responses":
            self.send_json(404, {"error": {"code": "not_found"}})
            return
        length = int(self.headers.get("Content-Length") or "0")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        model = str(payload.get("model") or "")
        with self.server.request_lock:
            index = len(self.server.requested_models)
            self.server.requested_models.append(model)
        failures = self.server.failures
        failure = failures[index] if index < len(failures) else None
        if isinstance(failure, int):
            self.send_json(
                failure,
                {
                    "error": {
                        "code": "mock_failure",
                        "message": "local process-level router test",
                    }
                },
            )
            return
        if failure == "empty":
            self.send_json(200, {})
            return
        if failure == "partial":
            self.send_json(200, {"status": "failed", "output_text": "partial answer"})
            return
        self.send_json(
            200,
            {
                "output": [
                    {
                        "content": [
                            {
                                "type": "output_text",
                                "text": f"completed by {model}",
                            }
                        ]
                    }
                ]
            },
        )


class RouterProcessTests(unittest.TestCase):
    def start_server(self, failures):
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), MockOpenAIHandler
        )
        server.failures = failures
        server.requested_models = []
        server.request_lock = threading.Lock()
        server.model_catalogue = [
            {
                "id": "primary-test",
                "context_window": 128000,
                "max_output_tokens": 1024,
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "supports_tools": True,
                "supported_reasoning_levels": [
                    "low",
                    "medium",
                    "high",
                ],
            },
            {
                "id": "secondary-test",
                "context_window": 256000,
                "max_output_tokens": 2048,
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "supports_tools": True,
                "supported_reasoning_levels": [
                    "low",
                    "medium",
                    "high",
                ],
            },
        ]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def run_router(self, server, temporary: Path, suffix: str):
        policy_path = temporary / "policy.json"
        catalog_path = temporary / "catalog.json"
        config_path = temporary / "config.toml"
        checkpoint_path = temporary / ".task" / f"{suffix}.json"
        health_path = temporary / "health.json"
        output_path = temporary / "result.json"
        policy_path.write_text(
            json.dumps(
                {
                    "defaults": {"cacheTtlSeconds": 900},
                    "roles": [
                        {
                            "id": "worker",
                            "minimumContext": 64000,
                            "requireText": True,
                            "requireTools": True,
                            "requireImageInput": False,
                            "preferredModels": [
                                "primary-test",
                                "secondary-test",
                            ],
                            "preferencePatterns": [],
                        }
                    ],
                    "negativePatterns": [],
                }
            ),
            encoding="utf-8",
        )
        catalog_path.write_text(
            json.dumps({"models": []}),
            encoding="utf-8",
        )
        config_path.write_text(
            "\n".join(
                [
                    'model_provider = "test-provider"',
                    "[model_providers.test-provider]",
                    'base_url = "http://127.0.0.1:1/v1"',
                    'wire_api = "responses"',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        environment = os.environ.copy()
        environment["ROUTER_MOCK_TOKEN"] = "local-test-token"
        environment["OPENAI_API_KEY"] = ""
        environment["CODEX_ACCESS_TOKEN"] = ""
        command = [
            sys.executable,
            str(ROUTER),
            "execute",
            "--policy",
            str(policy_path),
            "--catalog",
            str(catalog_path),
            "--config",
            str(config_path),
            "--base-url",
            f"http://127.0.0.1:{server.server_port}/v1",
            "--token-env",
            "ROUTER_MOCK_TOKEN",
            "--role",
            "worker",
            "--prompt",
            "Process-level failover verification.",
            "--project",
            str(temporary),
            "--task-id",
            suffix,
            "--checkpoint",
            str(checkpoint_path),
            "--health-state",
            str(health_path),
            "--max-attempts",
            "2",
            "--timeout",
            "3",
            "--models-timeout",
            "3",
            "--output",
            str(output_path),
            "--quiet",
        ]
        completed = subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=(
                "router subprocess failed\n"
                f"stdout: {completed.stdout}\n"
                f"stderr: {completed.stderr}"
            ),
        )
        result = json.loads(output_path.read_text(encoding="utf-8"))
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        health = json.loads(health_path.read_text(encoding="utf-8"))
        return result, checkpoint, health

    def test_cli_process_fails_over_after_http_and_invalid_responses(self):
        cases = (
            (429, "failed", "rate_limited"),
            (503, "failed", "unavailable"),
            ("empty", "invalid_response", "unavailable"),
            ("partial", "invalid_response", "unavailable"),
        )
        for failure, outcome, expected_health in cases:
            with self.subTest(failure=failure):
                with tempfile.TemporaryDirectory() as temporary:
                    temporary_path = Path(temporary).resolve()
                    server = self.start_server([failure])
                    suffix = f"cli-{failure}"
                    result, checkpoint, health = self.run_router(
                        server, temporary_path, suffix
                    )

                    self.assertEqual(
                        server.requested_models,
                        ["primary-test", "secondary-test"],
                    )
                    self.assertEqual(result["status"], "succeeded")
                    self.assertEqual(
                        result["selected"]["model"], "secondary-test"
                    )
                    self.assertEqual(
                        [attempt["outcome"] for attempt in result["attempts"]],
                        [outcome, "succeeded"],
                    )
                    if isinstance(failure, int):
                        self.assertEqual(
                            result["attempts"][0]["httpStatus"], failure
                        )
                    self.assertEqual(
                        checkpoint["sourceWorker"]["model"], "primary-test"
                    )
                    self.assertEqual(
                        checkpoint["targetWorker"]["model"], "secondary-test"
                    )
                    primary_health = health["providers"]["test-provider"][
                        "models"
                    ]["primary-test"]
                    self.assertEqual(
                        primary_health["state"], expected_health
                    )


if __name__ == "__main__":
    unittest.main()
