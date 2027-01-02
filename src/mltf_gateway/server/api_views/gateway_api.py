import json
import tempfile

from flask import Blueprint, jsonify, g, request, current_app

from ..metrics import JOB_SUBMISSIONS_TOTAL
from ..utils import require_oauth_token

gateway_api_bp = Blueprint("gateway_api", __name__)


@gateway_api_bp.route("/securedata")
@require_oauth_token
def secure_data():
    return jsonify(
        {
            "message": "Hello",
            "email": g.user["email"],
            "username": g.user["username"],
            "sub": g.user["sub"],
            "runtime_token": g.user["runtime_token"],
        }
    )


@gateway_api_bp.route("/job", methods=["POST"])
@require_oauth_token
def submit():
    """
    Submit a new job to the gateway server
    Expects a multipart/form-data request with the following fields:
        - tarball: The tarball file containing the MLflow project
        - entry_point: The entry point to run
        - params: JSON string of parameters for the entry point
        - backend_config: JSON string of backend configuration
        - tracking_uri: The MLflow tracking URI
        - experiment_id: The MLflow experiment ID
        - name: (optional) user-provided display name for the job
    Returns:
        JSON response with job reference details
    """
    executor = current_app.extensions["mltf_gateway"]
    outcome = "error"
    try:
        run_id = request.form["run_id"]
        tarball = request.files["tarball"]
        entry_point = request.form["entry_point"]
        params = json.loads(request.form["params"])
        backend_config = json.loads(request.form["backend_config"])
        tracking_uri = request.form["tracking_uri"]
        experiment_id = request.form["experiment_id"]
        name = request.form.get("name", "")
        user_subj = g.user["sub"]
        runtime_token = g.user["runtime_token"]

        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tarball.save(tmp.name)
            run_reference = executor.enqueue_run_client(
                run_id=run_id,
                tarball_path=tmp.name,
                entry_point=entry_point,
                params=params,
                backend_config=backend_config,
                tracking_uri=tracking_uri,
                experiment_id=experiment_id,
                user_subj=user_subj,
                runtime_token=runtime_token,
                name=name,
            )
        outcome = "accepted"
        return jsonify(run_reference.__dict__)
    finally:
        # Every authenticated submission attempt is counted exactly once;
        # HTTP RED metrics already cover unauthenticated rejections (401).
        JOB_SUBMISSIONS_TOTAL.labels(
            outcome=outcome, executor=executor.executor_name
        ).inc()


@gateway_api_bp.route("/jobs", methods=["GET"])
@require_oauth_token
def list_jobs():
    executor = current_app.extensions["mltf_gateway"]
    jobs = executor.list(list_all=True, user_subject=g.user["sub"])
    return jsonify(jobs), 200


@gateway_api_bp.route("/jobs/<job_id>", methods=["GET"])
@require_oauth_token
def show_job(job_id):
    executor = current_app.extensions["mltf_gateway"]
    show_logs = request.args.get("show_logs", "false").lower() == "true"
    details = executor.show_details(
        job_id, show_logs=show_logs, user_subject=g.user["sub"]
    )
    if isinstance(details, tuple) and len(details) == 2:
        response, status_code = details
        return jsonify(response), status_code

    return jsonify(details), 200


@gateway_api_bp.route("/jobs/<job_id>", methods=["DELETE"])
@require_oauth_token
def delete_job(job_id):
    executor = current_app.extensions["mltf_gateway"]
    result = executor.delete(job_id, user_subject=g.user["sub"])
    if isinstance(result, tuple) and len(result) == 2:
        response, status_code = result
        return jsonify(response), status_code
    else:
        return jsonify(result), 200


@gateway_api_bp.route("/status/<gateway_id>", methods=["GET"])
@require_oauth_token
def job_status(gateway_id):
    """
    Current status of a single job, keyed by the gateway_id returned at
    submission. Checks the executor and persists the refreshed status.
    Returns 404 if the job is unknown and 403 if it belongs to another user.
    """
    executor = current_app.extensions["mltf_gateway"]
    response, status_code = executor.run_status(gateway_id, user_subject=g.user["sub"])
    return jsonify(response), status_code


@gateway_api_bp.route("/wait/<gateway_id>", methods=["GET"])
@require_oauth_token
def wait_for_job(gateway_id):
    """
    Block until the job reaches a terminal state (FINISHED, FAILED, KILLED,
    CANCELLED) or the server-side wait timeout expires, then return its
    current status. Expiry is not an error: the response is a 200 carrying
    timed_out=true and the caller can re-issue the request to keep waiting.
    Optional ?timeout=<seconds> overrides the server default
    (MLTF_WAIT_TIMEOUT_SECONDS), always clamped below the WSGI worker timeout.
    """
    executor = current_app.extensions["mltf_gateway"]
    timeout = request.args.get("timeout", type=float)
    response, status_code = executor.wait_for_run(
        gateway_id, user_subject=g.user["sub"], timeout=timeout
    )
    return jsonify(response), status_code
