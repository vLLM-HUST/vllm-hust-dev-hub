"""Exercise the reusable submit step against an isolated queue without a worker."""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from scripts.evaluation_machine.server import EvaluationServer

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/evaluation-request.yml"


class EvaluationRequestWorkflowTest(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("bash") and shutil.which("python3") and os.name == "posix",
        "requires a Linux shell",
    )
    def test_reusable_workflow_submits_from_its_own_revision(self):
        job = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["submit"]
        checkout, submit = job["steps"]
        options = checkout["with"]
        self.assertEqual(options["repository"], "${{ job.workflow_repository }}")
        self.assertEqual(options["ref"], "${{ job.workflow_sha }}")
        self.assertEqual(options["persist-credentials"], "false")
        self.assertNotIn("${{", submit["run"])

        core = "vLLM-HUST/vllm-hust"
        plugin = "vLLM-HUST/vllm-ascend-hust"
        values = {
            "inputs.repository": core,
            "inputs.plugin_repository": plugin,
            "inputs.core_revision": "a" * 40,
            "inputs.plugin_revision": "b" * 40,
            "inputs.target_id": "official-random-online",
            "inputs.target_registry_version": "1.3.6",
            "inputs.repeat_count": "3",
            "inputs.npu_count": "1",
            "inputs.priority": "required",
            "secrets.evaluation_api_token": "test-token",
            "secrets.evaluation_hmac_secret": "test-key",
        }
        with tempfile.TemporaryDirectory() as tmp:
            config = {
                "state_dir": tmp,
                "allowed_repositories": [core, plugin],
            }
            with patch.dict(
                os.environ,
                EVALUATION_API_TOKEN="test-token",
                EVALUATION_HMAC_SECRET="test-key",
            ):
                server = EvaluationServer(("127.0.0.1", 0), config)
            self.addCleanup(server.server_close)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            self.addCleanup(worker.join, 5)
            self.addCleanup(server.shutdown)
            values["secrets.evaluation_api_url"] = (
                f"http://127.0.0.1:{server.server_address[1]}"
            )
            env = {
                "PATH": os.environ["PATH"],
                "GITHUB_REPOSITORY": plugin,
                "GITHUB_ACTOR": "tester",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_RUN_ID": "123",
                "GITHUB_RUN_ATTEMPT": "1",
                "NO_PROXY": "127.0.0.1",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            for name, expr in submit["env"].items():
                env[name] = values[expr.removeprefix("${{ ").removesuffix(" }}")]

            def execute(**changes):
                return subprocess.run(
                    ["bash", "-e", "-c", submit["run"]],
                    cwd=ROOT,
                    env={**env, **changes},
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )

            missing = execute(EVALUATION_HMAC_SECRET="")
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("Missing evaluation signing key", missing.stderr)
            first = execute()
            self.assertEqual(first.returncode, 0, first.stderr)
            result = json.loads(first.stdout)
            self.assertEqual(json.loads(execute().stdout)["id"], result["id"])
            record = result["request"]
            self.assertEqual(record["core_commit"], "a" * 40)
            self.assertEqual(record["plugin_commit"], "b" * 40)
            self.assertEqual(record["repository"], core)
            self.assertEqual(record["plugin_repository"], plugin)
            self.assertEqual(
                record["source_url"], f"https://github.com/{plugin}/actions/runs/123"
            )
            self.assertEqual(
                result["idempotency_key"], f"{plugin}:123:1:official-random-online"
            )
