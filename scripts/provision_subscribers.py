#!/usr/bin/env python3
"""Provision dual-slice (edge-urllc + internet) 5G subscribers into Open5GS MongoDB."""

import argparse
import sys
import time
from pymongo import MongoClient


DEFAULT_KEY = "465B5CE8B199B49FAA5F0A2EE238A6BC"
DEFAULT_OPC = "E8ED289DEBA952E4283B54E88E6183CA"
DEFAULT_AMF = "8000"


def build_subscriber_doc(imsi: str, key: str = DEFAULT_KEY, opc: str = DEFAULT_OPC) -> dict:
    return {
        "schema_version": 1,
        "imsi": imsi,
        "msisdn": [],
        "imeisv": [],
        "mme_host": [],
        "mm_realm": [],
        "purge_flag": [],
        "security": {
            "k": key,
            "amf": DEFAULT_AMF,
            "op": None,
            "opc": opc,
        },
        "ambr": {
            "downlink": {"value": 2, "unit": 3},  # 2 Gbps
            "uplink": {"value": 2, "unit": 3},    # 2 Gbps
        },
        "slice": [
            {
                "sst": 1,
                "sd": "000001",
                "default_indicator": True,
                "session": [
                    {
                        "name": "edge-urllc",
                        "type": 3,  # IPv4v6
                        "pcc_rule": [],
                        "ambr": {
                            "downlink": {"value": 200, "unit": 2},  # 200 Mbps
                            "uplink": {"value": 200, "unit": 2},
                        },
                        "qos": {
                            "index": 5,  # High-priority non-GBR 5QI
                            "arp": {
                                "priority_level": 2,
                                "pre_emption_capability": 1,
                                "pre_emption_vulnerability": 1,
                            },
                        },
                    }
                ],
            },
            {
                "sst": 1,
                "sd": "000002",
                "default_indicator": False,
                "session": [
                    {
                        "name": "internet",
                        "type": 3,  # IPv4v6
                        "pcc_rule": [],
                        "ambr": {
                            "downlink": {"value": 2, "unit": 3},  # 2 Gbps
                            "uplink": {"value": 2, "unit": 3},
                        },
                        "qos": {
                            "index": 9,  # Best-effort eMBB 5QI
                            "arp": {
                                "priority_level": 8,
                                "pre_emption_capability": 1,
                                "pre_emption_vulnerability": 2,
                            },
                        },
                    }
                ],
            },
        ],
        "access_restriction_data": 32,
        "subscriber_status": 0,
        "network_access_mode": 0,
        "subscribed_rau_tau_timer": 12,
        "__v": 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Provision Open5GS dual-slice subscribers.")
    parser.add_argument("--mongo-uri", default="mongodb://10.50.0.5:27017/")
    parser.add_argument("--db-name", default="open5gs")
    parser.add_argument("--start-imsi", type=int, default=999700000000001)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--wait", type=int, default=20, help="Seconds to wait for MongoDB")
    args = parser.parse_args()

    client = None
    deadline = time.time() + args.wait
    while time.time() < deadline:
        try:
            client = MongoClient(args.mongo_uri, serverSelectionTimeoutMS=1000)
            client.admin.command("ping")
            break
        except Exception:
            time.sleep(0.5)
    else:
        print(f"[ERROR] Could not connect to MongoDB at {args.mongo_uri}", file=sys.stderr)
        return 1

    col = client[args.db_name]["subscribers"]
    for i in range(args.count):
        imsi = f"{args.start_imsi + i:015d}"
        doc = build_subscriber_doc(imsi)
        col.replace_one({"imsi": imsi}, doc, upsert=True)

    total = col.count_documents({})
    print(f"[OK] Provisioned {args.count} dual-slice subscribers (total in DB: {total}).")
    client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
