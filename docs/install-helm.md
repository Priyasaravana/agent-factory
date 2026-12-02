# Installing on Kubernetes with Helm

The compose install (`make up`) runs everything on one machine. The Helm chart in `deploy/helm/agent-factory` runs the
same images on a cluster: the engine with its Docker-in-Docker sidecar (builds, start checks, agent sandboxes), the
auth service and the web gateway. Products still deploy to the cluster you name in the factory's config (the `helm`
deploy target), never into the factory's own pod.

## What you need
- Kubernetes 1.29+ (the Docker sidecar is a native sidecar), a storage class for three volumes, and an ingress
  controller if you want a host name.
- A namespace that allows **privileged** pods for the factory (the Docker sidecar needs it: ADR-0018 records the
  accepted risk). Put the factory on nodes you dedicate to it:
  `kubectl label namespace agent-factory pod-security.kubernetes.io/enforce=privileged`.
- The release images by digest (`ghcr.io/<owner>/agent-factory`, `-auth`, `-web`; `-enterprise` for the licensed
  edition). Check their signatures first: `cosign verify ghcr.io/<owner>/agent-factory@sha256:… --certificate-identity-regexp …`.

## Install
```bash
kubectl create namespace agent-factory
kubectl label namespace agent-factory pod-security.kubernetes.io/enforce=privileged
# the factory's tokens as files (model, GitHub…), named as in .secrets/ for compose
kubectl -n agent-factory create secret generic factory-secrets --from-file=.secrets/
helm install af deploy/helm/agent-factory -n agent-factory \
  --set images.factory=ghcr.io/<owner>/agent-factory:v0.1.0@sha256:… \
  --set images.auth=ghcr.io/<owner>/agent-factory-auth:v0.1.0@sha256:… \
  --set images.web=ghcr.io/<owner>/agent-factory-web:v0.1.0@sha256:… \
  --set secrets.factory=factory-secrets \
  --set ingress.enabled=true --set ingress.host=factory.example.com \
  --set-file configLocal=.agent-factory/config.local.yaml
kubectl -n agent-factory exec deploy/auth -- cat /data/initial-admin-password  # one-time password
```
A tag without a digest is refused at render. The chart makes the gateway proof once and keeps it across upgrades;
the volumes are kept when you uninstall.

## Upgrade and recover
`helm upgrade` with the new digests. Back up with the factory's own backup (`kubectl exec deploy/factory --
agent-factory …` or a volume snapshot) and read [upgrading.md](upgrading.md): the factory is a single instance (one
replica, replaced, never scaled).

## Limits in v0.1.0
- The chart uses a Docker sidecar. Before running live workloads, verify that the cluster blocks traffic from its
  build and sandbox containers to factory services. The Compose firewall is specific to the Compose network.
- One install per namespace (the Services are named `factory`, `auth` and `web`).
- The local kind cluster isn't available here: products deploy to a cluster target (`environments` in the config).
