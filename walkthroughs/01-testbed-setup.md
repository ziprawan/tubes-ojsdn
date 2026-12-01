# Tahap 01 — Testbed Setup (ComNetsEmu + Open5GS + UERANSIM)

Dokumen ini mendokumentasikan arsitektur, konfigurasi, langkah eksekusi, serta hasil verifikasi *smoke test* untuk **Tahap 1: Testbed Setup** sesuai spesifikasi *Topic 06 — 5G Slice Isolation*.

---

## 1. Spesifikasi & Mapping Dua Host

Karena eksperimen dilakukan pada 1 PC fisik dengan spesifikasi tinggi, arsitektur dua host dipetakan ke **Host 1 (PC Fisik)** dan **Host 2 (VM QEMU/libvirt)**:

| Peran | Lingkungan | Alokasi CPU (Pinning) | RAM | Fungsi |
| :--- | :--- | :--- | :---: | :--- |
| **Host 1 (5G Core + Control)** | Ubuntu 24.04.5 LTS (`maxn`, Xeon E5-2696 v4) | Core fisik `0–10` (`0-10,22-32`) | 125 GB | ComNetsEmu, Open5GS v2.8.0 Core, `upf-urllc`, `upf-embb`, DN sinks, dan *Agent/Observer* (tahap berikutnya). |
| **Host 2 (RAN + UEs)** | VM `5g-slicing-ue` (Ubuntu 22.04.5 LTS) | Core fisik `11–21` (`11-21,33-43`) | 32 GB | UERANSIM v3.2.6 (`nr-gnb` + 1–100 `nr-ue`) dan generator trafik URLLC/eMBB. |

### Alokasi CPU Internal Host 1
* **Control Plane, DB, & DN Sinks** (`db`, `sba`, `amf`, `smf`, `dn-urllc`, `dn-embb`): `cpuset_cpus="0-3,22-25"` (tidak menjadi bottleneck).
* **Co-located UPFs** (`upf-urllc`, `upf-embb`): `cpuset_cpus="4-5"` (berbagi 2 core fisik & cache L2/L3 agar interferensi cross-slice realistis dan terukur), dengan bobot awal `upf-urllc` (`cpu_shares=2048`) > `upf-embb` (`cpu_shares=512`).
* **Observer / Agent / Prometheus (Tahap 02):** dicadangkan pada core `6–7` (`6-7,28-29`).
* **Target Migrasi / Split UPF (Tahap 02):** dicadangkan pada core `8–10` (`8-10,30-32`).

---

## 2. Arsitektur Jaringan & Pengalamatan

```mermaid
flowchart LR
    subgraph H2["Host 2: VM 5g-slicing-ue (192.168.50.100)"]
        UE["UERANSIM UEs<br/>uesimtun0: 10.45.x.x (URLLC)<br/>uesimtun1: 10.46.x.x (eMBB)"]
        GNB["UERANSIM gNB<br/>enp2s0: 192.168.50.100/24"]
        UE --> GNB
    end

    VIRBR1["virbr1 (libvirt isolated)<br/>192.168.50.1/24"]

    subgraph H1["Host 1: ComNetsEmu + Open5GS v2.8.0"]
        SRAN["OVS s_ran (OpenFlow 1.3)<br/>N2/N3 (192.168.50.0/24)"]
        SCORE["OVS s_core (OpenFlow 1.3)<br/>SBI/N4 (10.50.0.0/24)"]
        SDN["OVS s_dn (OpenFlow 1.3)<br/>N6 (10.60.1.0/24 & 10.60.2.0/24)"]

        AMF["amf<br/>N2: 192.168.50.10 | SBI: 10.50.0.11"]
        SMF["smf<br/>SBI/N4: 10.50.0.12"]
        SBA["sba (NRF/SCP/AUSF/UDM/UDR/PCF/NSSF/BSF)<br/>10.50.0.10"]
        DB["db (MongoDB 6.0)<br/>10.50.0.5"]

        UPF_U["upf-urllc (High Priority)<br/>N3: 192.168.50.21 | N4: 10.50.0.21<br/>N6: 10.60.1.1 | ogstun: 10.45.0.1/16"]
        UPF_E["upf-embb (Best Effort)<br/>N3: 192.168.50.22 | N4: 10.50.0.22<br/>N6: 10.60.2.1 | ogstun: 10.46.0.1/16"]

        DN_U["dn-urllc<br/>10.60.1.10/24"]
        DN_E["dn-embb<br/>10.60.2.10/24"]

        SRAN --- AMF
        SRAN --- UPF_U
        SRAN --- UPF_E
        AMF --- SCORE
        SMF --- SCORE
        SBA --- SCORE
        DB --- SCORE
        UPF_U --- SCORE
        UPF_E --- SCORE
        UPF_U --- SDN
        UPF_E --- SDN
        SDN --- DN_U
        SDN --- DN_E
    end

    GNB ---|"vnet6 (L2)"| VIRBR1
    VIRBR1 ---|"veth-ran-br / veth-ran-ovs"| SRAN
```

### Parameter Slice 5G (`PLMN: 999/70`, `TAC: 1`)

| Slice | SST | SD | DNN (APN) | 5QI | UE Pool (`ogstun`) | UPF N3 | UPF N4 | UPF N6 | DN Sink |
| :--- | :---: | :---: | :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| **URLLC** | `1` | `000001` | `edge-urllc` | `5` | `10.45.0.0/16` | `192.168.50.21` | `10.50.0.21` | `10.60.1.1` | `10.60.1.10` |
| **eMBB** | `1` | `000002` | `internet` | `9` | `10.46.0.0/16` | `192.168.50.22` | `10.50.0.22` | `10.60.2.1` | `10.60.2.10` |

> **Catatan Teknis L2 Bridging:** Jaringan libvirt `isolated` (`virbr1`) memiliki aturan nftables `LIBVIRT_FWO` yang memblokir *L3 forwarding*. Karena `br_netfilter` tidak aktif, `s_ran` dihubungkan ke `virbr1` pada **Layer 2** via veth pair (`veth-ran-ovs <-> veth-ran-br`), sehingga trafik N2 (SCTP) dan N3 (GTP-U) antara VM dan container Open5GS mengalir langsung di L2 dengan latensi ~0.1–0.25 ms.

---

## 3. Daftar Berkas yang Dibuat

* **Host Tuning & Image Build:**
  * `scripts/host_tuning.sh` — memuat modul `sctp`, `sch_hfsc`, `sch_fq_codel`, `tun` dan menerapkan `net.ipv4.ip_forward=1`, `rmem_max=wmem_max=67108864` (64 MB).
  * `docker/Dockerfile.open5gs` — image `open5gs-comnetsemu:2.7` berbasis `ubuntu:22.04` + `ppa:open5gs/latest` (**Open5GS v2.8.0**) + `iproute2`, `net-tools`, `iptables`, `iperf3`, `tcpdump`, `python3-pymongo`.
  * `docker/Dockerfile.db` — image `open5gs-db:6.0` berbasis `mongo:6.0` dengan `ENTRYPOINT []` dan tooling jaringan ComNetsEmu.
  * `scripts/build_images.sh` — skrip build kedua image Docker.
* **Konfigurasi Open5GS & Subscriber:**
  * `configs/open5gs/{nrf,scp,ausf,udm,udr,pcf,nssf,bsf,amf,smf,upf-urllc,upf-embb}.yaml`
  * `scripts/provision_subscribers.py` — membuat 100 subscriber dual-slice (`imsi-999700000000001` s.d. `imsi-999700000000100`) di MongoDB.
* **Topologi ComNetsEmu:**
  * `testbed/topology.py` — membangun switch OpenFlow 1.3 (`s_ran`, `s_core`, `s_dn`), memasang aturan prioritas slice (`priority=200` untuk `upf-urllc`, `priority=100` untuk `upf-embb`), menyalakan seluruh NF Open5GS dan server `iperf3` di `dn-urllc`/`dn-embb`, serta mengekspor metadata PID & path `cgroup v2` ke `logs/testbed_state.json`. Pembersihan hanya menargetkan container/switch milik proyek ini (kontainer eksisting `h1`–`h4` dan bridge `e1`–`e4`/`c1`–`c4` tidak disentuh).
* **UERANSIM (Host 2 — VM):**
  * `configs/ueransim/gnb.yaml` & `configs/ueransim/ue-dual-slice.yaml` (disalin ke `~/5g-slice-isolation/configs/` di VM).
  * `scripts/setup_vm_ueransim.sh` — instalasi dependensi & kompilasi UERANSIM `v3.2.6` di VM.
* **Verifikasi:**
  * `scripts/smoke_test.py` — verifikasi end-to-end Control Plane, PFCP, dual tunnel, latensi URLLC, baseline `iperf3` eMBB, `cgroup v2`, `perf stat`, `tc` HFSC/FQ-CoDel, dan OpenFlow 1.3.

---

## 4. Langkah Reproduksi

### A. Persiapan Sekali Jalan (Sudah Selesai Dijalankan)
1. **Reconfig jaringan `isolated` libvirt ke `192.168.50.0/24`:** Host `virbr1` = `192.168.50.1/24`, static DHCP untuk VM `5g-slicing-ue` (`MAC 52:54:00:71:67:16`) = `192.168.50.100/24`.
2. **Build image Docker Host 1:**
   ```bash
   sudo /home/telmat/5g-slice-isolation/scripts/host_tuning.sh
   sudo /home/telmat/5g-slice-isolation/scripts/build_images.sh
   ```
3. **Build UERANSIM v3.2.6 di VM `5g-slicing-ue`:** terpasang di `/home/telmat/UERANSIM/build/{nr-gnb,nr-ue,nr-cli}`.

### B. Menjalankan Testbed & Smoke Test
```bash
# 1. Host 1: pastikan tuning aktif & jalankan testbed
sudo /home/telmat/5g-slice-isolation/scripts/host_tuning.sh --check
sudo /home/telmat/.venvs/ear-ubuntu24/bin/python /home/telmat/5g-slice-isolation/testbed/topology.py --mode daemon

# 2. Host 2 (VM 5g-slicing-ue): jalankan gNB & UE dual-slice
sudo ~/UERANSIM/build/nr-gnb -c ~/5g-slice-isolation/configs/gnb.yaml
sudo ~/UERANSIM/build/nr-ue  -c ~/5g-slice-isolation/configs/ue-dual-slice.yaml

# 3. Host 1: jalankan smoke test end-to-end
sudo /home/telmat/.venvs/ear-ubuntu24/bin/python /home/telmat/5g-slice-isolation/scripts/smoke_test.py
```

---

## 5. Hasil Verifikasi & Smoke Test

Seluruh pemeriksaan pada `smoke_test.py` dan uji tambahan dinyatakan **PASS**:

| Pengujian | Hasil | Target / Catatan |
| :--- | :--- | :--- |
| **Host Tuning** | `sctp`, `sch_hfsc`, `sch_fq_codel` loaded; `ip_forward=1`; `rmem/wmem_max=64 MB` | Sesuai spesifikasi PDF |
| **L2 Host ↔ VM (`192.168.50.0/24`)** | Ping `amf` (`192.168.50.10`) → VM (`192.168.50.100`) = `0.108 ms` | Sub-milidetik |
| **SMF ↔ UPF PFCP** | `PFCP associated` untuk `upf-urllc` (`10.50.0.21`) & `upf-embb` (`10.50.0.22`) | Kedua slice aktif |
| **gNB & Dual PDU Sessions** | `NG Setup successful`; `uesimtun0` (`10.45.0.2`) & `uesimtun1` (`10.46.0.2`) aktif | 2 PDU session simultan |
| **URLLC Zero-Load Latency** | 50 paket ke `10.60.1.10`: `min=0.866 ms`, **`avg=1.189 ms`**, `0% loss` | Lulus (`< 3 ms`) |
| **eMBB Connectivity & Baseline** | Ping `avg=1.505 ms`; `iperf3` UDP 200 Mbps: **`199.9 Mbps`, `0.00% loss`** | Lulus |
| **Isolasi Data-Plane OVS (`s_ran`)** | Flow `prio=200` (`192.168.50.21`): tepat 50/50 pkt URLLC; `prio=100` (`192.168.50.22`): 55.651 pkt eMBB | Terpisah sempurna |
| **Skala Multi-UE (`nr-ue -n 10`)** | 10 tunnel URLLC (`10.45.x.x`) + 10 tunnel eMBB (`10.46.x.x`) = 20 PDU session aktif | Siap diskalakan ke 50–100 UE |
| **Hook Telemetri & Aktuator** | `cgroup v2` (`cpu.stat`) & `perf stat` terbaca pada PID kedua UPF; `tc` (`hfsc`+`fq_codel`) & `ovs-ofctl` berfungsi | Siap untuk Tahap 02 |

---

## 6. Catatan Masalah yang Diselesaikan Selama Setup

1. **Open5GS v2.8.0 YAML Schema:** Pada v2.8.0, `session.subnet` menggunakan alamat network (`10.45.0.0/16`, bukan `10.45.0.1/16`), dan seleksi UPF di `smf.pfcp.client.upf` menggunakan kunci `dnn` (sedangkan `s_nssai` dideklarasikan di `smf.info`).
2. **Mininet Switch DPID & Batas 15 Karakter Interface:** Switch non-numerik (`s_ran`, `s_core`, `s_dn`) diberi `dpid` eksplisit (`0000000000000011`–`13`), dan seluruh nama interface veth dibatasi `<= 12` karakter (`sran-urllc`, `urllc-n3`, dst.).
3. **ComNetsEmu Headless `xauth`:** `SUDO_USER` dihapus sementara sebelum inisialisasi `Containernet` agar tidak memicu error `xauth` saat dijalankan tanpa sesi X11.
4. **Mirror APT VM:** Mirror `id.archive.ubuntu.com` di VM sempat *stall* pada paket `gcc-11` dan dialihkan ke `archive.ubuntu.com`.
