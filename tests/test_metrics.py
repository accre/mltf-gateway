"""
Route-level tests for the Prometheus instrumentation:

- GET /metrics is public (the in-cluster scraper has no credentials) and
  serves the prometheus-flask-exporter HTTP RED metrics, whose histograms
  carry the per-route path label.
- POST /api/job drives the mltf_job_submissions_total counter: accepted
  submissions, enqueue failures, and the guarantee that unauthenticated
  attempts never reach the counter.

Auth is faked the same way as tests/test_run_lifecycle_routes.py (patch the
JWT decoder the require_oauth_token decorator uses), so no live Keycloak is
contacted. The executor is never real: enqueue_run_client is patched, so no
SLURM/SSAM/local subprocess execution happens.
"""

import io
import os
import secrets
import tempfile
import unittest
from unittest import mock

import mltf_gateway.client.backend_adapter as backend_adapter
from mltf_gateway.data_classes import RunReference
from mltf_gateway.server.app import create_app
from mltf_gateway.server.extensions import db
from mltf_gateway.server.metrics import JOB_SUBMISSIONS_TOTAL

FAKE_TOKEN = "fake-metrics-token"
FAKE_SUB = "metrics-user-subject"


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


def counter_value(outcome, executor):
    """Current value of one mltf_job_submissions_total label combination."""
    return JOB_SUBMISSIONS_TOTAL.labels(outcome=outcome, executor=executor)._value.get()


def submit_form():
    return {
        "run_id": "42",
        "entry_point": "main",
        "params": "{}",
        "backend_config": "{}",
        "tracking_uri": "file:///tmp/unused",
        "experiment_id": "0",
        "name": "metrics-test",
        "tarball": (io.BytesIO(b"not-a-real-tarball"), "project.tar.gz"),
    }


class MetricsEndpointTests(unittest.TestCase):
    def setUp(self):
        self.pushedEnv = {}
        self.tempDirObj = tempfile.TemporaryDirectory()
        self.setEnv("TMPDIR", self.tempDirObj.name)
        self.setEnv("DATABASE_URL", f"sqlite:///{self.tempDirObj.name}/metrics.db")
        self.setEnv("MLTF_EXECUTOR", "local")
        self.setEnv("MLTF_GATEWAY_TOKEN", FAKE_TOKEN)
        self.setEnv("MLFLOW_TRACKING_URI", f"file://{self.tempDirObj.name}/mlflow")
        self.setEnv("SECRET_KEY", secrets.token_hex(32))
        backend_adapter.INPROCESS_GATEWAY_APP = None

        self.decode_patch = mock.patch(
            "mltf_gateway.server.utils.decode", side_effect=fake_jwt_decode
        )
        self.decode_patch.start()

        self.app = create_app()
        # Unhandled view exceptions must surface as 500 responses to the
        # test client so the error-path counter assertion can see them.
        self.app.config["PROPAGATE_EXCEPTIONS"] = False
        self.client = self.app.test_client()
        self.auth = {"Authorization": f"Bearer {FAKE_TOKEN}"}

    def tearDown(self):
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
            "MLFLOW_TRACKING_URI",
            "SECRET_KEY",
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

    def scrape(self):
        response = self.client.get("/metrics")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/plain", response.headers["Content-Type"])
        return response.get_data(as_text=True)

    # ---- /metrics itself ------------------------------------------------

    def test_metrics_is_public_and_serves_red_metrics(self):
        # No Authorization header anywhere in this request: a scraper must
        # not need credentials.
        self.client.get("/api/config")  # generate some traffic to report on
        body = self.scrape()

        # Rate / duration / error families from prometheus-flask-exporter.
        self.assertIn("flask_http_request_total", body)
        self.assertIn("flask_http_request_duration_seconds", body)
        self.assertIn("flask_http_request_exceptions_total", body)
        # The app-level counter is part of the same endpoint.
        self.assertIn("mltf_job_submissions_total", body)

    def test_red_metrics_are_per_route(self):
        self.client.get("/api/config")
        body = self.scrape()
        # The duration histogram carries the per-route path label, which is
        # what makes rate/error/duration computable per route.
        self.assertRegex(
            body, r'flask_http_request_duration_seconds_count\{[^}]*path="/api/config"'
        )

    def test_metrics_unaffected_by_auth_failure(self):
        # An unauthenticated /api/job probe (401) must not break the
        # endpoint nor require auth on the scrape.
        unauth = self.client.post("/api/job", data=submit_form())
        self.assertEqual(unauth.status_code, 401)
        body = self.scrape()
        self.assertIn("mltf_job_submissions_total", body)

    # ---- job-submission counter ------------------------------------------

    def test_accepted_submission_increments_counter(self):
        before = counter_value("accepted", "local")
        executor = self.app.extensions["mltf_gateway"]
        with mock.patch.object(
            executor, "enqueue_run_client", return_value=RunReference("metrics-test-id")
        ):
            response = self.client.post(
                "/api/job", data=submit_form(), headers=self.auth
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(counter_value("accepted", "local"), before + 1)

        body = self.scrape()
        self.assertRegex(
            body, r'mltf_job_submissions_total\{[^}]*outcome="accepted"[^}]*\}'
        )

    def test_enqueue_failure_increments_error_counter(self):
        before = counter_value("error", "local")
        executor = self.app.extensions["mltf_gateway"]
        with mock.patch.object(
            executor, "enqueue_run_client", side_effect=RuntimeError("boom")
        ):
            response = self.client.post(
                "/api/job", data=submit_form(), headers=self.auth
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(counter_value("error", "local"), before + 1)

    def test_unauthenticated_submit_does_not_count(self):
        accepted_before = counter_value("accepted", "local")
        error_before = counter_value("error", "local")
        response = self.client.post("/api/job", data=submit_form())
        self.assertEqual(response.status_code, 401)
        self.assertEqual(counter_value("accepted", "local"), accepted_before)
        self.assertEqual(counter_value("error", "local"), error_before)


if __name__ == "__main__":
    unittest.main()
