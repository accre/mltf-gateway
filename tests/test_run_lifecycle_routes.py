"""
Route-level tests for the run-lifecycle endpoints added to close the
wait/status gap: GET /api/status/<gateway_id> and GET /api/wait/<gateway_id>,
plus the client RESTAdapter calls that consume them.

Auth is faked by patching the JWT decoder the require_oauth_token decorator
uses, so no live Keycloak is contacted. Jobs are seeded straight into the
database with a canned-status fake submitted_run, so no executor/SSAM is
needed.
"""

import os
import tempfile
import time
import unittest
from unittest import mock

from mlflow.entities import RunStatus

import mltf_gateway.client.backend_adapter as backend_adapter
from mltf_gateway.data_classes import GatewayRunDescription
from mltf_gateway.server.app import create_app
from mltf_gateway.server.extensions import db
from mltf_gateway.server.gateway_server import WAIT_TIMEOUT_CEILING_SECONDS
from mltf_gateway.submitted_runs.server_task import TaskDescription

FAKE_TOKEN = "fake-token"
FAKE_SUB = "test-user-subject"


class FakeSubmittedRun:
    """Executor-independent handle that replays a canned RunStatus sequence."""

    def __init__(self, statuses):
        self._statuses = list(statuses)
        self._calls = 0

    def get_status(self):
        status = self._statuses[min(self._calls, len(self._statuses) - 1)]
        self._calls += 1
        return status

    def wait(self):
        raise AssertionError(
            "HTTP wait must poll get_status(); the unbounded submitted_run.wait()"
            " must never be called from a request"
        )

    def cancel(self):
        pass


def fake_jwt_decode(token):
    if token == FAKE_TOKEN:
        return {
            "email": "tester@example.com",
            "name": "tester",
            "iss": "https://issuer.invalid/realms/mltf",
            "sub": FAKE_SUB,
            "azp": "mlflow",
        }
    return None


class RunLifecycleRouteTests(unittest.TestCase):
    def setUp(self):
        self.pushedEnv = {}
        self.tempDirObj = tempfile.TemporaryDirectory()
        self.setEnv("TMPDIR", self.tempDirObj.name)
        self.setEnv("DATABASE_URL", f"sqlite:///{self.tempDirObj.name}/lifecycle.db")
        self.setEnv("MLTF_EXECUTOR", "local")
        self.setEnv("MLTF_GATEWAY_TOKEN", FAKE_TOKEN)
        self.setEnv("MLTF_WAIT_POLL_INTERVAL_SECONDS", "0.05")
        self.setEnv("MLFLOW_TRACKING_URI", f"file://{self.tempDirObj.name}/mlflow")
        backend_adapter.INPROCESS_GATEWAY_APP = None

        self.decode_patch = mock.patch(
            "mltf_gateway.server.utils.decode", side_effect=fake_jwt_decode
        )
        self.decode_patch.start()
        # Keep the client adapter from hitting the keyring/Keycloak for auth
        # headers on top of its MLTF_GATEWAY_TOKEN; mimic attaching the token.
        self.auth_patch = mock.patch.object(
            backend_adapter,
            "add_auth_header_to_request",
            lambda headers: {**headers, "Authorization": f"Bearer {FAKE_TOKEN}"},
        )
        self.auth_patch.start()

        self.app = create_app()
        backend_adapter.INPROCESS_GATEWAY_APP = self.app
        self.client = self.app.test_client()
        self.auth = {"Authorization": f"Bearer {FAKE_TOKEN}"}

    def tearDown(self):
        self.auth_patch.stop()
        self.decode_patch.stop()
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        backend_adapter.INPROCESS_GATEWAY_APP = None
        self.tempDirObj.cleanup()
        for key in [
            "DATABASE_URL",
            "MLTF_EXECUTOR",
            "MLTF_GATEWAY_TOKEN",
            "MLTF_WAIT_POLL_INTERVAL_SECONDS",
            "MLFLOW_TRACKING_URI",
            "TMPDIR",
        ]:
            os.environ.pop(key, None)
        for k, v in self.pushedEnv.items():
            os.environ[k] = v

    def setEnv(self, key, value):
        old = os.environ.get(key)
        if old is not None:
            self.pushedEnv[key] = old
        os.environ[key] = value

    def seed_run(self, gateway_id, submitted_run, user_subject=FAKE_SUB):
        desc = GatewayRunDescription(
            run_id=f"mlflow-{gateway_id}",
            tarball_path="/dev/null",
            entry_point="main",
            params={},
            backend_config={},
            tracking_uri="file:///tmp/unused",
            experiment_id="0",
            user_subject=user_subject,
            name=f"job {gateway_id}",
        )
        task = TaskDescription(desc, submitted_run, gateway_id)
        with self.app.app_context():
            db.session.add(task)
            db.session.commit()

    # ---- /api/status/<gateway_id> ------------------------------------

    def test_status_requires_auth(self):
        resp = self.client.get("/api/status/gw-1")
        self.assertEqual(resp.status_code, 401)

    def test_status_reports_live_status_and_persists_it(self):
        self.seed_run("gw-live", FakeSubmittedRun([RunStatus.RUNNING]))
        resp = self.client.get("/api/status/gw-live", headers=self.auth)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "RUNNING")
        self.assertEqual(body["gateway_id"], "gw-live")
        self.assertEqual(body["run_id"], "mlflow-gw-live")
        self.assertEqual(body["name"], "job gw-live")
        # The refreshed status was written back to the job store
        with self.app.app_context():
            stored = db.session.scalars(
                db.select(TaskDescription).where(
                    TaskDescription.gateway_id == "gw-live"
                )
            ).one()
            self.assertEqual(stored.status, "RUNNING")

    def test_status_unknown_id_is_404(self):
        resp = self.client.get("/api/status/nope", headers=self.auth)
        self.assertEqual(resp.status_code, 404)
        self.assertIn("error", resp.get_json())

    def test_status_other_users_job_is_403(self):
        self.seed_run(
            "gw-other",
            FakeSubmittedRun([RunStatus.RUNNING]),
            user_subject="someone-else",
        )
        resp = self.client.get("/api/status/gw-other", headers=self.auth)
        self.assertEqual(resp.status_code, 403)

    # ---- /api/wait/<gateway_id> --------------------------------------

    def test_wait_returns_immediately_when_terminal(self):
        self.seed_run("gw-done", FakeSubmittedRun([RunStatus.FINISHED]))
        resp = self.client.get("/api/wait/gw-done", headers=self.auth)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "FINISHED")
        self.assertFalse(body["timed_out"])

    def test_wait_polls_until_terminal(self):
        self.seed_run(
            "gw-prog",
            FakeSubmittedRun(
                [RunStatus.SCHEDULED, RunStatus.RUNNING, RunStatus.FINISHED]
            ),
        )
        start = time.monotonic()
        resp = self.client.get("/api/wait/gw-prog", headers=self.auth)
        elapsed = time.monotonic() - start
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "FINISHED")
        self.assertFalse(body["timed_out"])
        self.assertLess(elapsed, 5)

    def test_wait_expiry_is_200_with_current_status(self):
        self.seed_run("gw-run", FakeSubmittedRun([RunStatus.RUNNING]))
        resp = self.client.get("/api/wait/gw-run?timeout=0.2", headers=self.auth)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "RUNNING")
        self.assertTrue(body["timed_out"])
        self.assertEqual(body["wait_timeout_seconds"], 0.2)

    def test_wait_timeout_is_clamped_to_worker_safe_ceiling(self):
        self.seed_run("gw-clamp", FakeSubmittedRun([RunStatus.FINISHED]))
        resp = self.client.get("/api/wait/gw-clamp?timeout=99999", headers=self.auth)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.get_json()["wait_timeout_seconds"], WAIT_TIMEOUT_CEILING_SECONDS
        )

    def test_wait_unknown_id_is_404(self):
        resp = self.client.get("/api/wait/nope?timeout=0.1", headers=self.auth)
        self.assertEqual(resp.status_code, 404)

    # ---- client adapter wiring (in-process gateway) ------------------

    def test_client_adapter_status_and_wait(self):
        self.seed_run("gw-adapter", FakeSubmittedRun([RunStatus.FINISHED]))
        adapter = backend_adapter.RESTAdapter(gateway_uri="LOCAL")
        status = adapter.get_status("gw-adapter")
        self.assertEqual(status["gateway_id"], "gw-adapter")
        final = adapter.wait("gw-adapter")
        self.assertEqual(final["status"], "FINISHED")
        self.assertFalse(final["timed_out"])


if __name__ == "__main__":
    unittest.main()
