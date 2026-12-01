#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ACTION="${1:-start}"

if [[ "$ACTION" == "stop" ]]; then
    docker rm -f slice-prometheus >/dev/null 2>&1 || true
    echo "[OK] Prometheus container stopped."
    exit 0
fi

docker rm -f slice-prometheus >/dev/null 2>&1 || true
docker run -d \
    --name slice-prometheus \
    --cpuset-cpus="6-7" \
    --add-host=host.docker.internal:host-gateway \
    -p 9099:9090 \
    -v "${ROOT_DIR}/configs/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
    prom/prometheus:v2.53.0 \
    --config.file=/etc/prometheus/prometheus.yml

echo "[OK] Prometheus running at http://127.0.0.1:9099 (scraping Observer :9100/metrics)"
