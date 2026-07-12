from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone, timedelta

CST = timezone(timedelta(hours=8))


def parse_gantry_time(s: str) -> datetime:
    """Parse uploadTime: YYYY-MM-DD HH:MM:SS:mmm or ISO format: YYYY-MM-DDTHH:MM:SS.mmm"""
    if "T" in s:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=CST) if dt.tzinfo is None else dt.astimezone(CST)
    date_part, time_part = s.split(" ")
    y, m, d = int(date_part[:4]), int(date_part[5:7]), int(date_part[8:10])
    parts = time_part.split(":")
    h, mi, sec, ms = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
    return datetime(y, m, d, h, mi, sec, ms * 1000, tzinfo=CST)


def gantry_time_to_ms(s: str) -> int:
    return int(parse_gantry_time(s).timestamp() * 1000)


def parse_k_mileage(s: str) -> float:
    m = re.match(r"K(\d+)\+(\d+)", s.strip())
    if not m:
        raise ValueError(f"Invalid mileage: {s}")
    return int(m.group(1)) * 1000 + int(m.group(2))


def parse_k_range(s: str) -> tuple[float, float]:
    a, b = s.split("-")
    return parse_k_mileage(a), parse_k_mileage(b)


def normalize_ip(ip: str) -> str:
    m = re.match(r"(\d+\.\d+\.\d+\.\d+)", ip)
    return m.group(1) if m else ip


def sha1_hex(*parts: str) -> str:
    h = hashlib.sha1()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"|")
    return h.hexdigest()


def fiber_vehicle_class(type_code: int) -> str:
    return "small" if type_code == 0 else "large"


def gantry_vehicle_class(toll_type: int) -> str:
    return "small" if toll_type in (0, 1, 4, 5, 6) else "large"


def expected_mileage(gantry_mileage: float, direction: int) -> float:
    """抓拍线里程：卡口前 22m（沿行车方向尚未到桩号）.

    北京向(2) 里程递减 → gantry+22；港澳向(1) 里程递增 → gantry-22。
    """
    sign = 1 if direction == 2 else -1
    return gantry_mileage + sign * 22.0


def lane_penalty(gantry_lane: int, fiber_lane: int) -> float:
    diff = abs(int(gantry_lane) - int(fiber_lane))
    if diff == 0:
        return 0.0
    if diff == 1:
        return 0.5
    return 1.0
