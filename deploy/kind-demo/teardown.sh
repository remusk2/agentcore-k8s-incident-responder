#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
KUBECONFIG="$root/.demo/kubeconfig" kind delete cluster --name incident-demo
rm -f "$root/.demo/kubeconfig"
