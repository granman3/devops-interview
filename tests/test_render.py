"""Render-level tests: `helm lint`, `helm template` output, and server-side dry runs.

Run offline:      python -m pytest tests -m "not cluster and not live"
With a cluster:   python -m pytest tests -m "not live"
"""

import base64
import json
import re

import pytest

from conftest import (
    APP_PYTHON,
    CHART,
    ROOT,
    LOCAL_VALUES,
    env_map,
    render,
    run,
    values_file,
)

LONG_RELEASE = "r" * 53  # Helm's maximum release name length

# (release, values, extra values files). Every scenario must lint and pass a server dry run.
SCENARIOS = {
    "defaults": ("app", {}, ()),
    "local": ("app", {}, (LOCAL_VALUES,)),
    "existing-secret": ("app", {"existingSecret": "my-secret"}, ()),
    "split-queues": ("app", {"queues": {"increment": "inc", "aggregate": "agg"}}, ()),
    "single-replica": ("app", {"api": {"replicas": 1}}, ()),
    "nodeport": ("app", {"api": {"service": {"type": "NodePort", "port": 8080}}}, ()),
    "loadbalancer": ("app", {"api": {"service": {"type": "LoadBalancer"}}}, ()),
    "no-pdb": ("app", {"api": {"podDisruptionBudget": {"enabled": False}}}, ()),
    "no-serviceaccount": ("app", {"serviceAccount": {"create": False}}, ()),
    "named-serviceaccount": ("app", {"serviceAccount": {"name": "custom-sa"}}, ()),
    "ingress-bare": ("app", {"ingress": {"enabled": True}}, ()),
    "ingress-full": (
        "app",
        {
            "ingress": {
                "enabled": True,
                "className": "nginx",
                "host": "api.example.com",
                "annotations": {"a.example.com/x": "some-value"},
                "tls": [{"secretName": "api-tls", "hosts": ["api.example.com"]}],
            }
        },
        (),
    ),
    "extra-env": ("app", {"extraEnv": {"FOO": "bar", "NUM": 5, "FLAG": True}}, ()),
    "name-overrides": ("app", {"nameOverride": "short", "fullnameOverride": "custom-name"}, ()),
    "release-contains-chart-name": ("devops-interview-prod", {}, ()),
    "long-release-name": (LONG_RELEASE, {"ingress": {"enabled": True}}, ()),
    "pinned-tag": ("app", {"image": {"tag": "1.2.3", "pullPolicy": "IfNotPresent"}}, ()),
    "pull-secrets": ("app", {"imagePullSecrets": [{"name": "regcred"}]}, ()),
    "scheduling": (
        "app",
        {
            "api": {
                "nodeSelector": {"kubernetes.io/os": "linux"},
                "tolerations": [{"key": "k", "operator": "Exists", "effect": "NoSchedule"}],
            },
            "worker": {
                "affinity": {
                    "nodeAffinity": {
                        "requiredDuringSchedulingIgnoredDuringExecution": {
                            "nodeSelectorTerms": [
                                {
                                    "matchExpressions": [
                                        {
                                            "key": "kubernetes.io/arch",
                                            "operator": "In",
                                            "values": ["arm64", "amd64"],
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                }
            },
        },
        (),
    ),
    "special-passwords": (
        "app",
        {
            "postgres": {"user": "us er", "password": "p w+x@y:z/#%?&"},
            "rabbitmq": {"user": "mq user", "password": "p w+x@y:z/#%?&", "vhost": "/"},
        },
        (),
    ),
}


def scenario(name):
    release, values, files = SCENARIOS[name]
    return render(values, release=release, files=files)


def is_subset(small, big):
    return all(big.get(k) == v for k, v in small.items())


# ---------------------------------------------------------------------------- lint + dry run


@pytest.mark.parametrize("name", SCENARIOS)
def test_lint_strict(name):
    release, values, files = SCENARIOS[name]
    with values_file(values) as path:
        args = ["helm", "lint", "--strict", CHART]
        for f in files:
            args += ["-f", f]
        run(args + ["-f", path])


@pytest.mark.cluster
@pytest.mark.parametrize("name", SCENARIOS)
def test_server_side_dry_run(name, test_namespace):
    """The API server validates every rendered object (names, schemas, field types)."""
    release, values, files = SCENARIOS[name]
    text = render(values, release=release, namespace=test_namespace, files=files).text
    run(["kubectl", "apply", "--dry-run=server", "-n", test_namespace, "-f", "-"], input=text)


# ---------------------------------------------------------------------------- resources


def test_default_resource_set():
    m = scenario("defaults")
    assert m.kinds() == [
        "Deployment",
        "Deployment",
        "Pod",  # helm test hook
        "PodDisruptionBudget",
        "Secret",
        "Service",
        "ServiceAccount",
    ]


def test_toggles_remove_resources():
    assert "Secret" not in scenario("existing-secret").kinds()
    assert "PodDisruptionBudget" not in scenario("single-replica").kinds()
    assert "PodDisruptionBudget" not in scenario("no-pdb").kinds()
    assert "ServiceAccount" not in scenario("no-serviceaccount").kinds()
    assert "Ingress" in scenario("ingress-bare").kinds()


@pytest.mark.parametrize("name", SCENARIOS)
def test_names_are_valid_and_unique(name):
    """Every object name must be a DNS-1123 label (Services are capped at 63 chars)."""
    m = scenario(name)
    label = re.compile(r"^[a-z]([-a-z0-9]*[a-z0-9])?$")
    seen = set()
    for d in m.docs:
        n = d["metadata"]["name"]
        assert len(n) <= 63, f"{d['kind']} name too long ({len(n)}): {n}"
        assert label.match(n), f"{d['kind']} name not a DNS label: {n}"
        assert (d["kind"], n) not in seen, f"duplicate {d['kind']} {n}"
        seen.add((d["kind"], n))
    api = m.deployment("api")["metadata"]["name"]
    worker = m.deployment("worker")["metadata"]["name"]
    assert api != worker


def test_fullname_rules():
    m = scenario("defaults")
    assert m.deployment("api")["metadata"]["name"] == "app-devops-interview-api"
    # Release name that already contains the chart name is not doubled.
    m = scenario("release-contains-chart-name")
    assert m.deployment("api")["metadata"]["name"] == "devops-interview-prod-api"
    m = scenario("name-overrides")
    assert m.deployment("api")["metadata"]["name"] == "custom-name-api"
    assert m.one("Secret")["metadata"]["name"] == "custom-name"
    assert m.deployment("api")["metadata"]["labels"]["app.kubernetes.io/name"] == "short"


@pytest.mark.parametrize("name", SCENARIOS)
def test_standard_labels_everywhere(name):
    m = scenario(name)
    release = SCENARIOS[name][0]
    for d in m.docs:
        labels = d["metadata"]["labels"]
        for key in (
            "helm.sh/chart",
            "app.kubernetes.io/name",
            "app.kubernetes.io/instance",
            "app.kubernetes.io/version",
            "app.kubernetes.io/managed-by",
        ):
            assert key in labels, f"{d['kind']} {d['metadata']['name']} missing {key}"
        assert labels["app.kubernetes.io/instance"] == release


# ---------------------------------------------------------------------------- selectors


@pytest.mark.parametrize("name", ["defaults", "long-release-name", "name-overrides"])
def test_selectors_route_to_the_right_pods(name):
    m = scenario(name)
    api_labels = m.deployment("api")["spec"]["template"]["metadata"]["labels"]
    worker_labels = m.deployment("worker")["spec"]["template"]["metadata"]["labels"]

    for comp, labels in (("api", api_labels), ("worker", worker_labels)):
        sel = m.deployment(comp)["spec"]["selector"]["matchLabels"]
        assert is_subset(sel, labels), f"{comp} Deployment selector doesn't match its own pods"

    # Deployment selectors must not overlap, or the two ReplicaSets would fight over pods.
    assert not is_subset(m.deployment("api")["spec"]["selector"]["matchLabels"], worker_labels)
    assert not is_subset(m.deployment("worker")["spec"]["selector"]["matchLabels"], api_labels)

    svc_sel = m.one("Service")["spec"]["selector"]
    assert is_subset(svc_sel, api_labels), "Service doesn't select API pods"
    assert not is_subset(svc_sel, worker_labels), "Service also selects worker pods"

    pdb_sel = m.one("PodDisruptionBudget")["spec"]["selector"]["matchLabels"]
    assert is_subset(pdb_sel, api_labels)
    assert not is_subset(pdb_sel, worker_labels)


def test_selectors_exclude_mutable_labels():
    """Selectors are immutable: they must not include version or chart labels."""
    m = scenario("defaults")
    for d in m.all("Deployment"):
        sel = d["spec"]["selector"]["matchLabels"]
        assert "app.kubernetes.io/version" not in sel
        assert "helm.sh/chart" not in sel


# ---------------------------------------------------------------------------- image + args


def test_default_image_and_pull_policy():
    m = scenario("defaults")
    for comp in ("api", "worker"):
        c = m.container(comp)
        assert c["image"] == "ghcr.io/tagup-org/devops-interview:latest"
        assert "imagePullPolicy" not in c, "unset pullPolicy must let Kubernetes choose"
    assert m.deployment("api")["metadata"]["labels"]["app.kubernetes.io/version"] == "latest"


def test_local_values_image():
    m = scenario("local")
    for comp in ("api", "worker"):
        c = m.container(comp)
        assert c["image"] == "devops-interview:dev"
        assert c["imagePullPolicy"] == "Never"


def test_pinned_tag():
    m = scenario("pinned-tag")
    c = m.container("api")
    assert c["image"].endswith(":1.2.3")
    assert c["imagePullPolicy"] == "IfNotPresent"
    assert m.deployment("api")["metadata"]["labels"]["app.kubernetes.io/version"] == "1.2.3"


def test_version_label_is_valid_for_any_tag():
    tag = "1.2.3@sha256:" + "a" * 64
    m = render({"image": {"tag": tag}})
    assert m.container("api")["image"].endswith(":" + tag)
    label = m.deployment("api")["metadata"]["labels"]["app.kubernetes.io/version"]
    assert len(label) <= 63 and re.fullmatch(r"[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?", label), label


def test_image_pull_secrets():
    m = scenario("pull-secrets")
    for comp in ("api", "worker"):
        spec = m.deployment(comp)["spec"]["template"]["spec"]
        assert spec["imagePullSecrets"] == [{"name": "regcred"}]
    assert "imagePullSecrets" not in scenario("defaults").deployment("api")["spec"]["template"]["spec"]


def test_entrypoint_args():
    m = scenario("defaults")
    assert m.container("api")["args"] == ["api"]
    # Exactly the assignment's `docker run <image> api` / `docker run <image> celery`.
    assert m.container("worker")["args"] == ["celery"]
    assert "command" not in m.container("api"), "must not bypass the image entrypoint"
    assert "command" not in m.container("worker")


@pytest.mark.parametrize(
    "inc,agg,expected",
    [
        ("default", "default", None),
        ("inc", "agg", "inc,agg"),
        ("same", "same", "same"),
        ("default", "agg", "default,agg"),
    ],
)
def test_worker_consumes_every_api_queue(inc, agg, expected):
    m = render({"queues": {"increment": inc, "aggregate": agg}})
    want = ["celery"] if expected is None else ["celery", "--queues", expected]
    assert m.container("worker")["args"] == want
    for comp in ("api", "worker"):
        env = env_map(m.container(comp))
        assert env["INCREMENT_QUEUE"] == inc
        assert env["AGGREGATE_QUEUE"] == agg


def test_extra_env_values_are_strings():
    m = scenario("extra-env")
    for comp in ("api", "worker"):
        env = env_map(m.container(comp))
        assert env["FOO"] == "bar"
        assert env["NUM"] == "5"
        assert env["FLAG"] == "true"


@pytest.mark.parametrize(
    "name", ["INCREMENT_QUEUE", "AGGREGATE_QUEUE", "DATABASE_URI", "REDIS_URI", "CELERY_BROKER_URL"]
)
def test_extra_env_cannot_override_chart_settings(name):
    with pytest.raises(AssertionError, match=f"extraEnv.{name} is set by the chart"):
        render({"extraEnv": {name: "x"}})


# ---------------------------------------------------------------------------- secret


def secret_data(m):
    s = m.one("Secret")
    if "stringData" in s:
        return s["stringData"]
    return {k: base64.b64decode(v).decode() for k, v in s["data"].items()}


def test_default_connection_strings():
    data = secret_data(scenario("defaults"))
    assert data == {
        "DATABASE_URI": "postgresql+psycopg://tagup:tagup@postgres:5432/postgres",
        "REDIS_URI": "redis://redis:6379/0",
        "CELERY_BROKER_URL": "amqp://tagup:tagup@rabbitmq:5672/",
    }


def test_connection_strings_follow_values():
    m = render(
        {
            "postgres": {"host": "db.example", "port": 6543, "database": "app", "driver": "postgresql+psycopg"},
            "redis": {"host": "cache", "port": 6380, "db": 3},
            "rabbitmq": {"host": "mq", "port": 5673, "vhost": "prod"},
        }
    )
    data = secret_data(m)
    assert data["DATABASE_URI"] == "postgresql+psycopg://tagup:tagup@db.example:6543/app"
    assert data["REDIS_URI"] == "redis://cache:6380/3"
    assert data["CELERY_BROKER_URL"] == "amqp://tagup:tagup@mq:5673/prod"


def test_secret_wiring():
    m = scenario("defaults")
    name = m.one("Secret")["metadata"]["name"]
    for comp in ("api", "worker"):
        c = m.container(comp)
        assert c["envFrom"] == [{"secretRef": {"name": name}}]
        env = env_map(c)
        for key in ("DATABASE_URI", "REDIS_URI", "CELERY_BROKER_URL"):
            assert key not in env, f"{key} must come from the Secret, not plain env"
    assert "tagup:tagup" not in json.dumps(m.deployment("api")), "password leaked into pod spec"

    m = scenario("existing-secret")
    for comp in ("api", "worker"):
        assert m.container(comp)["envFrom"] == [{"secretRef": {"name": "my-secret"}}]


CREDENTIALS = [
    "tagup",
    "with space",
    "p+lus",
    "at@sign",
    "col:on",
    "sl/ash",
    "hash#",
    "per%cent",
    "q?uery&amp",
    "all of: @/#%?&+ =",
    "ünïcødé",
]


@pytest.mark.skipif(not APP_PYTHON.exists(), reason="needs the app's .venv (uv sync)")
@pytest.mark.parametrize("cred", CREDENTIALS)
def test_credentials_round_trip_through_the_app_parsers(cred):
    """Decode the rendered URIs with the same libraries the app uses (SQLAlchemy, kombu)."""
    m = render(
        {
            "postgres": {"user": cred, "password": cred},
            "rabbitmq": {"user": cred, "password": cred, "vhost": cred},
        }
    )
    data = secret_data(m)
    code = (
        "import json, sys\n"
        "from sqlalchemy.engine import make_url\n"
        "from kombu.connection import Connection\n"
        "d = json.load(sys.stdin)\n"
        "u = make_url(d['DATABASE_URI'])\n"
        "c = Connection(d['CELERY_BROKER_URL'])\n"
        "print(json.dumps([u.username, u.password, c.userid, c.password, c.virtual_host]))\n"
    )
    out = run([APP_PYTHON, "-c", code], input=json.dumps(data)).stdout
    assert json.loads(out) == [cred] * 5


@pytest.mark.skipif(not APP_PYTHON.exists(), reason="needs the app's .venv (uv sync)")
@pytest.mark.parametrize("vhost,expected", [("", "/"), ("/", "/"), ("prod", "prod")])
def test_vhost_parsing(vhost, expected):
    data = secret_data(render({"rabbitmq": {"vhost": vhost}}))
    code = (
        "import sys\nfrom kombu.connection import Connection\n"
        "print(Connection(sys.stdin.read()).virtual_host)"
    )
    assert run([APP_PYTHON, "-c", code], input=data["CELERY_BROKER_URL"]).stdout.strip() == expected


def checksums(m):
    return {
        comp: m.deployment(comp)["spec"]["template"]["metadata"]["annotations"]["checksum/secret"]
        for comp in ("api", "worker")
    }


def test_secret_checksum_rolls_pods_on_connection_change():
    base = checksums(scenario("defaults"))
    assert base["api"] == base["worker"]
    changed = checksums(render({"postgres": {"password": "other"}}))
    assert changed["api"] != base["api"]
    assert changed["worker"] != base["worker"]
    # Unrelated changes don't roll pods through the checksum.
    same = checksums(render({"api": {"replicas": 5}}))
    assert same == base


# ---------------------------------------------------------------------------- pod security


@pytest.mark.parametrize("comp", ["api", "worker"])
def test_pod_security(comp):
    m = scenario("defaults")
    spec = m.deployment(comp)["spec"]["template"]["spec"]
    psc = spec["securityContext"]
    assert psc["runAsNonRoot"] is True
    assert psc["runAsUser"] == 10001
    assert psc["seccompProfile"] == {"type": "RuntimeDefault"}
    assert spec["automountServiceAccountToken"] is False

    csc = spec["containers"][0]["securityContext"]
    assert csc["allowPrivilegeEscalation"] is False
    assert csc["readOnlyRootFilesystem"] is True
    assert csc["capabilities"] == {"drop": ["ALL"]}

    mounts = {v["mountPath"]: v["name"] for v in spec["containers"][0]["volumeMounts"]}
    assert mounts.get("/tmp") == "tmp"
    assert {"name": "tmp", "emptyDir": {}} in spec["volumes"]


def test_service_account_wiring():
    m = scenario("defaults")
    sa = m.one("ServiceAccount")
    assert sa["automountServiceAccountToken"] is False
    for comp in ("api", "worker"):
        assert m.deployment(comp)["spec"]["template"]["spec"]["serviceAccountName"] == sa["metadata"]["name"]

    m = scenario("no-serviceaccount")
    assert m.deployment("api")["spec"]["template"]["spec"]["serviceAccountName"] == "default"

    m = scenario("named-serviceaccount")
    assert m.one("ServiceAccount")["metadata"]["name"] == "custom-sa"
    assert m.deployment("worker")["spec"]["template"]["spec"]["serviceAccountName"] == "custom-sa"


def test_resources_set():
    m = scenario("defaults")
    for comp in ("api", "worker"):
        r = m.container(comp)["resources"]
        assert r["requests"]["cpu"] and r["requests"]["memory"]
        assert r["limits"]["memory"]


# ---------------------------------------------------------------------------- api networking


def test_service_targets_the_container_port():
    m = scenario("defaults")
    svc = m.one("Service")
    assert svc["spec"]["type"] == "ClusterIP"
    assert svc["spec"]["ports"] == [{"name": "http", "port": 80, "targetPort": "http"}]
    ports = m.container("api")["ports"]
    assert ports == [{"name": "http", "containerPort": 5000}], "uvicorn listens on 5000"
    assert "ports" not in m.container("worker")


@pytest.mark.parametrize("name,svc_type,port", [("defaults", "ClusterIP", 80), ("nodeport", "NodePort", 8080), ("loadbalancer", "LoadBalancer", 80)])
def test_service_exposure_types(name, svc_type, port):
    m = scenario(name)
    svc = m.one("Service")
    assert svc["spec"]["type"] == svc_type
    assert svc["spec"]["ports"][0]["port"] == port
    assert svc["spec"]["ports"][0]["targetPort"] == "http"
    pod = m.one("Pod")
    assert pod["spec"]["containers"][0]["args"][-1].endswith(f":{port}/openapi.json")


def test_every_env_var_the_app_reads_is_set():
    """Scan the app source for os.environ reads; each must be set on the containers that import it."""
    src = "\n".join(p.read_text() for p in (ROOT / "src").rglob("*.py"))
    read = set(re.findall(r'os\.environ(?:\.get)?[\[(]\s*"([A-Z0-9_]+)"', src))
    assert read == {"REDIS_URI", "DATABASE_URI", "AGGREGATE_QUEUE", "INCREMENT_QUEUE"}, read
    # worker.py configures no broker, so Celery falls back to CELERY_BROKER_URL.
    assert "broker" not in (ROOT / "src" / "interview" / "worker.py").read_text().lower()
    needed = read | {"CELERY_BROKER_URL"}
    m = scenario("defaults")
    secret_keys = set(m.one("Secret")["stringData"])
    for comp in ("api", "worker"):  # both import tasks.py, which reads REDIS_URI and DATABASE_URI
        provided = set(env_map(m.container(comp))) | secret_keys
        assert needed <= provided, f"{comp} is missing {needed - provided}"


def test_api_probes():
    c = scenario("defaults").container("api")
    for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
        assert c[probe]["httpGet"] == {"path": "/openapi.json", "port": "http"}
    # Startup gets at least 60 s before liveness can kill a slow start.
    sp = c["startupProbe"]
    assert sp["periodSeconds"] * sp["failureThreshold"] >= 60


def test_api_drains_before_shutdown():
    c = scenario("defaults").container("api")
    assert c["lifecycle"]["preStop"] == {"exec": {"command": ["sleep", "5"]}}
    grace = scenario("defaults").deployment("api")["spec"]["template"]["spec"].get("terminationGracePeriodSeconds", 30)
    assert grace > 5
    assert "lifecycle" not in render({"api": {"preStopSleepSeconds": 0}}).container("api")


def test_worker_probe_and_shutdown():
    d = scenario("defaults").deployment("worker")
    c = d["spec"]["template"]["spec"]["containers"][0]
    cmd = " ".join(c["livenessProbe"]["exec"]["command"])
    assert "inspect ping" in cmd and 'celery@${HOSTNAME}' in cmd
    lp = c["livenessProbe"]
    # README claim: about 3 minutes of broker outage before a restart.
    assert lp["periodSeconds"] * lp["failureThreshold"] >= 180
    assert lp["timeoutSeconds"] > 10, "probe timeout must exceed the ping's own --timeout 10"
    assert d["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 60
    assert "readinessProbe" not in c


def test_pdb():
    pdb = scenario("defaults").one("PodDisruptionBudget")
    assert pdb["spec"]["minAvailable"] == 1
    m = render({"api": {"replicas": 4, "podDisruptionBudget": {"minAvailable": 3}}})
    assert m.one("PodDisruptionBudget")["spec"]["minAvailable"] == 3


def test_scheduling_passthrough():
    m = scenario("scheduling")
    api = m.deployment("api")["spec"]["template"]["spec"]
    worker = m.deployment("worker")["spec"]["template"]["spec"]
    assert api["nodeSelector"] == {"kubernetes.io/os": "linux"}
    assert api["tolerations"][0]["key"] == "k"
    assert "affinity" not in api
    assert "nodeAffinity" in worker["affinity"]
    assert "nodeSelector" not in worker and "tolerations" not in worker


# ---------------------------------------------------------------------------- ingress


def ingress_rule(m):
    ing = m.one("Ingress")
    rules = ing["spec"]["rules"]
    assert len(rules) == 1
    return ing, rules[0]


def test_ingress_bare():
    m = scenario("ingress-bare")
    ing, rule = ingress_rule(m)
    assert "host" not in rule
    assert "ingressClassName" not in ing["spec"]
    assert "tls" not in ing["spec"]
    path = rule["http"]["paths"][0]
    assert path["path"] == "/api/v1" and path["pathType"] == "Prefix"
    backend = path["backend"]["service"]
    assert backend == {"name": m.one("Service")["metadata"]["name"], "port": {"name": "http"}}


def test_ingress_full():
    m = scenario("ingress-full")
    ing, rule = ingress_rule(m)
    assert rule["host"] == "api.example.com"
    assert ing["spec"]["ingressClassName"] == "nginx"
    assert ing["spec"]["tls"] == [{"secretName": "api-tls", "hosts": ["api.example.com"]}]
    assert ing["metadata"]["annotations"] == {"a.example.com/x": "some-value"}


def test_ingress_long_release_points_at_the_real_service():
    m = scenario("long-release-name")
    _, rule = ingress_rule(m)
    assert rule["http"]["paths"][0]["backend"]["service"]["name"] == m.one("Service")["metadata"]["name"]


# ---------------------------------------------------------------------------- helm test + notes


@pytest.mark.parametrize("name", ["defaults", "long-release-name", "name-overrides"])
def test_helm_test_pod_hits_the_service(name):
    m = scenario(name)
    pod = m.one("Pod")
    assert pod["metadata"]["annotations"]["helm.sh/hook"] == "test"
    svc = m.one("Service")
    url = pod["spec"]["containers"][0]["args"][-1]
    assert url == f"http://{svc['metadata']['name']}:{svc['spec']['ports'][0]['port']}/openapi.json"
    assert "--fail" in pod["spec"]["containers"][0]["args"]
    assert pod["spec"]["containers"][0]["securityContext"]["readOnlyRootFilesystem"] is True


def notes(values=None, release="app"):
    with values_file(values) as path:
        out = run(
            ["helm", "install", release, CHART, "--dry-run=client", "--namespace", "ns1", "-f", path]
        ).stdout
    return out.split("NOTES:", 1)[1]


def test_notes():
    n = notes()
    assert "kubectl -n ns1 port-forward svc/app-devops-interview-api 5000:80" in n
    assert "consuming queues: default" in n
    assert "helm test app -n ns1" in n
    assert "Ingress" not in n
    n = notes({"ingress": {"enabled": True, "host": "h.example", "tls": [{"hosts": ["h.example"]}]}})
    assert "Ingress: https://h.example/api/v1" in n
    n = notes({"ingress": {"enabled": True}})
    assert "Ingress: http://<ingress address>/api/v1" in n
