"""Shared helpers for the chart tests.

Render tests run `helm template` and inspect the output. Cluster and live tests use a throwaway
namespace that is always deleted afterwards; existing releases are never touched.
"""

import os
import pathlib
import subprocess
import tempfile
import time
import uuid

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
CHART = ROOT / "chart"
LOCAL_VALUES = ROOT / "chart" / "values-local.yaml"
# Extra values file for the live tests. Unset = the chart defaults (the published ghcr.io image),
# as in Codespaces. On an arm64 laptop without amd64 emulation use chart/values-local.yaml.
LIVE_VALUES = os.environ.get("LIVE_VALUES", "")
APP_PYTHON = ROOT / ".venv" / "bin" / "python"


def run(args, check=True, input=None, timeout=300):
    proc = subprocess.run(
        [str(a) for a in args], capture_output=True, text=True, input=input, timeout=timeout
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"command failed ({proc.returncode}): {' '.join(map(str, args))}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


class values_file:
    """Context manager: write a values dict to a temp file and yield its path."""

    def __init__(self, values):
        self.values = values or {}

    def __enter__(self):
        fd, self.path = tempfile.mkstemp(suffix=".yaml")
        with os.fdopen(fd, "w") as f:
            yaml.safe_dump(self.values, f)
        return self.path

    def __exit__(self, *exc):
        os.unlink(self.path)


class Manifest:
    def __init__(self, text):
        self.text = text
        self.docs = [d for d in yaml.safe_load_all(text) if d]

    def kinds(self):
        return sorted(d["kind"] for d in self.docs)

    def all(self, kind):
        return [d for d in self.docs if d["kind"] == kind]

    def one(self, kind, suffix=""):
        found = [d for d in self.all(kind) if d["metadata"]["name"].endswith(suffix)]
        assert len(found) == 1, f"expected one {kind} ending in {suffix!r}, got {len(found)}"
        return found[0]

    def deployment(self, component):
        found = [
            d
            for d in self.all("Deployment")
            if d["spec"]["template"]["metadata"]["labels"].get("app.kubernetes.io/component")
            == component
        ]
        assert len(found) == 1, f"expected one {component} Deployment, got {len(found)}"
        return found[0]

    def container(self, component):
        return self.deployment(component)["spec"]["template"]["spec"]["containers"][0]


def render(values=None, release="app", namespace="default", files=(), chart=None):
    with values_file(values) as path:
        args = ["helm", "template", release, chart or CHART, "--namespace", namespace]
        for f in files:
            args += ["-f", f]
        args += ["-f", path]
        return Manifest(run(args).stdout)


def env_map(container):
    return {e["name"]: e.get("value") for e in container.get("env", [])}


def wait_for(fn, timeout=120, interval=1.0, what="condition"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = fn()
            if last:
                return last
        except AssertionError as e:  # command failures while things come up
            last = e
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}; last={last!r}")


@pytest.fixture(scope="session")
def test_namespace():
    """A throwaway namespace, deleted at the end of the session."""
    if run(["kubectl", "version", "--request-timeout=5s"], check=False).returncode != 0:
        pytest.skip("no reachable cluster")
    ns = f"chart-test-{uuid.uuid4().hex[:6]}"
    run(["kubectl", "create", "namespace", ns])
    try:
        yield ns
    finally:
        for release in run(["helm", "list", "-q", "-n", ns], check=False).stdout.split():
            run(["helm", "uninstall", release, "-n", ns, "--wait", "--timeout", "2m"], check=False)
        run(["kubectl", "delete", "namespace", ns, "--wait=false"], check=False)
