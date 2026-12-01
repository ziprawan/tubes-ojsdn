#!/usr/bin/env bash
set -euo pipefail

CHECK_ONLY=false
if [[ "${1:-}" == "--check" ]]; then
    CHECK_ONLY=true
fi

REQUIRED_MODULES=(sctp sch_hfsc sch_fq_codel tun)
TARGET_RMEM=67108864
TARGET_WMEM=67108864
TARGET_BACKLOG=16384

if [[ "$CHECK_ONLY" == "true" ]]; then
    echo "=== Host Tuning Check ==="
    ok=0
    for mod in sctp sch_hfsc sch_fq_codel; do
        if lsmod | awk '{print $1}' | grep -qx "$mod"; then
            echo "[OK] module $mod loaded"
        else
            echo "[FAIL] module $mod NOT loaded"
            ok=1
        fi
    done

    for kv in "net.ipv4.ip_forward=1" \
              "net.core.rmem_max=${TARGET_RMEM}" \
              "net.core.wmem_max=${TARGET_WMEM}"; do
        key="${kv%%=*}"
        expected="${kv#*=}"
        actual="$(sysctl -n "$key")"
        if [[ "$actual" == "$expected" ]]; then
            echo "[OK] ${key} = ${actual}"
        else
            echo "[FAIL] ${key} = ${actual} (expected ${expected})"
            ok=1
        fi
    done

    if ip link show virbr1 >/dev/null 2>&1; then
        echo "[OK] virbr1 present ($(ip -4 -br addr show virbr1 | awk '{print $3}'))"
    else
        echo "[FAIL] virbr1 not found"
        ok=1
    fi

    if [[ -c /dev/net/tun ]]; then
        echo "[OK] /dev/net/tun available"
    else
        echo "[FAIL] /dev/net/tun missing"
        ok=1
    fi
    exit "$ok"
fi

echo "=== Applying Host Tuning for 5G Slice Isolation ==="
for mod in "${REQUIRED_MODULES[@]}"; do
    modprobe "$mod" 2>/dev/null || true
done

sysctl -w net.ipv4.ip_forward=1 >/dev/null
sysctl -w net.core.rmem_max="${TARGET_RMEM}" >/dev/null
sysctl -w net.core.wmem_max="${TARGET_WMEM}" >/dev/null
sysctl -w net.core.rmem_default=262144 >/dev/null
sysctl -w net.core.wmem_default=262144 >/dev/null
sysctl -w net.core.netdev_max_backlog="${TARGET_BACKLOG}" >/dev/null

echo "Host tuning applied successfully."
exec "$0" --check
