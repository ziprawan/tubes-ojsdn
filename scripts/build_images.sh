#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "=== Building open5gs-comnetsemu:2.7 ==="
docker build -f "${ROOT_DIR}/docker/Dockerfile.open5gs" -t open5gs-comnetsemu:2.7 "${ROOT_DIR}/docker"

echo "=== Building open5gs-db:6.0 ==="
docker build -f "${ROOT_DIR}/docker/Dockerfile.db" -t open5gs-db:6.0 "${ROOT_DIR}/docker"

echo "=== Verifying Open5GS version ==="
docker run --rm open5gs-comnetsemu:2.7 open5gs-upfd -v
echo "=== Images built successfully ==="
docker images | grep -E "open5gs-comnetsemu|open5gs-db"
