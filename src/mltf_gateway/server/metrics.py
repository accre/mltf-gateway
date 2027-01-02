"""Process-wide custom metrics for the gateway API surface."""

from prometheus_client import Counter

# Counts requests that reached job enqueue, by outcome; malformed-form 4xx
# rejects never reach enqueue and stay visible via the RED status series.
JOB_SUBMISSIONS = Counter(
    "mltf_gateway_job_submissions_total",
    "Jobs submitted through the gateway API, by outcome.",
    ["outcome"],
)
