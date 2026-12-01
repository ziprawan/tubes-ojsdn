#!/usr/bin/env bash
set -euo pipefail

UERANSIM_DIR="${HOME}/UERANSIM"
UERANSIM_TAG="v3.2.6"

echo "=== Installing UERANSIM build & test dependencies ==="
sudo apt-get update
sudo apt-get install -y --no-install-recommends \
    git \
    make \
    g++ \
    cmake \
    libsctp-dev \
    lksctp-tools \
    iproute2 \
    iputils-ping \
    iperf3 \
    tcpdump \
    python3

sudo modprobe sctp || true
sudo sysctl -w net.core.rmem_max=67108864 >/dev/null
sudo sysctl -w net.core.wmem_max=67108864 >/dev/null

if [[ ! -d "${UERANSIM_DIR}" ]]; then
    echo "=== Cloning UERANSIM ${UERANSIM_TAG} ==="
    git clone --depth 1 --branch "${UERANSIM_TAG}" https://github.com/aligungr/UERANSIM.git "${UERANSIM_DIR}"
fi

echo "=== Building UERANSIM ==="
cd "${UERANSIM_DIR}"
make -j"$(nproc)"

echo "=== Verifying binaries ==="
ls -la "${UERANSIM_DIR}/build/nr-gnb" "${UERANSIM_DIR}/build/nr-ue" "${UERANSIM_DIR}/build/nr-cli"
echo "UERANSIM setup completed successfully."
