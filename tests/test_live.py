"""Live tests: install the chart with its own Postgres, Redis and RabbitMQ in a throwaway namespace.

    python -m pytest tests -m live -x

By default the chart's own values are used, so the pods run the published ghcr.io image (amd64), as
in Codespaces. On an arm64 cluster without amd64 emulation, build the image into the cluster
(`minikube image build -t devops-interview:dev .`) and set LIVE_VALUES=chart/values-local.yaml.
Covers the install, `helm test`, the increment/aggregate round trip (also under /api/v1), and split
queues, the one behaviour (a later --queues overriding celery.sh's) that only a live worker can show.
"""

import json

import pytest

from conftest import CHART, LIVE_VALUES, ROOT, run, wait_for

pytestmark = pytest.mark.live

RELEASE = "t"
API = f"{RELEASE}-devops-interview-api"
WORKER = f"{RELEASE}-devops-interview-worker"
SECRET = f"{RELEASE}-devops-interview"
CLIENT = "client"


class Cluster:
    def __init__(self, ns):
        self.ns = ns

    def kubectl(self, *args, check=True, input=None, timeout=300):
        return run(["kubectl", "-n", self.ns, *args], check=check, input=input, timeout=timeout)

    def json(self, *args):
        return json.loads(self.kubectl("get", *args, "-o", "json").stdout)

    def helm(self, *args, timeout=600):
        return run(["helm", *args, "-n", self.ns], timeout=timeout)

    def install_or_upgrade(self, *sets):
        # --reset-values: with no values given, helm upgrade would otherwise reuse the last
        # release's values, and "put it back" upgrades would silently keep the test settings.
        args = ["upgrade", "--install", RELEASE, CHART, "--reset-values", "--wait", "--timeout", "5m"]
        if LIVE_VALUES:
            args += ["-f", LIVE_VALUES]
        for s in sets:
            args += ["--set", s]
        out = self.helm(*args)
        self.settle()
        return out

    def settle(self):
        """helm --wait returns once the new pods are ready, which can be just before the old ones
        are marked for deletion. Wait until each Deployment has only its desired, ready pods."""
        for comp, deploy in (("api", API), ("worker", WORKER)):
            want = self.json(f"deploy/{deploy}")["spec"]["replicas"]

            def settled():
                pods = self.pods(comp)
                return len(pods) == want and all(
                    cs["ready"] for p in pods for cs in p["status"].get("containerStatuses", [])
                )

            wait_for(settled, timeout=180, interval=2, what=f"{deploy} settled at {want} pods")

    # -- pods
    def pods(self, component):
        items = self.json("pods", "-l", f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/component={component}")["items"]
        # Skip pods on their way out and finished helm-test pods (they carry no component label anyway).
        return [p for p in items if not p["metadata"].get("deletionTimestamp") and p["status"].get("phase") == "Running"]

    def pod_name(self, component):
        return self.pods(component)[0]["metadata"]["name"]

    def restarts(self, component):
        return {
            p["metadata"]["name"]: sum(cs["restartCount"] for cs in p["status"].get("containerStatuses", []))
            for p in self.pods(component)
        }

    def exec(self, target, *cmd, check=True, timeout=120):
        return self.kubectl("exec", target, "--", *cmd, check=check, timeout=timeout)

    # -- app traffic, from inside the cluster
    def post(self, path, timeout=10):
        out = self.exec(
            CLIENT, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", str(timeout),
            "-X", "POST", f"http://{API}{path}", check=False, timeout=timeout + 30,
        ).stdout.strip()
        return out

    def redis(self, *cmd, db=0):
        return self.exec("deploy/redis", "redis-cli", "-n", str(db), *cmd).stdout.strip()

    def rows(self):
        out = self.exec(
            "deploy/postgres", "psql", "-U", "tagup", "-d", "postgres", "-tAc",
            "select id, count from page_views order by id",
        ).stdout
        return [tuple(map(int, line.split("|"))) for line in out.split()]

    def count_round_trip(self, n, prefix="", db=0):
        """n increments then one aggregate must store exactly one new row with count n."""
        self.redis("del", "page_views", db=db)
        before = self.rows()
        for _ in range(n):
            assert self.post(f"{prefix}/increment") == "200"
        wait_for(lambda: self.redis("get", "page_views", db=db) == str(n), timeout=60, what=f"redis page_views == {n}")
        assert self.post(f"{prefix}/aggregate") == "200"
        new = wait_for(lambda: self.rows()[len(before):], timeout=60, what="new page_views row")
        assert [count for _, count in new] == [n]
        wait_for(lambda: self.redis("get", "page_views", db=db) == "", timeout=30, what="redis key cleared")

    def celery(self, *args):
        pod = self.pod_name("worker")
        return self.exec(pod, "sh", "-c", 'celery -A interview.worker ' + " ".join(args)).stdout


def provision(c):
    """What `make provision` does (kubectl apply manifests/), but into this namespace only."""
    for manifest in sorted((ROOT / "manifests").glob("*.yaml")):
        c.kubectl("apply", "-f", manifest)


def wait_for_backing_services(c):
    for d in ("postgres", "redis", "rabbitmq"):
        c.kubectl("rollout", "status", f"deploy/{d}", "--timeout=180s")
    c.kubectl("wait", "--for=condition=complete", "job/postgres-page-views-table", "--timeout=180s")
    # RabbitMQ has no readiness probe in manifests/, so wait for AMQP to actually answer.
    wait_for(
        lambda: c.exec("deploy/rabbitmq", "rabbitmq-diagnostics", "-q", "check_port_connectivity", check=False).returncode == 0,
        timeout=120, interval=3, what="rabbitmq listening",
    )


def start_client(c):
    c.kubectl(
        "run", CLIENT, "--image=curlimages/curl:8.11.1", "--restart=Never",
        # Exit on SIGTERM (a bare `sleep` as PID 1 ignores it), so namespace teardown is quick.
        "--command", "--", "sh", "-c", "trap 'exit 0' TERM; sleep infinity & wait",
    )
    c.kubectl("wait", "--for=condition=Ready", f"pod/{CLIENT}", "--timeout=120s")


@pytest.fixture(scope="module")
def k(test_namespace):
    c = Cluster(test_namespace)
    provision(c)
    wait_for_backing_services(c)
    start_client(c)
    c.install_or_upgrade()
    return c


def test_install_is_healthy(k):
    for comp, want in (("api", 2), ("worker", 1)):
        pods = k.pods(comp)
        assert len(pods) == want
        for p in pods:
            assert all(cs["ready"] for cs in p["status"]["containerStatuses"])
    assert all(v == 0 for v in {**k.restarts("api"), **k.restarts("worker")}.values())


def test_helm_test_passes(k):
    out = k.helm("test", RELEASE).stdout
    assert "Phase:          Succeeded" in out


def test_increment_then_aggregate(k):
    k.count_round_trip(3)


def test_under_the_api_v1_prefix(k):
    k.count_round_trip(2, prefix="/api/v1")


def test_split_queues_are_consumed(k):
    try:
        k.install_or_upgrade("queues.increment=inc-q", "queues.aggregate=agg-q")
        out = k.celery("inspect", "active_queues", "-j", '--destination "celery@${HOSTNAME}"', "--timeout", "10")
        doc = json.loads(out[out.index("{"):])
        queues = {q["name"] for node in doc.values() for q in node}
        # The chart's --queues must replace celery.sh's hard-coded `--queues default`.
        assert queues == {"inc-q", "agg-q"}
        api_env = k.exec(k.pod_name("api"), "env").stdout
        assert "INCREMENT_QUEUE=inc-q" in api_env and "AGGREGATE_QUEUE=agg-q" in api_env
        k.count_round_trip(4)
        listed = k.exec("deploy/rabbitmq", "rabbitmqctl", "-q", "list_queues", "name", "consumers").stdout
        consumers = dict(line.split()[:2] for line in listed.splitlines() if line.strip() and not line.startswith("name"))
        assert consumers.get("inc-q") == "1" and consumers.get("agg-q") == "1"
    finally:
        k.install_or_upgrade()
    out = k.celery("inspect", "active_queues", "-j", '--destination "celery@${HOSTNAME}"', "--timeout", "10")
    assert {q["name"] for node in json.loads(out[out.index("{"):]).values() for q in node} == {"default"}
