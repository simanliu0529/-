"""项目配置：读取根目录 config.json."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config.json"


def load_config(path: Path | None = None) -> dict:
    cfg_path = path or CONFIG_PATH
    if not cfg_path.exists():
        return {
            "data_dir": "data_20min",
            "mapping": "试验段卡口IP映射.json",
        }
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def resolve_data_dir(cfg: dict | None = None) -> Path:
    cfg = cfg or load_config()
    p = Path(str(cfg.get("data_dir", "data_20min")))
    return p if p.is_absolute() else (ROOT / p)


def resolve_mapping(cfg: dict | None = None) -> Path:
    cfg = cfg or load_config()
    p = Path(str(cfg.get("mapping", "试验段卡口IP映射.json")))
    return p if p.is_absolute() else (ROOT / p)


def resolve_db_path(cfg: dict | None = None) -> Path:
    """默认 <data_dir>/<data_dir名>.db；可用 config 里 db 覆盖."""
    cfg = cfg or load_config()
    if cfg.get("db"):
        p = Path(str(cfg["db"]))
        return p if p.is_absolute() else (ROOT / p)
    data_dir = resolve_data_dir(cfg)
    return data_dir / f"{data_dir.name}.db"
