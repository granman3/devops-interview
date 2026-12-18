# devops-interview Helm chart

Deploys the FastAPI API and the Celery worker from the provided image.

| Resource (`<fullname>` = `<release>-devops-interview`) | Purpose |
|---|---|
| `Deployment` `<fullname>-api` | `args: ["api"]` (uvicorn on 5000), 2 replicas, probes on `/openapi.json` |
| `Deployment` `<fullname>-worker` | `args: ["celery"]`, 1 replica |
| `Service` `<fullname>-api` | ClusterIP 80 → 5000; `api.service.type` for NodePort/LoadBalancer |
| `Secret` `<fullname>` | `DATABASE_URI`, `REDIS_URI`, `CELERY_BROKER_URL` (skipped with `existingSecret`) |
| `Ingress` `<fullname>-api` | optional, off by default, served under `/api/v1` |
| `ServiceAccount`, `PodDisruptionBudget`, `helm test` pod | no API token mounted; one API pod kept up during drains; test calls the Service |

Both containers also get `INCREMENT_QUEUE` / `AGGREGATE_QUEUE` from `queues.*`. See `values.yaml` for
every setting.

**The image name.** The assignment says `ghcr.io/tagup/devops-interview`, but that name can't be pulled
anonymously. The repo's own workflow publishes to `ghcr.io/<owner>/<repo>`, which is
`ghcr.io/tagup-org/devops-interview` (public, amd64-only, `latest` only, and almost certainly built from `main`: it was created 26 s after the last commit). Set
`image.repository` to use another name.

## Install

Postgres, Redis and RabbitMQ come from `make provision`. The defaults point at those Services by their
short names, so install into the same namespace (`default`). Order doesn't matter: the API starts without
them and the worker keeps retrying the broker.

```bash
make provision
helm install app ./chart
helm test app

kubectl port-forward svc/app-devops-interview-api 5000:80
curl -X POST localhost:5000/increment   # a few times
curl -X POST localhost:5000/aggregate
kubectl exec deploy/postgres -- psql -U tagup -d postgres -c 'select * from page_views'
```

On an arm64 cluster without amd64 emulation, build the image into minikube instead:
`minikube image build -t devops-interview:dev .` then `helm install app ./chart -f chart/values-local.yaml`.

## Design notes

- **Secrets.** Connection strings carry passwords, so they live in a Secret (`envFrom`), with a
  `checksum/secret` annotation to roll pods when they change. Users, passwords and the vhost are
  percent-encoded. With `existingSecret`, run `kubectl rollout restart` after changing it.
- **Driver.** `DATABASE_URI` uses `postgresql+psycopg`: the image only ships psycopg 3.
- **Queues stay in sync.** `celery.sh` hard-codes `--queues default`. If `queues.*` point elsewhere, the
  worker gets a later `--queues` with both names (Celery keeps the last flag), so it consumes whatever the
  API publishes. With the defaults it runs plain `celery`, as in the assignment.
- **Rollouts.** A 5 s `preStop` sleep lets the Service stop routing to an API pod before uvicorn exits.
  Tasks ack late and the worker gets 60 s to finish, so an interrupted task is redelivered.
- **Worker liveness.** `celery inspect ping` to the pod's own node. It goes through RabbitMQ, so after
  about 3 minutes of broker outage the worker restarts; raise `failureThreshold` or set
  `worker.livenessProbe: null` if that's not wanted.
- **Hardening.** Non-root (uid 10001), read-only root filesystem with an `emptyDir` on `/tmp`, all
  capabilities dropped, `RuntimeDefault` seccomp. Names stay within 63 characters for any release name.

## Tests

```bash
uv run --frozen --python 3.14 --with pytest --with pyyaml python -m pytest tests                 # render, no cluster
uv run --frozen --python 3.14 --with pytest --with pyyaml python -m pytest tests -m "not live"   # + server-side dry runs
uv run --frozen --python 3.14 --with pytest --with pyyaml python -m pytest tests -m live -x      # live, own namespace
```

The render tests lint and template the chart across value combinations, and decode the rendered
credentials with the app's own SQLAlchemy and kombu. The live tests install the chart with its own
Postgres, Redis and RabbitMQ in a throwaway namespace, then check `helm test`, the increment/aggregate
round trip (also under `/api/v1`), and split queues. All of them pass in a Codespace and on minikube on an
arm64 Mac. `--python 3.14` because uv otherwise picks Python 3.15, which `psycopg-binary` has no wheel for yet.

**Dev container.** Its `bullseye` base no longer builds (the Go feature hits a 404 from Debian's security
archive), so the Codespace fell back to a recovery container. It now uses `bookworm`.

Not covered: routing through a real ingress controller.
