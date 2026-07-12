#!/usr/bin/env python3
"""将原始 JSONL 入库到 SQLite（双维度时空索引）。

标注侧用抓拍时空窗内点算 Δ，本脚本不再预计算穿越段特征。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from ground_truth.config_paths import load_config, resolve_data_dir, resolve_db_path, resolve_mapping
from ground_truth.raw_db import ingest_jsonl_to_sqlite


def main() -> None:
    cfg = load_config()
    default_data = resolve_data_dir(cfg)
    default_mapping = resolve_mapping(cfg)
    default_db = resolve_db_path(cfg)

    parser = argparse.ArgumentParser(
        description="原始 JSONL → SQLite（入库 + 索引；默认路径见 config.json）"
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=default_data,
        help=f"含 Tr_gantry.jsonl / Tr_fiber.jsonl 的目录（默认: {default_data}）",
    )
    parser.add_argument(
        "--mapping",
        type=Path,
        default=default_mapping,
        help=f"卡口映射 JSON（默认: {default_mapping}）",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help=f"输出库路径（默认: {default_db}，与数据文件夹同名）",
    )
    parser.add_argument("--dataset-id", type=str, default=None)
    args = parser.parse_args()

    data_dir = args.data_dir.resolve()
    db_path = (args.db or default_db).resolve()
    if args.db is None and data_dir != default_data.resolve():
        db_path = data_dir / f"{data_dir.name}.db"

    print(f"config: data_dir={data_dir}")
    print(f"config: mapping={args.mapping.resolve()}")
    print(f"config: db={db_path}")

    stats = ingest_jsonl_to_sqlite(
        data_dir=data_dir,
        mapping_path=args.mapping.resolve(),
        db_path=db_path,
        dataset_id=args.dataset_id,
    )
    print(
        f"\nDone → {stats.db_path}\n"
        f"  dataset={stats.dataset_id}\n"
        f"  gantry={stats.gantry_rows:,}  fiber={stats.fiber_rows:,}  "
        f"tracks={stats.track_rows:,}\n"
        f"  elapsed={stats.elapsed_s:.1f}s"
    )


if __name__ == "__main__":
    main()
