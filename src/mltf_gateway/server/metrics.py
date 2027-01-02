"""
Prometheus instrumentation beyond the automatic HTTP RED metrics that
prometheus-flask-exporter serves at /metrics.

Counters defined here land on prometheus_client's default registry, which is
exactly what PrometheusMetrics serves — adding a metric in this module is
enough to make it show up at /metrics, no further wiring required.
"""

from prometheus_client import REGISTRY, CollectorRegistry, Counter


class _DefaultRegistryExporter:
    """
    Adapter that exposes prometheus_client's default registry through any
    other registry (collect() is the registered-collector protocol). Lets a
    per-application /metrics registry still serve this module's counters and
    the built-in process/python collectors.
    """

    def collect(self):
        yield from REGISTRY.collect()


def new_metrics_registry():
    """
    Build the /metrics registry for one Flask application instance.

    Each create_app() call gets a private CollectorRegistry so repeated
    applications in one process (the test-suite pattern) never collide on
    metric names and each app's scrape reflects that app's own traffic.
    """
    registry = CollectorRegistry()
    registry.register(_DefaultRegistryExporter())
    return registry


# Job submissions that reached the submit handler, labelled by:
#   outcome  -- "accepted": enqueued with the executor and persisted as a run;
#               "error": request parsing or enqueue failed (HTTP RED metrics
#               and the response body carry the specifics).
#   executor -- the executor the gateway was configured with (e.g. "ssam").
JOB_SUBMISSIONS_TOTAL = Counter(
    "mltf_job_submissions_total",
    "Gateway job submissions by outcome and executor",
    ["outcome", "executor"],
)
