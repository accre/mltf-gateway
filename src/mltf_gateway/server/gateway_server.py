from __future__ import annotations

import functools
import logging
import os
import pickle
import shlex
import tempfile
import time
import uuid

from mltf_gateway.data_classes import (
    MovableFileReference,
    RunReference,
    GatewayRunDescription,
)
from mltf_gateway.executors.base import get_script, ExecutorBase
from mltf_gateway.executors.local_executor import LocalExecutor
from mltf_gateway.executors.slurm_executor import SLURMExecutor
from mltf_gateway.executors.ssam_executor import SSAMExecutor
from mltf_gateway.server.extensions import db
from mltf_gateway.submitted_runs.server_task import (
    TaskDescription,
)
from mltf_gateway.utils import get_tracking_uri

DEBUG = False
log = logging.getLogger(__name__)

# Very simple persistence for now, can be shoved into SQLite or similar later
RUN_DATABASE = "gateway_run_db.pkl"

# A run in one of these states will never change again
TERMINAL_STATUSES = {"FINISHED", "FAILED", "KILLED", "CANCELLED"}

# Defaults for the bounded GET /api/wait/<gateway_id> endpoint: waiting blocks
# a WSGI worker, so the hard ceiling stays under the worker timeout.
DEFAULT_WAIT_TIMEOUT_SECONDS = 240.0
WAIT_TIMEOUT_CEILING_SECONDS = 300.0
DEFAULT_WAIT_POLL_INTERVAL_SECONDS = 2.0


def _env_float(name, default):
    """Read a float env override, falling back to default on unset/garbage."""
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def persist_runs(runs):
    with open(RUN_DATABASE, "wb") as f:
        pickle.dump(runs, f)


def unpersist_runs():
    try:
        with open(RUN_DATABASE, "rb") as f:
            return pickle.load(f)
    except:
        pass
    return []


def return_id_decorator(f):
    """
    Helper wrapper to take a function which returns a SubmittedRun
    and converts to return a RunReference
    """

    @functools.wraps(f)
    def wrapper(self: "GatewayServer", *args, **kwargs):
        ret = f(self, *args, **kwargs)
        return self.run_to_reference(ret)

    return wrapper


class GatewayServer:
    """
    Implements functionality which accepts Projects from user and executes
    them via plugabble executors
    """

    runs: list[TaskDescription]

    def __init__(
        self,
        *,
        executor_name: str = "local",
        executor: ExecutorBase = None,
        inside_script="",
        outside_script="",
        tracking_server="",
    ):
        if executor:
            self.executor = executor
            # A hand-built executor has no name; use its class so metrics
            # still carry a meaningful executor label.
            self.executor_name = type(executor).__name__
        else:
            self.executor_name = executor_name
            if executor_name == "local":
                self.executor = LocalExecutor()
            elif executor_name == "slurm":
                self.executor = SLURMExecutor()
            elif executor_name == "ssam":
                self.executor = SSAMExecutor()
            else:
                raise ValueError(f"Unknown executor: {executor_name}")
        self.inside_script = inside_script or "inside.sh"
        self.outside_script = outside_script or "outside.sh"
        self.tracking_server = tracking_server or get_tracking_uri()

    def get_health(self):
        if hasattr(self.executor, "get_health"):
            return self.executor.get_health()
        else:
            return {}

    def list(self, list_all, user_subject):
        """
        Returns runs this server is aware of belonging to a given user_subject
        :param list_all: if true, return all jobs regardless if they've been completed/cancelled
        :param user_subject: subject of the user doing the querying
        :return: list of GatewaySubmittedRun
        """
        ret = []
        runs = db.select(TaskDescription).where(
            TaskDescription.user_subject == user_subject
        )
        if not list_all:
            runs = runs.where(TaskDescription.status != "CANCELLED")

        for r in db.session.scalars(runs):
            ret.append(r.to_client_json())

        return ret

    def reference_to_run(self, ref: RunReference) -> TaskDescription:
        """
        We store/persist run information within GatewayServer, but we shouldn't bother the client with those details.
        Instead, give the client an (opaque) integer reference to the run object
        :param ref: Integer reference to the run
        :return: GatewaySubmittedRun referred to by reference
        """
        query = db.select(TaskDescription).where(
            TaskDescription.gateway_id == ref.gateway_id
        )
        ret = db.session.scalar(query)
        if ret:
            return ret
        raise IndexError()

    # def runid_to_reference(self, run_id: int):
    #     for run in self.runs:
    #         if run.gateway_id == run_id:
    #             return run
    #     raise IndexError()

    def run_to_reference(self, run: TaskDescription) -> RunReference:
        """
        See reference_to_run. This is the opposite
        :param run: GatewaySubmittedRun object
        :return: Integer reference to run
        """
        return RunReference(run.gateway_id)

    def wait(self, run_ref):
        """
        Waits for a specified run to complete execution
        :param run_ref: Integer reference to run
        :return: Was the task successful
        """
        return self.reference_to_run(run_ref).submitted_run.wait()

    def get_status(self, run_ref, user_subject):
        """
        Get execution status of a run
        :param run_ref: Integer reference to run
        :return: Status
        """
        return self.reference_to_run(run_ref).submitted_run.get_status()

    def show(self, run_id: str, user_subject):
        """Get the status of a run."""
        run_ref = RunReference(run_id)
        return self.get_status(run_ref, user_subject)

    def _resolve_run(self, gateway_id: str, user_subject):
        """
        Shared lookup for the status/wait endpoints.
        :return: (run, None) on success, (None, (error_payload, status_code))
            for unknown jobs (404) and other users' jobs (403)
        """
        run_ref = RunReference(gateway_id)
        try:
            run = self.reference_to_run(run_ref)
        except IndexError:
            return None, ({"error": f"Run with ID '{gateway_id}' not found."}, 404)
        if not run.can_read(user_subject):
            return None, ({"error": "Forbidden"}, 403)
        return run, None

    def run_status(self, gateway_id: str, user_subject):
        """
        Live status of a single job, keyed by the gateway_id handed out at
        submission. Polls the executor through the stored submitted_run
        handle and persists the refreshed status, since nothing else keeps
        TaskDescription.status current after submission.
        :return: (payload, status_code) tuple, like show_details/delete
        """
        run, error = self._resolve_run(gateway_id, user_subject)
        if error:
            return error

        run.update_status_from_submitted_run()
        db.session.commit()

        payload = run.to_client_json()
        payload["status"] = run.status
        return payload, 200

    def wait_for_run(
        self, gateway_id: str, user_subject, timeout=None, poll_interval=None
    ):
        """
        Bounded, polling counterpart to wait(): blocks until the job reaches
        a terminal state (see TERMINAL_STATUSES) or the timeout expires.
        Deliberately never calls the executor's unbounded submitted_run.wait()
        so a single request cannot outlive the WSGI worker timeout.

        Timeout expiry is not an error: the current status comes back with a
        200 and timed_out=True, and the caller can re-issue to keep waiting.
        The job is resolved once and polled through the same in-memory handle
        (committing mid-loop would expire it and re-hydrate from the blob).
        :param timeout: seconds to block; defaults to MLTF_WAIT_TIMEOUT_SECONDS
            or DEFAULT_WAIT_TIMEOUT_SECONDS, clamped to the worker-safe ceiling
        :param poll_interval: seconds between status checks; defaults to
            MLTF_WAIT_POLL_INTERVAL_SECONDS
        :return: (payload, status_code) tuple
        """
        if timeout is None:
            timeout = _env_float(
                "MLTF_WAIT_TIMEOUT_SECONDS", DEFAULT_WAIT_TIMEOUT_SECONDS
            )
        timeout = max(0.0, min(float(timeout), WAIT_TIMEOUT_CEILING_SECONDS))
        if poll_interval is None:
            poll_interval = _env_float(
                "MLTF_WAIT_POLL_INTERVAL_SECONDS", DEFAULT_WAIT_POLL_INTERVAL_SECONDS
            )
        poll_interval = max(0.05, min(float(poll_interval), 30.0))

        run, error = self._resolve_run(gateway_id, user_subject)
        if error:
            return error

        deadline = time.monotonic() + timeout
        while True:
            run.update_status_from_submitted_run()
            payload = run.to_client_json()
            payload["status"] = run.status
            terminal = payload["status"] in TERMINAL_STATUSES
            if terminal or time.monotonic() >= deadline:
                payload["timed_out"] = not terminal
                payload["wait_timeout_seconds"] = timeout
                db.session.commit()
                return payload, 200
            time.sleep(poll_interval)

    def show_details(self, run_id: str, user_subject, show_logs: bool):
        """Get details of a run."""
        run_ref = RunReference(run_id)
        try:
            run = self.reference_to_run(run_ref)
        except IndexError:
            return {"error": f"Run with ID '{run_id}' not found."}, 404

        submitted_run = run.submitted_run
        if hasattr(submitted_run, "get_run_details"):
            details = submitted_run.get_run_details(show_logs)
        else:
            # Fallback for other run types
            status = submitted_run.get_status()
            details = {"status": status}

        if isinstance(details, dict):
            details["name"] = run.name
        return details

    def delete(self, run_id: str, user_subject):
        """Delete a run."""
        run_ref = RunReference(run_id)
        try:
            run_to_delete = self.reference_to_run(run_ref)
        except IndexError:
            return {"error": f"Run with ID '{run_id}' not found."}, 404
        run_to_delete.raise_can_write(user_subject)
        run_to_delete.submitted_run.cancel()
        run_to_delete.status = "CANCELLED"
        db.session.commit()

        return {"run_id": run_id, "message": "Job deleted successfully"}

    def enqueue_run(
        self,
        run_id,
        tarball_path,
        entry_point,
        params,
        backend_config,
        tracking_uri,
        experiment_id,
        user_subj,
        runtime_token,
        name="",
    ):
        """
        Takes the user request, then submits to a job backend on their behalf (either local or SLURM)

        :param tarball_path: Path to the users' sandbox
        :param entry_point: Entry point to execute (from MLProject config)
        :param params: Parameters to pass to task (from MLProject config)
        :param backend_config: MLTF backend config, hardware requests, etc.. (from MLProject config)
        :param tracking_uri: What URI to use to send MLFlow logging (from client env if provided, default set otherwise)
        :param experiment_id: What experiment to group this run under (from client if provided)
        :param user_subj: Subject of the user submitting task (string) (from REST layer)
        :param runtime_token: Token to be passed to the job during execution (string)
        :param name: Optional user-provided display name for the task (string)
        :return: A SubmittedRun describing the asynchronously-running task
        """
        if tracking_uri.startswith("file:"):
            log.warning(f"Overriding tracking server")
            tracking_uri = self.tracking_server

        run_desc = GatewayRunDescription(
            run_id,
            tarball_path,
            entry_point,
            params,
            backend_config,
            tracking_uri,
            experiment_id,
            user_subj,
            name,
        )

        # FIXME generate command line and environment source script and pass here
        exec_context = self.get_execution_snippet(
            run_desc,
            self.inside_script,
            self.outside_script,
            runtime_token,
        )

        gateway_id = str(uuid.uuid1())
        async_req = self.executor.run_context_async(exec_context, run_desc, gateway_id)
        run = TaskDescription(run_desc, async_req, gateway_id)
        run.status = "SCHEDULED"
        db.session.add(run)
        db.session.commit()
        return run

    # See docs for RunReference for an explanation
    enqueue_run_client = return_id_decorator(enqueue_run)

    def get_execution_snippet(
        self,
        run_desc,
        inside_script="inside.sh",
        outside_script="outside.sh",
        runtime_token=None,
    ):
        """
        :param run_desc: Descriptor provided by MLFlow
        :param inside_script: Script to run inside the container
        :param outside_script: Script which executes the container, passing control to the inside_script
        :param runtime_token: User token which will be used to talk to tracking server
        :param tracking_uri: Tracking server the job should speak to
        :return: what to run - list of files, then a list of lists for command lines
        """
        input_files = {
            "outside.sh": MovableFileReference(get_script(outside_script)),
            "inside.sh": MovableFileReference(get_script(inside_script)),
            "client-tarball": MovableFileReference(run_desc.tarball_path),
        }

        # Will be sourced at the beginning of inside.sh to set up environment variables
        # We need to do this as late as possible so the token isn't visible in
        # (e.g.) the command line args
        tracking_uri = run_desc.tracking_uri
        if not tracking_uri:
            raise RuntimeError("Need to provide a tracking URI")

        env_vars = [f"export MLFLOW_TRACKING_URI={shlex.quote(tracking_uri)}"]
        env_vars.append(f"export MLFLOW_ENABLE_SYSTEM_METRICS_LOGGING=true")

        if run_desc.run_id not in ("", "UNKNOWN"):
            env_vars.append(f"export MLFLOW_RUN_ID={shlex.quote(run_desc.run_id)}")
        if runtime_token:
            env_vars.append(
                f"export MLFLOW_TRACKING_TOKEN={shlex.quote(runtime_token)}"
            )

        with tempfile.NamedTemporaryFile(delete=False) as f:
            input_files["mltf_env.sh"] = MovableFileReference(f.name)
            for x in env_vars:
                f.write(x.encode("utf-8"))
                f.write("\n".encode("utf-8"))
            f.flush()
            f.close()

        with tempfile.NamedTemporaryFile(delete=False) as f:
            input_files["mltf_cmd.sh"] = MovableFileReference(f.name)
            cmdline = ""
            if run_desc.run_id not in ("", "UNKNOWN"):
                cmdline += f" --run-id {shlex.quote(run_desc.run_id)}"
            if cmdline:
                f.write(cmdline.encode("utf-8"))
                f.write("\n".encode("utf-8"))
                f.flush()
                f.close()
            else:
                f.close()
                del input_files["mltf_cmd.sh"]
                os.remove(f.name)

        cmdline = [
            "/bin/bash",
            input_files["outside.sh"],
            "-i",
            input_files["inside.sh"],
            "-t",
            input_files["client-tarball"],
            "-s",
            input_files["mltf_env.sh"],
        ]
        if "mltf_cmd.sh" in input_files:
            cmdline.extend(["-c", input_files["mltf_cmd.sh"]])

        all_lines = cmdline

        return {"commands": all_lines, "files": input_files}
