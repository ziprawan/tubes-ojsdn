# Walkthroughs — Topic 06: 5G Slice Isolation

Dokumentasi bertahap pengerjaan proyek **Autonomous Intent-Driven Slicing and Cross-Slice Isolation Assurance in 5G Core Deployments** (ComNetsEmu + Open5GS + UERANSIM).

| Tahap | Dokumen | Status | Ringkasan |
| :---: | :--- | :---: | :--- |
| **01** | [01-testbed-setup.md](./01-testbed-setup.md) | Selesai | Provisioning Host 1 (ComNetsEmu + Open5GS v2.8.0 + dual UPF di OVS) & Host 2 (VM Ubuntu 22.04 + UERANSIM v3.2.6), jaringan `192.168.50.0/24`, CPU pinning, *smoke test*, dan validasi multi-UE. |
| **02** | [02-baseline-stress-test.md](./02-baseline-stress-test.md) | Selesai | Uji stress baseline *best effort* (100 pkt/s URLLC + 900 Mbps UDP flood eMBB), pembuktian interferensi cross-slice (`P99` URLLC `3.80 ms` → `173.78 ms`, `28 drops`), dan kalibrasi skenario UE terpisah & `perf stat -I 200`. |
| **03** | [03-autonomous-mitigation-agent.md](./03-autonomous-mitigation-agent.md) | Selesai | Implementasi & verifikasi *Slice Intent Engine*, *Interference Observer* (200 ms + `perf` + `cgroup v2` + Prometheus), dan *Mitigation Agent* (optimasi konveks online `L-BFGS-B` + migrasi UPF + 3 pembanding). |
| **04** | [04-experiments-and-analysis.md](./04-experiments-and-analysis.md) | Selesai | Eksperimen penuh **120 trial** (`30 trial/strategi` × `500M/700M/900M`, **50 UE terdaftar**), tabel 95% CI, uji signifikansi Welch/Mann-Whitney, dan 5 grafik 300 DPI siap laporan. |
