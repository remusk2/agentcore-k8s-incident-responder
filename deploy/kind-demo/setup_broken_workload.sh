#!/usr/bin/env bash
# Creates a kind cluster, deploys a healthy checkout-api, then rolls out a revision with a bad DB_HOST.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
cluster=incident-demo
admin="kind-$cluster"
image=busybox:1.37

# Separate kubeconfig, so ~/.kube/config and its current context stay untouched.
mkdir -p "$root/.demo"
export KUBECONFIG="$root/.demo/kubeconfig"
k() { kubectl --context "$admin" "$@"; }

if kind get clusters 2>/dev/null | grep -qx "$cluster"; then
  kind export kubeconfig --name "$cluster"
else
  kind create cluster --name "$cluster" --wait 90s
fi

k apply -f "$root/deploy/readonly-rbac.yaml"
token="$(k -n incident-responder create token incident-responder-readonly --duration=8h)"
kubectl config set-credentials incident-readonly --token="$token" >/dev/null
kubectl config set-context incident-demo-readonly --cluster="$admin" --user=incident-readonly >/dev/null

# Pull on the host: kind nodes don't trust the CA of a TLS-inspecting proxy, the host usually does.
# `kind load` fails on multi-arch images with Docker's containerd store, so import one platform directly.
platform="linux/$(docker exec "$cluster-control-plane" dpkg --print-architecture)"
docker pull -q --platform "$platform" "$image" >/dev/null
docker save --platform "$platform" "$image" |
  docker exec -i "$cluster-control-plane" ctr -n k8s.io images import --platform "$platform" -
k apply -f "$here/checkout-api.yaml"
k rollout status deployment/checkout-api --timeout=60s

echo "Rolling out the broken revision"
k set env deployment/checkout-api DB_HOST=orders-db.defualt.svc.cluster.local
for _ in $(seq 60); do
  if k get pods -l app=checkout-api | grep -qE 'CrashLoopBackOff|Error'; then
    k get pods -l app=checkout-api
    printf '\nReady. Next:\n  export KUBECONFIG=%q\n' "$KUBECONFIG"
    echo "  python -m agent.main --context incident-demo-readonly --deployment checkout-api --remediation-context $admin"
    exit 0
  fi
  sleep 1
done
echo "The broken pod did not start crashing within 60s" >&2
exit 1
