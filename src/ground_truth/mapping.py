from __future__ import annotations

import json
from pathlib import Path

from .models import GantryMeta
from .utils import normalize_ip, parse_k_mileage, parse_k_range


DIRECTION_MAP = {"北京向": 2, "港澳向": 1}


def load_gantry_mapping(path: Path) -> dict[str, GantryMeta]:
    """Load mapping; key = (gantry_key, direction) as 'KKJK-23|2'."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    merged: dict[str, GantryMeta] = {}

    for item in raw:
        gantry_key = item["卡口编号"]
        direction_name = item["方向"]
        direction = DIRECTION_MAP[direction_name]
        key = f"{gantry_key}|{direction}"

        if key not in merged:
            lo, hi = parse_k_range(item["穿越段里程范围"])
            merged[key] = GantryMeta(
                gantry_key=gantry_key,
                direction=direction,
                direction_name=direction_name,
                gantry_mileage=parse_k_mileage(item["里程桩号"]),
                cross_lo=lo,
                cross_hi=hi,
            )
        merged[key].ips.add(item["ip"])

    return merged


def ip_to_gantry_key(mapping: dict[str, GantryMeta]) -> dict[str, str]:
    """Map normalized IP -> gantry meta key (gantry_key|direction)."""
    out: dict[str, str] = {}
    for key, meta in mapping.items():
        for ip in meta.ips:
            out[ip] = key
    return out
