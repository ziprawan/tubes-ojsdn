# Tahap 02 — Baseline Best-Effort Stress Test & Kalibrasi Interferensi

Dokumen ini mencatat hasil pengujian beban *baseline* (**Best Effort** tanpa mitigasi) untuk membuktikan dan mengukur interferensi *cross-slice* antara slice **eMBB** (`upf-embb`, 900 Mbps UDP flood) dan slice **URLLC** (`upf-urllc`, 100 pkt/s) pada testbed ComNetsEmu + Open5GS + UERANSIM sebelum membangun *Interference Observer* dan *Mitigation Agent*.

---

## 1. Perangkat Pengujian yang Dibangun

| Berkas | Fungsi |
| :--- | :--- |
| `experiments/urllc_probe.py` | Generator & echo server UDP presisi **100 pkt/s** (payload 64 byte, interval 10 ms). Mengukur RTT per paket, jitter (RFC 3550), packet drop, P50/P95/P99/Max, tingkat pelanggaran SLA, serta *timeseries* window **200 ms**. |
| `experiments/baseline_stress.py` | Orkestrator skenario 25 detik: `0–5 s` (*pre-burst*, URLLC saja) → `5–20 s` (*burst*, URLLC 100 pkt/s + eMBB `iperf3` UDP **900 Mbps**, 4 stream paralel) → `20–25 s` (*post-burst*, pemulihan). Merekam telemetri Host 1 (`cgroup v2` `cpu.stat`, `perf stat` `cycles/instructions/cache-misses/context-switches`, dan interface drops) tiap 200 ms. |

Data mentah hasil uji tersimpan di `results/baseline/stress_*.json`.

---

## 2. Ringkasan Hasil Uji Stress 900 Mbps

| Skenario (`tag`) | Konfigurasi UE & UPF | Fase | URLLC Avg (ms) | URLLC P99 (ms) | URLLC Max (ms) | Jitter (ms) | Drops | Viol >3 ms | `upf-embb` CPU | eMBB Delivered |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`best-effort-2core`** | 1 UE dual-slice; UPF di `cpuset=4-5`, shares `1024/1024` | Pre-burst | 1.20 | 4.25 | 5.11 | 0.31 | 0 | 2.0% | 0.0% | — |
| | | **Burst (900M)** | **92.98** | **717.88** | **728.37** | **1.59** | **32** | **32.1%** | **93.9%** | 916.2 Mbps (loss 1.64%) |
| | | Post-burst | 1.22 | 3.81 | 9.38 | 0.32 | 0 | 1.6% | 9.2% | — |
| **`best-effort-1core`** | 1 UE dual-slice; UPF di `cpuset=4`, shares `1024/1024` | Pre-burst | 1.22 | 3.67 | 6.73 | 0.38 | 0 | 2.6% | 0.0% | — |
| | | **Burst (900M)** | **38.88** | **420.92** | **430.39** | **1.90** | **6** | **36.5%** | **93.7%** | 903.7 Mbps (loss 2.98%) |
| | | Post-burst | 2.11 | 48.24 | 79.73 | 0.44 | 0 | 3.6% | 9.7% | — |
| **`best-effort-dual-ue-1core`** *(baseline acuan)* | **UE terpisah** (UE1 `10.45.0.3` URLLC, UE2 `10.46.0.4` eMBB); UPF co-located di `cpuset=4`, shares `1024/1024` | Pre-burst | **1.20** | **3.80** | **4.93** | **0.33** | **0** | **1.4%** | **0.0%** | — |
| | | **Burst (900M)** | **12.12** | **173.78** | **218.17** | **1.46** | **28** | **26.5%** | **94.0%** | **875.1 Mbps (loss 6.05%)** |
| | | Post-burst | **1.16** | **4.03** | **6.76** | **0.40** | **0** | **2.0%** | **9.4%** | — |

---

## 3. Temuan Teknis & Implikasi untuk Tahap Mitigasi

1. **Interferensi Cross-Slice Terbukti Nyata & Reproducible:**
   Pada konfigurasi bersih dengan UE URLLC dan UE eMBB terpisah (`best-effort-dual-ue-1core`), banjir UDP 900 Mbps pada slice eMBB menjenuhkan `upf-embb` hingga **94.0% CPU** dan menyebabkan performa URLLC jatuh drastis:
   * Latensi rata-rata naik **10×** (`1.20 ms` → `12.12 ms`).
   * Latensi P99 naik **45×** (`3.80 ms` → `173.78 ms`).
   * Packet drops meningkat dari `0` menjadi **`28` paket**, dengan tingkat pelanggaran SLA (>3 ms) **`26.5%`**.
   * Begitu burst berhenti (*post-burst*), latensi URLLC langsung pulih ke `1.16 ms` (`0 drops`).
2. **Isolasi CPU Saja Tidak Cukup (*Static Reservation* Gagal Sendirian):**
   Pada uji diagnostik `diag-split-cpu` (memisahkan `upf-urllc` ke core `8` dan `upf-embb` ke core `4` tanpa throttling antrean), latensi URLLC tetap melonjak tajam karena trafik eMBB 900 Mbps memicu *bufferbloat* pada jalur RAN↔Core bersama (`virbr1`/`veth-ran-ovs`/`s_ran`). Ini memvalidasi langsung desain pada [tubes.pdf](../tubes.pdf) bahwa mitigasi harus menggabungkan **CPU quota (`cgroup v2`) + queue throttling (`tc` HFSC / FQ-CoDel) + prioritas flow OVS + migrasi/split UPF**.
3. **Pemisahan Proses UE di UERANSIM:**
   Jika 1 proses `nr-ue` tunggal memompa 900 Mbps eMBB sekaligus 100 pkt/s URLLC, soket *Radio Link Simulation* (RLS) internal milik UE tersebut mengalami *self-starvation* hingga sempat memutus *heartbeat* RRC. Oleh karena itu, seluruh eksperimen berikutnya akan memisahkan **UE probe URLLC** (`imsi-...001`) dari **pool UE eMBB** (`imsi-...002` s.d. `100`).
4. **Optimasi Overhead Telemetri (`perf stat -I 200`):**
   Memanggil proses `perf stat ... -- sleep 0.2` berulang menimbulkan *spawn overhead* ~35 ms/window (107 sampel untuk 25 detik). Pada *Interference Observer* di Tahap 03, kita akan menggunakan satu proses persisten **`perf stat -I 200 -x,`** yang mengalirkan data tiap 200 ms tepat dengan overhead CPU minimal.
5. **Konfigurasi Acuan Eksperimen:**
   * Co-located UPF default untuk eksperimen: `cpuset=4` (1 core fisik bersama agar kontensi CPU + cache + antrean jaringan semua aktif, sementara core `5` dan `8–10` tersedia sebagai target migrasi/split UPF oleh *Mitigation Agent*).
   * Target SLA URLLC: zero-load avg `< 3 ms`, P99 `< 5 ms` (`pre_burst` max `4.93 ms` → ~0% *false positive*, sementara saat burst P99 melampaui `173 ms`).

---

## 4. Cara Menjalankan Ulang Baseline Stress Test

```bash
# Pastikan testbed Host 1 aktif (topology.py --mode daemon) dan 2 UE aktif di VM
sudo /home/telmat/.venvs/ear-ubuntu24/bin/python \
  /home/telmat/5g-slice-isolation/experiments/baseline_stress.py \
  --tag best-effort-dual-ue-1core \
  --upf-cpuset 4 \
  --urllc-shares 1024 \
  --embb-shares 1024 \
  --urllc-ip 10.45.0.3 \
  --embb-ip 10.46.0.4 \
  --embb-rate 900M \
  --embb-parallel 4
```
