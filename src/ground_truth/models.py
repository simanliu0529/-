from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class GantryMeta:
    gantry_key: str
    direction: int
    direction_name: str
    gantry_mileage: float
    cross_lo: float
    cross_hi: float
    ips: set[str] = field(default_factory=set)
