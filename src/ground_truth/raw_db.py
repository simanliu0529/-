"""原始 JSONL → SQLite，双维度索引支撑时空查询."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .mapping import ip_to_gantry_key, load_gantry_mapping
from .utils import (
    expected_mileage,
    gantry_time_to_ms,
    gantry_vehicle_class,
    normalize_ip,
    sha1_hex,
)

# 标注流程排除的卡口（覆盖不足 / 不参与同牌多卡口）
EXCLUDED_GANTRY_KEYS = frozenset({"KKJK-28", "KKJK-29", "KKJK-30"})

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA temp_store=MEMORY;

CREATE TABLE IF NOT EXISTS datasets (
    dataset_id   TEXT PRIMARY KEY,
    data_dir     TEXT NOT NULL,
    mapping_path TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    gantry_rows  INTEGER NOT NULL DEFAULT 0,
    fiber_rows   INTEGER NOT NULL DEFAULT 0,
    track_rows   INTEGER NOT NULL DEFAULT 0,
    t_min_ms     INTEGER,
    t_max_ms     INTEGER,
    mileage_min  REAL,
    mileage_max  REAL
);

CREATE TABLE IF NOT EXISTS gantry_meta (
    gantry_key      TEXT NOT NULL,
    direction       INTEGER NOT NULL,
    direction_name  TEXT NOT NULL,
    gantry_mileage  REAL NOT NULL,
    cross_lo        REAL NOT NULL,
    cross_hi        REAL NOT NULL,
    ips_json        TEXT NOT NULL,
    PRIMARY KEY (gantry_key, direction)
);

CREATE TABLE IF NOT EXISTS gantry_events (
    gantry_uid            TEXT PRIMARY KEY,
    dataset_id            TEXT NOT NULL,
    gantry_key            TEXT NOT NULL,
    direction             INTEGER NOT NULL,
    plate_number          TEXT NOT NULL,
    upload_time           TEXT NOT NULL,
    upload_time_ms        INTEGER NOT NULL,
    head_lane_code        INTEGER NOT NULL,
    plate_color           INTEGER NOT NULL DEFAULT 0,
    toll_fee_vehicle_type INTEGER NOT NULL,
    vehicle_class         TEXT NOT NULL,
    gantry_mileage        REAL NOT NULL,
    is_default_plate      INTEGER NOT NULL DEFAULT 0,
    device_id             TEXT NOT NULL DEFAULT '',
    ip                    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS fiber_points (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id  TEXT NOT NULL,
    time_ms     INTEGER NOT NULL,
    track_id    TEXT NOT NULL,
    direction   INTEGER NOT NULL,
    mileage     REAL NOT NULL,
    speed       REAL NOT NULL,
    lane        INTEGER NOT NULL,
    type_code   INTEGER NOT NULL,
    sn          INTEGER,
    boolean_flag INTEGER
);

CREATE TABLE IF NOT EXISTS tracks (
    dataset_id   TEXT NOT NULL,
    track_id     TEXT NOT NULL,
    direction    INTEGER NOT NULL,
    t_start_ms   INTEGER NOT NULL,
    t_end_ms     INTEGER NOT NULL,
    mileage_min  REAL NOT NULL,
    mileage_max  REAL NOT NULL,
    point_count  INTEGER NOT NULL,
    avg_speed    REAL,
    PRIMARY KEY (dataset_id, track_id, direction)
);

CREATE TABLE IF NOT EXISTS labels (
    label_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id   TEXT NOT NULL,
    track_id     TEXT NOT NULL,
    direction    INTEGER NOT NULL,
    gantry_uid   TEXT NOT NULL,
    gantry_key   TEXT NOT NULL,
    plate_number TEXT NOT NULL,
    upload_time_ms INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'confirmed',
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    UNIQUE (dataset_id, track_id, direction, gantry_uid)
);

CREATE TABLE IF NOT EXISTS label_ui_state (
    dataset_id   TEXT PRIMARY KEY,
    last_plate   TEXT,
    updated_at   TEXT NOT NULL
);

-- 轨迹在各卡口「穿越段」上的预计算特征（含匀速前/回插）
CREATE TABLE IF NOT EXISTS fiber_crossings (
    fiber_uid       TEXT PRIMARY KEY,
    dataset_id      TEXT NOT NULL,
    track_id        TEXT NOT NULL,
    direction       INTEGER NOT NULL,
    gantry_key      TEXT NOT NULL,
    crossing_index  INTEGER NOT NULL,
    avg_time_ms     INTEGER NOT NULL,
    avg_mileage     REAL NOT NULL,
    avg_speed       REAL NOT NULL,
    mode_lane       INTEGER NOT NULL,
    vehicle_class   TEXT NOT NULL,
    fiber_type_mode INTEGER NOT NULL,
    point_count     INTEGER NOT NULL,
    t_enter_ms      INTEGER NOT NULL,
    t_exit_ms       INTEGER NOT NULL,
    mileage_min     REAL NOT NULL,
    mileage_max     REAL NOT NULL,
    cross_lo        REAL NOT NULL,
    cross_hi        REAL NOT NULL,
    points_json     TEXT NOT NULL DEFAULT '[]',
    feature_source  TEXT NOT NULL DEFAULT 'observed'
);

CREATE INDEX IF NOT EXISTS idx_gantry_time
    ON gantry_events(upload_time_ms);
CREATE INDEX IF NOT EXISTS idx_gantry_key_dir_time
    ON gantry_events(gantry_key, direction, upload_time_ms);
CREATE INDEX IF NOT EXISTS idx_gantry_plate_time
    ON gantry_events(plate_number, upload_time_ms);

-- 双维度时空索引：时间驱动 / 里程驱动
CREATE INDEX IF NOT EXISTS idx_fiber_time_mileage
    ON fiber_points(time_ms, mileage);
CREATE INDEX IF NOT EXISTS idx_fiber_mileage_time
    ON fiber_points(mileage, time_ms);
CREATE INDEX IF NOT EXISTS idx_fiber_track_time
    ON fiber_points(track_id, time_ms);

CREATE INDEX IF NOT EXISTS idx_tracks_time
    ON tracks(t_start_ms, t_end_ms);
CREATE INDEX IF NOT EXISTS idx_tracks_mileage
    ON tracks(mileage_min, mileage_max);
CREATE INDEX IF NOT EXISTS idx_labels_track
    ON labels(dataset_id, track_id, direction);

CREATE INDEX IF NOT EXISTS idx_crossing_gantry_time
    ON fiber_crossings(gantry_key, direction, avg_time_ms);
CREATE INDEX IF NOT EXISTS idx_crossing_track
    ON fiber_crossings(track_id, direction, avg_time_ms);
CREATE INDEX IF NOT EXISTS idx_crossing_time
    ON fiber_crossings(avg_time_ms);
"""

DriveMode = Literal["auto", "time", "mileage"]


@dataclass
class IngestStats:
    dataset_id: str
    gantry_rows: int
    fiber_rows: int
    track_rows: int
    crossing_rows: int
    elapsed_s: float
    db_path: str


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("PRAGMA cache_size=-200000")  # ~200MB
    return con


def init_schema(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA_SQL)
    # 兼容旧库：补齐 feature_source 列
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(fiber_crossings)").fetchall()}
        if cols and "feature_source" not in cols:
            con.execute(
                "ALTER TABLE fiber_crossings "
                "ADD COLUMN feature_source TEXT NOT NULL DEFAULT 'observed'"
            )
    except sqlite3.Error:
        pass
    con.commit()


def _estimate_selectivity(
    con: sqlite3.Connection,
    t0: int,
    t1: int,
    m0: float,
    m1: float,
) -> DriveMode:
    """粗估选择度：行数更少的维度作为驱动索引."""
    t_cnt = con.execute(
        "SELECT COUNT(*) FROM fiber_points WHERE time_ms BETWEEN ? AND ?",
        (t0, t1),
    ).fetchone()[0]
    m_cnt = con.execute(
        "SELECT COUNT(*) FROM fiber_points WHERE mileage BETWEEN ? AND ?",
        (m0, m1),
    ).fetchone()[0]
    if t_cnt <= m_cnt:
        return "time"
    return "mileage"


def query_fiber_spatiotemporal(
    con: sqlite3.Connection,
    t_start_ms: int,
    t_end_ms: int,
    mileage_lo: float,
    mileage_hi: float,
    *,
    direction: int | None = None,
    drive: DriveMode = "auto",
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """时间∩里程 时空查询；drive=auto 时按选择度选时间或里程索引."""
    if drive == "auto":
        drive = _estimate_selectivity(con, t_start_ms, t_end_ms, mileage_lo, mileage_hi)

    # 用 +0 提示优化器优先使用对应复合索引前缀（SQLite 仍可能自选）
    if drive == "time":
        sql = """
            SELECT time_ms, track_id, direction, mileage, speed, lane, type_code
            FROM fiber_points
            WHERE time_ms BETWEEN ? AND ?
              AND mileage BETWEEN ? AND ?
        """
        params: list[Any] = [t_start_ms, t_end_ms, mileage_lo, mileage_hi]
    else:
        sql = """
            SELECT time_ms, track_id, direction, mileage, speed, lane, type_code
            FROM fiber_points
            WHERE mileage BETWEEN ? AND ?
              AND time_ms BETWEEN ? AND ?
        """
        params = [mileage_lo, mileage_hi, t_start_ms, t_end_ms]

    if direction is not None:
        sql += " AND direction = ?"
        params.append(direction)
    sql += " ORDER BY time_ms, mileage"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)

    # 强制索引提示（SQLite INDEXED BY）
    if drive == "time":
        sql = sql.replace(
            "FROM fiber_points",
            "FROM fiber_points INDEXED BY idx_fiber_time_mileage",
            1,
        )
    else:
        sql = sql.replace(
            "FROM fiber_points",
            "FROM fiber_points INDEXED BY idx_fiber_mileage_time",
            1,
        )

    rows = con.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def query_gantry_window(
    con: sqlite3.Connection,
    t_start_ms: int,
    t_end_ms: int,
    *,
    gantry_key: str | None = None,
    direction: int | None = None,
    plate_number: str | None = None,
) -> list[dict[str, Any]]:
    clauses = ["upload_time_ms BETWEEN ? AND ?"]
    params: list[Any] = [t_start_ms, t_end_ms]
    if gantry_key is not None:
        clauses.append("gantry_key = ?")
        params.append(gantry_key)
    if direction is not None:
        clauses.append("direction = ?")
        params.append(direction)
    if plate_number is not None:
        clauses.append("plate_number = ?")
        params.append(plate_number)
    sql = f"""
        SELECT * FROM gantry_events
        WHERE {' AND '.join(clauses)}
        ORDER BY upload_time_ms
    """
    return [dict(r) for r in con.execute(sql, params).fetchall()]


def query_track_points(
    con: sqlite3.Connection,
    track_id: str,
    *,
    direction: int | None = None,
) -> list[dict[str, Any]]:
    if direction is None:
        rows = con.execute(
            """
            SELECT time_ms, track_id, direction, mileage, speed, lane, type_code
            FROM fiber_points INDEXED BY idx_fiber_track_time
            WHERE track_id = ?
            ORDER BY time_ms
            """,
            (track_id,),
        ).fetchall()
    else:
        rows = con.execute(
            """
            SELECT time_ms, track_id, direction, mileage, speed, lane, type_code
            FROM fiber_points INDEXED BY idx_fiber_track_time
            WHERE track_id = ? AND direction = ?
            ORDER BY time_ms
            """,
            (track_id, direction),
        ).fetchall()
    return [dict(r) for r in rows]


def list_tracks(
    con: sqlite3.Connection,
    *,
    t_start_ms: int | None = None,
    t_end_ms: int | None = None,
    mileage_lo: float | None = None,
    mileage_hi: float | None = None,
    min_points: int = 1,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    clauses = ["point_count >= ?"]
    params: list[Any] = [min_points]
    if t_start_ms is not None and t_end_ms is not None:
        clauses.append("t_end_ms >= ? AND t_start_ms <= ?")
        params.extend([t_start_ms, t_end_ms])
    if mileage_lo is not None and mileage_hi is not None:
        clauses.append("mileage_max >= ? AND mileage_min <= ?")
        params.extend([mileage_lo, mileage_hi])
    sql = f"""
        SELECT * FROM tracks
        WHERE {' AND '.join(clauses)}
        ORDER BY point_count DESC, t_start_ms
        LIMIT ?
    """
    params.append(limit)
    return [dict(r) for r in con.execute(sql, params).fetchall()]


def list_gantry_meta(con: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in con.execute("SELECT * FROM gantry_meta ORDER BY gantry_key").fetchall()]


def dataset_info(con: sqlite3.Connection) -> dict[str, Any] | None:
    row = con.execute("SELECT * FROM datasets LIMIT 1").fetchone()
    return dict(row) if row else None


def add_label(
    con: sqlite3.Connection,
    *,
    dataset_id: str,
    track_id: str,
    direction: int,
    gantry_uid: str,
    gantry_key: str,
    plate_number: str,
    upload_time_ms: int,
    note: str = "",
) -> None:
    from datetime import datetime, timezone

    # 同一抓拍只保留一条标注（便于改绑轨迹 / 续标）
    con.execute(
        "DELETE FROM labels WHERE dataset_id=? AND gantry_uid=?",
        (dataset_id, gantry_uid),
    )
    con.execute(
        """
        INSERT INTO labels (
            dataset_id, track_id, direction, gantry_uid, gantry_key,
            plate_number, upload_time_ms, status, note, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?)
        """,
        (
            dataset_id,
            track_id,
            direction,
            gantry_uid,
            gantry_key,
            plate_number,
            upload_time_ms,
            note,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    con.commit()


def list_labels(
    con: sqlite3.Connection,
    dataset_id: str | None = None,
    plate_number: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if dataset_id:
        clauses.append("dataset_id=?")
        params.append(dataset_id)
    if plate_number:
        clauses.append("plate_number=?")
        params.append(plate_number)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = con.execute(
        f"SELECT * FROM labels {where} ORDER BY upload_time_ms ASC, created_at DESC",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def delete_label(con: sqlite3.Connection, label_id: int) -> None:
    con.execute("DELETE FROM labels WHERE label_id=?", (label_id,))
    con.commit()


def delete_labels(con: sqlite3.Connection, label_ids: list[int]) -> int:
    if not label_ids:
        return 0
    placeholders = ",".join("?" * len(label_ids))
    con.execute(
        f"DELETE FROM labels WHERE label_id IN ({placeholders})",
        [int(x) for x in label_ids],
    )
    con.commit()
    return len(label_ids)


def _format_upload_time_cst(upload_time_ms: int) -> str:
    from datetime import datetime, timedelta, timezone

    cst = timezone(timedelta(hours=8))
    return datetime.fromtimestamp(int(upload_time_ms) / 1000.0, tz=cst).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _direction_cn(direction: Any) -> str:
    try:
        d = int(direction)
    except (TypeError, ValueError):
        return str(direction or "")
    return {1: "港澳向", 2: "北京向"}.get(d, str(d))


def _status_cn(status: Any) -> str:
    s = str(status or "")
    return {"confirmed": "已确认", "rejected": "已拒绝"}.get(s, s or "已确认")


def build_plate_segments(label_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按车牌、行驶时间序，把连续相同 track_id 压成 segments（中文字段）."""
    by_plate: dict[str, list[dict[str, Any]]] = {}
    for r in label_rows:
        plate = str(r.get("plate_number") or r.get("车牌号") or "")
        by_plate.setdefault(plate, []).append(r)
    out: list[dict[str, Any]] = []
    for plate, rows in sorted(by_plate.items()):
        rows = sorted(
            rows,
            key=lambda x: int(x.get("upload_time_ms") or x.get("抓拍时间毫秒") or 0),
        )
        segments: list[dict[str, Any]] = []
        cur_tid: str | None = None
        cur_gantries: list[str] = []
        cur_times: list[int] = []
        for r in rows:
            tid = str(r.get("track_id") or r.get("轨迹ID") or "")
            gk = str(r.get("gantry_key") or r.get("卡口") or "")
            ts = int(r.get("upload_time_ms") or r.get("抓拍时间毫秒") or 0)
            if cur_tid is None:
                cur_tid = tid
                cur_gantries = [gk]
                cur_times = [ts]
            elif tid == cur_tid:
                cur_gantries.append(gk)
                cur_times.append(ts)
            else:
                segments.append(
                    {
                        "轨迹ID": cur_tid,
                        "卡口列表": cur_gantries,
                        "段起始抓拍时间毫秒": cur_times[0],
                        "段结束抓拍时间毫秒": cur_times[-1],
                        "段起始抓拍时间": _format_upload_time_cst(cur_times[0]),
                        "段结束抓拍时间": _format_upload_time_cst(cur_times[-1]),
                    }
                )
                cur_tid = tid
                cur_gantries = [gk]
                cur_times = [ts]
        if cur_tid is not None:
            segments.append(
                {
                    "轨迹ID": cur_tid,
                    "卡口列表": cur_gantries,
                    "段起始抓拍时间毫秒": cur_times[0],
                    "段结束抓拍时间毫秒": cur_times[-1],
                    "段起始抓拍时间": _format_upload_time_cst(cur_times[0]),
                    "段结束抓拍时间": _format_upload_time_cst(cur_times[-1]),
                }
            )
        out.append(
            {
                "车牌号": plate,
                "标注条数": len(rows),
                "分段数": len(segments),
                "分段": segments,
            }
        )
    return out


def export_labels(
    con: sqlite3.Connection,
    out_dir: Path,
    *,
    dataset_id: str | None = None,
    stem: str | None = None,
    rows: list[dict[str, Any]] | None = None,
) -> dict[str, Path]:
    """导出真值为一个中文字段 JSON：逐条标注 + 车牌汇总.

    rows 若给定则导出该列表（用于示例预览）；否则读库内 labels。
    """
    import json
    from datetime import datetime, timezone

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if rows is None:
        rows = list_labels(con, dataset_id=dataset_id)
    else:
        rows = list(rows)

    info = dataset_info(con) or {}
    ds = dataset_id or info.get("dataset_id") or "dataset"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    base = stem or f"真值_{ds}_{stamp}"

    internal_rows: list[dict[str, Any]] = []
    flat_cn: list[dict[str, Any]] = []
    for r in rows:
        upload_ms = int(r["upload_time_ms"])
        direction = r.get("direction")
        internal = {
            "label_id": r.get("label_id"),
            "dataset_id": r.get("dataset_id", ds),
            "plate_number": r.get("plate_number"),
            "gantry_key": r.get("gantry_key"),
            "direction": direction,
            "upload_time_ms": upload_ms,
            "track_id": r.get("track_id"),
            "status": r.get("status", "confirmed"),
            "note": r.get("note", ""),
        }
        internal_rows.append(internal)
        flat_cn.append(
            {
                "标注ID": internal["label_id"],
                "数据集": internal["dataset_id"],
                "车牌号": internal["plate_number"],
                "卡口": internal["gantry_key"],
                "方向代码": direction,
                "方向": _direction_cn(direction),
                "抓拍时间毫秒": upload_ms,
                "抓拍时间": _format_upload_time_cst(upload_ms),
                "轨迹ID": internal["track_id"],
                "状态": _status_cn(internal["status"]),
                "备注": internal["note"] or "",
            }
        )

    main_json_path = out_dir / f"{base}.json"
    payload = {
        "数据集": ds,
        "导出时间": datetime.now(timezone.utc).astimezone().isoformat(),
        "标注条数": len(flat_cn),
        "车牌数": len({str(x["车牌号"]) for x in flat_cn}),
        "逐条标注": flat_cn,
        "车牌汇总": build_plate_segments(internal_rows),
    }
    main_json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {"json": main_json_path}


def save_ui_state(con: sqlite3.Connection, dataset_id: str, last_plate: str | None) -> None:
    from datetime import datetime, timezone

    init_schema(con)
    con.execute(
        """
        INSERT INTO label_ui_state (dataset_id, last_plate, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(dataset_id) DO UPDATE SET
            last_plate=excluded.last_plate,
            updated_at=excluded.updated_at
        """,
        (dataset_id, last_plate, datetime.now(timezone.utc).isoformat()),
    )
    con.commit()


def load_ui_state(con: sqlite3.Connection, dataset_id: str) -> dict[str, Any] | None:
    init_schema(con)
    row = con.execute(
        "SELECT * FROM label_ui_state WHERE dataset_id=?",
        (dataset_id,),
    ).fetchone()
    return dict(row) if row else None


def labeled_gantry_uids_for_plate(
    con: sqlite3.Connection,
    dataset_id: str,
    plate_number: str,
    *,
    exclude_gantries: frozenset[str] | None = EXCLUDED_GANTRY_KEYS,
) -> set[str]:
    if exclude_gantries:
        placeholders = ",".join("?" * len(exclude_gantries))
        rows = con.execute(
            f"""
            SELECT gantry_uid FROM labels
            WHERE dataset_id=? AND plate_number=? AND status='confirmed'
              AND gantry_key NOT IN ({placeholders})
            """,
            (dataset_id, plate_number, *sorted(exclude_gantries)),
        ).fetchall()
    else:
        rows = con.execute(
            """
            SELECT gantry_uid FROM labels
            WHERE dataset_id=? AND plate_number=? AND status='confirmed'
            """,
            (dataset_id, plate_number),
        ).fetchall()
    return {str(r["gantry_uid"]) for r in rows}


def plate_label_counts(
    con: sqlite3.Connection,
    dataset_id: str,
    *,
    exclude_gantries: frozenset[str] | None = EXCLUDED_GANTRY_KEYS,
) -> dict[str, int]:
    """plate_number -> 已标注卡口抓拍数（可排除指定卡口）."""
    if exclude_gantries:
        placeholders = ",".join("?" * len(exclude_gantries))
        rows = con.execute(
            f"""
            SELECT plate_number, COUNT(DISTINCT gantry_uid) AS n
            FROM labels
            WHERE dataset_id=? AND status='confirmed'
              AND gantry_key NOT IN ({placeholders})
            GROUP BY plate_number
            """,
            (dataset_id, *sorted(exclude_gantries)),
        ).fetchall()
    else:
        rows = con.execute(
            """
            SELECT plate_number, COUNT(DISTINCT gantry_uid) AS n
            FROM labels
            WHERE dataset_id=? AND status='confirmed'
            GROUP BY plate_number
            """,
            (dataset_id,),
        ).fetchall()
    return {str(r["plate_number"]): int(r["n"]) for r in rows}


def _track_ids_for_intersection(tracks: list[dict[str, Any]] | None) -> set[str]:
    """参与卡口交集的轨迹：排除「没进穿越段」(不算 Δ) 的候选."""
    out: set[str] = set()
    for t in tracks or []:
        if t.get("compute_delta") is False:
            continue
        if str(t.get("feature_source") or "") == "not_entered":
            continue
        out.add(str(t["track_id"]))
    return out


def compute_track_intersection(
    capture_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """全卡口候选交集；best_track 按综合 Δ（Δt秒+Δm+Δ车道）最小选取.

    各卡口「没进穿越段」的候选不参与交集。
    """
    sets: list[set[str]] = []
    for row in capture_rows:
        ids = _track_ids_for_intersection(row.get("tracks"))
        if not ids:
            continue
        sets.append(ids)

    total = len(sets)
    if total == 0:
        return {
            "intersection": [],
            "soft_tracks": [],
            "best_track": None,
            "gantry_with_candidates": 0,
            "is_hard": False,
        }

    hard = set.intersection(*sets) if sets else set()
    from collections import Counter

    cnt: Counter[str] = Counter()
    for s in sets:
        cnt.update(s)
    soft = sorted(
        ((tid, n, total) for tid, n in cnt.items()),
        key=lambda x: (-x[1], x[0]),
    )

    pool = list(hard) if hard else ([soft[0][0]] if soft else [])
    scored = []
    for tid in pool:
        sc, n = track_combined_delta_score(capture_rows, tid)
        scored.append((tid, sc, n))
    scored.sort(key=lambda x: (x[1], x[0]))
    best = scored[0][0] if scored else None
    if hard:
        inter_sorted = [t for t, _, _ in sorted(
            ((tid, *track_combined_delta_score(capture_rows, tid)) for tid in hard),
            key=lambda x: (x[1], x[0]),
        )]
    else:
        inter_sorted = []

    return {
        "intersection": inter_sorted,
        "soft_tracks": soft,
        "best_track": best,
        "gantry_with_candidates": total,
        "is_hard": bool(hard),
    }


def track_combined_delta_score(
    capture_rows: list[dict[str, Any]],
    track_id: str,
) -> tuple[float, int]:
    """综合 Δ = Σ(Δt秒 + Δm + Δ车道)，返回 (score, 命中卡口数).

    跳过「没进穿越段」等未计算 Δ 的候选。
    """
    tid = str(track_id)
    score = 0.0
    n = 0
    for row in capture_rows:
        for t in row.get("tracks") or []:
            if str(t["track_id"]) != tid:
                continue
            if t.get("compute_delta") is False or t.get("best_dt_ms") is None:
                break
            dt_s = float(t["best_dt_ms"]) / 1000.0
            dm = float(t.get("best_dm_m") or 0)
            dl = float(t["lane_delta"]) if t.get("lane_delta") is not None else 0.0
            score += dt_s + dm + dl
            n += 1
            break
    return score, n


def travel_order_indices(capture_rows: list[dict[str, Any]]) -> list[int]:
    """按抓拍时间排序 = 行驶顺序."""
    return sorted(
        range(len(capture_rows)),
        key=lambda i: int(capture_rows[i]["capture"]["upload_time_ms"]),
    )


def cumulative_intersection_up_to(
    capture_rows: list[dict[str, Any]],
    selected_idx: int,
    *,
    start_idx: int | None = None,
) -> dict[str, Any]:
    """按行驶顺序，从 start_idx 累积到 selected_idx（含）的轨迹交集.

    各卡口来源为「没进穿越段」的候选不参与该卡口的交集集合。

    start_idx 默认=行驶顺序第一个卡口。若 start 在 selected 之后，则交换两端。

    返回:
      intersection: 累积交集 track_id（按综合Δ排序）
      chain: [(gantry_key, n_candidates, n_after_intersect), ...]
      chain_text: 如 "KKJK-27(12)→∩KKJK-24(3)"
      best_track: 综合Δ最小
      start_idx / end_idx: 实际使用的起止索引
      ordered_indices: 段内卡口索引（行驶顺序）
    """
    empty = {
        "intersection": [],
        "chain": [],
        "chain_text": "—",
        "best_track": None,
        "ordered_indices": [],
        "start_idx": None,
        "end_idx": None,
        "scores": {},
    }
    if not capture_rows or selected_idx < 0 or selected_idx >= len(capture_rows):
        return empty

    ordered = travel_order_indices(capture_rows)
    pos = {i: k for k, i in enumerate(ordered)}
    end = selected_idx
    start = start_idx if start_idx is not None else ordered[0]
    if start not in pos:
        start = ordered[0]
    if end not in pos:
        return empty
    # 保证行驶顺序 start ≤ end
    if pos[start] > pos[end]:
        start, end = end, start

    prefix = [i for i in ordered if pos[start] <= pos[i] <= pos[end]]

    running: set[str] | None = None
    chain: list[tuple[str, int, int]] = []
    prefix_rows: list[dict[str, Any]] = []

    for i in prefix:
        row = capture_rows[i]
        gk = str(row["capture"]["gantry_key"])
        ids = _track_ids_for_intersection(row.get("tracks"))
        n_cand = len(ids)
        if running is None:
            running = set(ids)
        else:
            running &= ids
        chain.append((gk, n_cand, len(running)))
        prefix_rows.append(row)

    inter = sorted(running or [])
    scored = []
    for tid in inter:
        sc, n = track_combined_delta_score(prefix_rows, tid)
        scored.append((tid, sc, n))
    scored.sort(key=lambda x: (x[1], x[0]))
    inter_sorted = [t for t, _, _ in scored]
    best = inter_sorted[0] if inter_sorted else None

    parts = []
    for j, (gk, n_cand, n_inter) in enumerate(chain):
        if j == 0:
            parts.append(f"{gk}({n_cand})")
        else:
            parts.append(f"∩{gk}→{n_inter}")
    chain_text = " → ".join(parts) if parts else "—"

    return {
        "intersection": inter_sorted,
        "chain": chain,
        "chain_text": chain_text,
        "best_track": best,
        "ordered_indices": prefix,
        "start_idx": start,
        "end_idx": end,
        "scores": {t: s for t, s, _ in scored},
        "segment_rows": prefix_rows,
    }


def pick_best_track_by_delta(
    capture_rows: list[dict[str, Any]],
    candidate_ids: list[str] | set[str],
) -> str | None:
    """在候选轨迹中选综合Δ最小者."""
    best_tid = None
    best_sc = float("inf")
    for tid in candidate_ids:
        sc, n = track_combined_delta_score(capture_rows, str(tid))
        if n <= 0:
            continue
        if sc < best_sc or (sc == best_sc and (best_tid is None or str(tid) < best_tid)):
            best_sc = sc
            best_tid = str(tid)
    return best_tid


def _ingest_meta(con: sqlite3.Connection, mapping_path: Path) -> dict:
    mapping = load_gantry_mapping(mapping_path)
    con.execute("DELETE FROM gantry_meta")
    for meta in mapping.values():
        con.execute(
            """
            INSERT INTO gantry_meta (
                gantry_key, direction, direction_name, gantry_mileage,
                cross_lo, cross_hi, ips_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                meta.gantry_key,
                meta.direction,
                meta.direction_name,
                meta.gantry_mileage,
                meta.cross_lo,
                meta.cross_hi,
                json.dumps(sorted(meta.ips), ensure_ascii=False),
            ),
        )
    return mapping


def _ingest_gantry(
    con: sqlite3.Connection,
    gantry_path: Path,
    mapping: dict,
    dataset_id: str,
) -> int:
    """入库卡口事件：仅支持最新 JSONL 格式
    每行 = [{collectTime, deviceId, location:{ip, LocationInfoList:[...]}}]
    LocationInfoList 字段: picLicense, picTime, laneNum, licenseColor, vehicleType
    """
    ip_map = ip_to_gantry_key(mapping)
    con.execute("DELETE FROM gantry_events WHERE dataset_id=?", (dataset_id,))
    batch: list[tuple] = []
    n = 0

    def flush() -> None:
        nonlocal batch, n
        if not batch:
            return
        con.executemany(
            """
            INSERT OR REPLACE INTO gantry_events (
                gantry_uid, dataset_id, gantry_key, direction, plate_number,
                upload_time, upload_time_ms, head_lane_code, plate_color,
                toll_fee_vehicle_type, vehicle_class, gantry_mileage,
                is_default_plate, device_id, ip
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
        n += len(batch)
        batch = []

    with gantry_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            # 兼容两种格式：直接数组 或 {ingestTime, data: [...]}
            if isinstance(d, dict) and "data" in d:
                items = d["data"]
            elif isinstance(d, list):
                items = d
            else:
                raise ValueError(
                    f"卡口 JSONL 期望每行为数组或 {{ingestTime, data}}，实际为 {type(d).__name__}"
                )
            for item in items:
                loc = item.get("location") or {}
                ip_raw = loc.get("ip", "")
                ip = normalize_ip(ip_raw)
                meta_key = ip_map.get(ip)
                if meta_key is None:
                    continue
                meta = mapping[meta_key]
                for info in loc.get("LocationInfoList") or []:
                    pic_time = info["picTime"]
                    upload_ms = gantry_time_to_ms(pic_time)
                    plate = info["picLicense"]
                    vehicle_type = int(info.get("vehicleType") or 0)
                    plate_color = int(info.get("licenseColor") or 0)
                    uid = sha1_hex(
                        meta.gantry_key, str(meta.direction), plate, str(upload_ms)
                    )
                    batch.append(
                        (
                            uid,
                            dataset_id,
                            meta.gantry_key,
                            meta.direction,
                            plate,
                            pic_time,
                            upload_ms,
                            int(info["laneNum"]),
                            plate_color,
                            vehicle_type,
                            gantry_vehicle_class(vehicle_type),
                            meta.gantry_mileage,
                            1 if str(plate).startswith("默") else 0,
                            item.get("deviceId", ""),
                            ip_raw,
                        )
                    )
                    if len(batch) >= 2000:
                        flush()
    flush()
    return n


def _ingest_fiber(
    con: sqlite3.Connection,
    fiber_path: Path,
    dataset_id: str,
    batch_size: int = 20000,
) -> int:
    """入库光纤点：仅支持最新 TDATA 字段
    ID, Direct, Tpointno, Speed, Wayno, Type, Boolean
    """
    con.execute("DELETE FROM fiber_points WHERE dataset_id=?", (dataset_id,))
    batch: list[tuple] = []
    n = 0

    def flush() -> None:
        nonlocal batch, n
        if not batch:
            return
        con.executemany(
            """
            INSERT INTO fiber_points (
                dataset_id, time_ms, track_id, direction, mileage,
                speed, lane, type_code, sn, boolean_flag
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
        n += len(batch)
        batch = []

    with fiber_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            time_ms = int(d["TIME"])
            sn = d.get("SN")
            for p in d.get("TDATA") or []:
                batch.append(
                    (
                        dataset_id,
                        time_ms,
                        str(p["ID"]),
                        int(p["Direct"]),
                        float(p["Tpointno"]),
                        float(p.get("Speed", 0.0) or 0.0),
                        int(p.get("Wayno", 0) or 0),
                        int(p.get("Type", 0) or 0),
                        sn,
                        int(p["Boolean"]) if p.get("Boolean") is not None else None,
                    )
                )
                if len(batch) >= batch_size:
                    flush()
                    if n and n % 200_000 == 0:
                        print(f"  fiber_points ingested: {n:,}")
    flush()
    return n


def _rebuild_tracks(con: sqlite3.Connection, dataset_id: str) -> int:
    con.execute("DELETE FROM tracks WHERE dataset_id=?", (dataset_id,))
    con.execute(
        """
        INSERT INTO tracks (
            dataset_id, track_id, direction, t_start_ms, t_end_ms,
            mileage_min, mileage_max, point_count, avg_speed
        )
        SELECT
            dataset_id,
            track_id,
            direction,
            MIN(time_ms),
            MAX(time_ms),
            MIN(mileage),
            MAX(mileage),
            COUNT(*),
            AVG(speed)
        FROM fiber_points
        WHERE dataset_id = ?
        GROUP BY dataset_id, track_id, direction
        """,
        (dataset_id,),
    )
    return con.execute(
        "SELECT COUNT(*) FROM tracks WHERE dataset_id=?", (dataset_id,)
    ).fetchone()[0]


def _fiber_vehicle_class(type_code: int) -> str:
    return "small" if int(type_code) == 0 else "large"


def _mileage_velocity(speed: float, direction: int) -> float:
    """光纤 speed 为速率；里程速度按行车方向带符号."""
    s = abs(float(speed))
    return s if int(direction) == 1 else -s


def _is_before_crossing(mileage: float, cross_lo: float, cross_hi: float, direction: int) -> bool:
    if int(direction) == 1:
        return mileage < cross_lo
    return mileage > cross_hi


def _is_after_crossing(mileage: float, cross_lo: float, cross_hi: float, direction: int) -> bool:
    if int(direction) == 1:
        return mileage > cross_hi
    return mileage < cross_lo


def _is_inside_crossing(mileage: float, cross_lo: float, cross_hi: float) -> bool:
    return cross_lo <= mileage <= cross_hi


def _distance_to_crossing_segment(
    mileage: float, cross_lo: float, cross_hi: float
) -> float:
    """点到穿越段 [lo,hi] 的里程距离（段内为 0）."""
    m = float(mileage)
    if m < cross_lo:
        return cross_lo - m
    if m > cross_hi:
        return m - cross_hi
    return 0.0


def _pick_closest_point(
    points: list[tuple],
    cross_lo: float,
    cross_hi: float,
) -> tuple | None:
    """取距离穿越段最近的点；同距时取时间更晚者."""
    if not points:
        return None
    return min(
        points,
        key=lambda p: (
            _distance_to_crossing_segment(float(p[1]), cross_lo, cross_hi),
            -int(p[0]),
        ),
    )


def _crossing_row(
    *,
    dataset_id: str,
    track_id: str,
    direction: int,
    gantry_key: str,
    crossing_index: int,
    avg_time_ms: int,
    avg_mileage: float,
    avg_speed: float,
    mode_lane: int,
    type_code: int,
    point_count: int,
    t_enter_ms: int,
    t_exit_ms: int,
    mileage_min: float,
    mileage_max: float,
    cross_lo: float,
    cross_hi: float,
    points_json: str,
    feature_source: str,
) -> tuple:
    fiber_uid = f"{track_id}|{gantry_key}|{crossing_index}"
    if feature_source != "observed":
        fiber_uid = f"{fiber_uid}|{feature_source}"
    return (
        fiber_uid,
        dataset_id,
        track_id,
        direction,
        gantry_key,
        crossing_index,
        int(avg_time_ms),
        float(avg_mileage),
        float(avg_speed),
        int(mode_lane),
        _fiber_vehicle_class(type_code),
        int(type_code),
        int(point_count),
        int(t_enter_ms),
        int(t_exit_ms),
        float(mileage_min),
        float(mileage_max),
        float(cross_lo),
        float(cross_hi),
        points_json,
        feature_source,
    )


def _aggregate_observed_segment(
    *,
    dataset_id: str,
    track_id: str,
    direction: int,
    gantry_key: str,
    crossing_index: int,
    cross_lo: float,
    cross_hi: float,
    points: list[tuple],
) -> tuple:
    """points: (time_ms, mileage, speed, lane, type_code)"""
    from collections import Counter
    from statistics import mean

    times = [p[0] for p in points]
    miles = [p[1] for p in points]
    speeds = [p[2] for p in points]
    lanes = Counter(p[3] for p in points)
    types = Counter(p[4] for p in points)
    type_mode = types.most_common(1)[0][0]
    points_json = json.dumps(
        [
            {
                "TIME_ms": p[0],
                "tpointno": p[1],
                "speed": p[2],
                "wayno": p[3],
                "type": p[4],
            }
            for p in points
        ],
        ensure_ascii=False,
    )
    return _crossing_row(
        dataset_id=dataset_id,
        track_id=track_id,
        direction=direction,
        gantry_key=gantry_key,
        crossing_index=crossing_index,
        avg_time_ms=int(mean(times)),
        avg_mileage=float(mean(miles)),
        avg_speed=float(mean(speeds)),
        mode_lane=int(lanes.most_common(1)[0][0]),
        type_code=int(type_mode),
        point_count=len(points),
        t_enter_ms=int(min(times)),
        t_exit_ms=int(max(times)),
        mileage_min=float(min(miles)),
        mileage_max=float(max(miles)),
        cross_lo=cross_lo,
        cross_hi=cross_hi,
        points_json=points_json,
        feature_source="observed",
    )


def _synthesize_cv_crossing(
    *,
    dataset_id: str,
    track_id: str,
    direction: int,
    gantry_key: str,
    crossing_index: int,
    cross_lo: float,
    cross_hi: float,
    gantry_mileage: float,
    ref: tuple,
    feature_source: str,
) -> tuple | None:
    """匀速插值到抓拍线（卡口前 22m）.

    ref: (time_ms, mileage, speed, lane, type_code)
    feature_source: back_interp | forward_interp
    """
    t_ref, m_ref, speed, lane, typ = ref
    target = expected_mileage(float(gantry_mileage), int(direction))
    v = _mileage_velocity(speed, direction)
    if abs(v) < 1e-3:
        return None
    dt_s = (target - float(m_ref)) / v
    t_star = int(t_ref + dt_s * 1000.0)
    points_json = json.dumps(
        [
            {
                "TIME_ms": int(t_ref),
                "tpointno": float(m_ref),
                "speed": float(speed),
                "wayno": int(lane),
                "type": int(typ),
                "role": "ref",
            },
            {
                "TIME_ms": t_star,
                "tpointno": target,
                "speed": float(speed),
                "wayno": int(lane),
                "type": int(typ),
                "role": "synthetic",
            },
        ],
        ensure_ascii=False,
    )
    return _crossing_row(
        dataset_id=dataset_id,
        track_id=track_id,
        direction=direction,
        gantry_key=gantry_key,
        crossing_index=crossing_index,
        avg_time_ms=t_star,
        avg_mileage=target,
        avg_speed=float(speed),
        mode_lane=int(lane),
        type_code=int(typ),
        point_count=0,
        t_enter_ms=t_star,
        t_exit_ms=t_star,
        mileage_min=target,
        mileage_max=target,
        cross_lo=cross_lo,
        cross_hi=cross_hi,
        points_json=points_json,
        feature_source=feature_source,
    )


def _features_for_track_gantry(
    *,
    dataset_id: str,
    track_id: str,
    direction: int,
    meta: dict[str, Any],
    points: list[tuple],
    gap_ms: int = 3000,
) -> list[tuple]:
    """对单条轨迹×单卡口生成穿越特征.

    1) 观测：穿越段（映射「卡口前约15–30m」）内有几个点，就用这几个点聚合
    2) 否则回插：段后点中取距穿越段最近者，匀速推到抓拍线（卡口前22m）
    3) 否则前插：段前点中取距穿越段最近者，匀速前推到抓拍线（卡口前22m）
    """
    gk = meta["gantry_key"]
    lo = float(meta["cross_lo"])
    hi = float(meta["cross_hi"])
    g_mile = float(meta["gantry_mileage"])
    out: list[tuple] = []

    # 1) 观测段：穿越段内点按时间连续性拆段后聚合
    active: list[tuple] = []
    crossing_index = 0
    last_t: int | None = None

    def close_obs() -> None:
        nonlocal active, crossing_index
        if not active:
            return
        out.append(
            _aggregate_observed_segment(
                dataset_id=dataset_id,
                track_id=track_id,
                direction=direction,
                gantry_key=gk,
                crossing_index=crossing_index,
                cross_lo=lo,
                cross_hi=hi,
                points=active,
            )
        )
        crossing_index += 1
        active = []

    for p in points:
        t_ms, mile = int(p[0]), float(p[1])
        inside = _is_inside_crossing(mile, lo, hi)
        if inside:
            if active and last_t is not None and (t_ms - last_t) > gap_ms:
                close_obs()
            active.append(p)
            last_t = t_ms
        else:
            if active:
                close_obs()
            last_t = None
    if active:
        close_obs()

    if out:
        return out

    # 2) 无观测点：回插 / 前插到抓拍线（卡口前22m）
    after_pts = [p for p in points if _is_after_crossing(float(p[1]), lo, hi, direction)]
    before_pts = [p for p in points if _is_before_crossing(float(p[1]), lo, hi, direction)]

    syn = None
    if after_pts:
        ref = _pick_closest_point(after_pts, lo, hi)
        syn = _synthesize_cv_crossing(
            dataset_id=dataset_id,
            track_id=track_id,
            direction=direction,
            gantry_key=gk,
            crossing_index=0,
            cross_lo=lo,
            cross_hi=hi,
            gantry_mileage=g_mile,
            ref=ref,
            feature_source="back_interp",
        )
    elif before_pts:
        # 取距离穿越段最近的段前点 → 匀速前插到抓拍线
        ref = _pick_closest_point(before_pts, lo, hi)
        syn = _synthesize_cv_crossing(
            dataset_id=dataset_id,
            track_id=track_id,
            direction=direction,
            gantry_key=gk,
            crossing_index=0,
            cross_lo=lo,
            cross_hi=hi,
            gantry_mileage=g_mile,
            ref=ref,
            feature_source="forward_interp",
        )
    if syn is not None:
        out.append(syn)
    return out


def build_crossings_from_points(
    con: sqlite3.Connection,
    dataset_id: str,
    *,
    gap_ms: int = 3000,
    before_m: float = 100.0,
    after_m: float = 600.0,
) -> int:
    """预计算穿越段特征（观测 + 匀速前/回插）写入 fiber_crossings.

    对每条轨迹、每个同向卡口：
    1. 若有点落入映射「穿越段」（卡口前约15–30m）→ 用这些点聚合为 observed
    2. 否则若已有点在穿越段之后 → 取距段最近的段后点回插到抓拍线（卡口前22m）
    3. 否则若点仍在穿越段之前 → 取距段最近的段前点前插到抓拍线（卡口前22m）
    仅当轨迹里程范围与卡口前100m~后600m 走廊有交集时才生成（避免无关轨迹）。
    """
    init_schema(con)
    metas = list_gantry_meta(con)
    if not metas:
        raise RuntimeError("gantry_meta 为空，无法生成穿越段")

    gantries_by_dir: dict[int, list[dict[str, Any]]] = {1: [], 2: []}
    for m in metas:
        gantries_by_dir[int(m["direction"])].append(m)

    con.execute("DELETE FROM fiber_crossings WHERE dataset_id=?", (dataset_id,))

    track_rows = con.execute(
        """
        SELECT track_id, direction, mileage_min, mileage_max FROM tracks
        WHERE dataset_id=?
        ORDER BY track_id, direction
        """,
        (dataset_id,),
    ).fetchall()

    batch: list[tuple] = []
    total = 0

    def flush() -> None:
        nonlocal batch, total
        if not batch:
            return
        con.executemany(
            """
            INSERT INTO fiber_crossings (
                fiber_uid, dataset_id, track_id, direction, gantry_key, crossing_index,
                avg_time_ms, avg_mileage, avg_speed, mode_lane, vehicle_class,
                fiber_type_mode, point_count, t_enter_ms, t_exit_ms,
                mileage_min, mileage_max, cross_lo, cross_hi, points_json, feature_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
        total += len(batch)
        batch = []

    for ti, tr in enumerate(track_rows):
        track_id = str(tr["track_id"])
        direction = int(tr["direction"])
        t_mmin = float(tr["mileage_min"])
        t_mmax = float(tr["mileage_max"])
        g_list = gantries_by_dir.get(direction) or []
        if not g_list:
            continue

        pts = con.execute(
            """
            SELECT time_ms, mileage, speed, lane, type_code
            FROM fiber_points
            WHERE dataset_id=? AND track_id=? AND direction=?
            ORDER BY time_ms
            """,
            (dataset_id, track_id, direction),
        ).fetchall()
        if not pts:
            continue
        point_tuples = [
            (int(p["time_ms"]), float(p["mileage"]), float(p["speed"]), int(p["lane"]), int(p["type_code"]))
            for p in pts
        ]

        for meta in g_list:
            c_lo, c_hi = mileage_window_around_gantry(
                float(meta["gantry_mileage"]),
                direction,
                before_m=before_m,
                after_m=after_m,
            )
            # 轨迹与卡口走廊无交集则跳过
            if t_mmax < c_lo or t_mmin > c_hi:
                continue
            rows = _features_for_track_gantry(
                dataset_id=dataset_id,
                track_id=track_id,
                direction=direction,
                meta=meta,
                points=point_tuples,
                gap_ms=gap_ms,
            )
            batch.extend(rows)
            if len(batch) >= 2000:
                flush()

        if (ti + 1) % 50 == 0:
            print(f"  crossings progress: {ti+1}/{len(track_rows)} tracks, {total+len(batch)} segs")

    flush()
    con.commit()
    return total


def query_crossings_near_capture(
    con: sqlite3.Connection,
    *,
    gantry_key: str,
    direction: int,
    upload_time_ms: int,
    time_pad_ms: int = 5_000,
) -> list[dict[str, Any]]:
    """用预计算穿越段表：卡口 + 方向 + avg_time ± pad."""
    t0 = upload_time_ms - time_pad_ms
    t1 = upload_time_ms + time_pad_ms
    rows = con.execute(
        """
        SELECT *
        FROM fiber_crossings
        WHERE gantry_key = ? AND direction = ?
          AND avg_time_ms BETWEEN ? AND ?
        ORDER BY ABS(avg_time_ms - ?) ASC, point_count DESC
        """,
        (gantry_key, direction, t0, t1, upload_time_ms),
    ).fetchall()
    return [dict(r) for r in rows]


def ingest_jsonl_to_sqlite(
    *,
    data_dir: Path,
    mapping_path: Path,
    db_path: Path,
    dataset_id: str | None = None,
    gantry_name: str = "Tr_gantry.jsonl",
    fiber_name: str = "Tr_fiber.jsonl",
) -> IngestStats:
    """从原始 JSONL 全量入库（覆盖同 dataset_id）."""
    t0 = time.time()
    data_dir = data_dir.resolve()
    mapping_path = mapping_path.resolve()
    db_path = db_path.resolve()
    dataset_id = dataset_id or data_dir.name

    gantry_path = data_dir / gantry_name
    fiber_path = data_dir / fiber_name
    if not gantry_path.exists():
        raise FileNotFoundError(gantry_path)
    if not fiber_path.exists():
        raise FileNotFoundError(fiber_path)

    con = connect(db_path)
    try:
        init_schema(con)
        print("Loading gantry meta...")
        mapping = _ingest_meta(con, mapping_path)
        print(f"  meta units: {len(mapping)}")

        print(f"Ingesting gantry: {gantry_path}")
        gantry_n = _ingest_gantry(con, gantry_path, mapping, dataset_id)
        print(f"  gantry_events: {gantry_n}")

        print(f"Ingesting fiber: {fiber_path}")
        fiber_n = _ingest_fiber(con, fiber_path, dataset_id)
        print(f"  fiber_points: {fiber_n}")

        print("Building tracks summary...")
        track_n = _rebuild_tracks(con, dataset_id)
        print(f"  tracks: {track_n}")

        # 标注已改为时空窗内点算 Δ，入库不再预计算穿越段
        con.execute("DELETE FROM fiber_crossings WHERE dataset_id=?", (dataset_id,))
        crossing_n = 0
        print("  fiber_crossings: skipped (labeling uses capture-window points)")

        stats = con.execute(
            """
            SELECT MIN(time_ms), MAX(time_ms), MIN(mileage), MAX(mileage)
            FROM fiber_points WHERE dataset_id=?
            """,
            (dataset_id,),
        ).fetchone()

        from datetime import datetime, timezone

        con.execute("DELETE FROM datasets WHERE dataset_id=?", (dataset_id,))
        con.execute(
            """
            INSERT INTO datasets (
                dataset_id, data_dir, mapping_path, created_at,
                gantry_rows, fiber_rows, track_rows,
                t_min_ms, t_max_ms, mileage_min, mileage_max
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                dataset_id,
                str(data_dir),
                str(mapping_path),
                datetime.now(timezone.utc).isoformat(),
                gantry_n,
                fiber_n,
                track_n,
                stats[0],
                stats[1],
                stats[2],
                stats[3],
            ),
        )
        con.execute("ANALYZE")
        con.commit()
    finally:
        con.close()

    elapsed = time.time() - t0
    return IngestStats(
        dataset_id=dataset_id,
        gantry_rows=gantry_n,
        fiber_rows=fiber_n,
        track_rows=track_n,
        crossing_rows=crossing_n,
        elapsed_s=elapsed,
        db_path=str(db_path),
    )


def candidates_for_track(
    con: sqlite3.Connection,
    track_id: str,
    direction: int,
    *,
    time_pad_ms: int = 10_000,
    mileage_pad_m: float = 50.0,
) -> list[dict[str, Any]]:
    """按轨迹途径各卡口穿越段，时空查询候选车牌."""
    points = query_track_points(con, track_id, direction=direction)
    if not points:
        return []
    metas = list_gantry_meta(con)
    metas = [m for m in metas if int(m["direction"]) == direction]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    for meta in metas:
        lo = float(meta["cross_lo"]) - mileage_pad_m
        hi = float(meta["cross_hi"]) + mileage_pad_m
        hit_times = [p["time_ms"] for p in points if lo <= p["mileage"] <= hi]
        if not hit_times:
            continue
        t0 = min(hit_times) - time_pad_ms
        t1 = max(hit_times) + time_pad_ms
        events = query_gantry_window(
            con,
            t0,
            t1,
            gantry_key=meta["gantry_key"],
            direction=direction,
        )
        for ev in events:
            if ev["gantry_uid"] in seen:
                continue
            seen.add(ev["gantry_uid"])
            # 与穿越时刻的最近时间差
            nearest = min(hit_times, key=lambda t: abs(t - ev["upload_time_ms"]))
            out.append(
                {
                    **ev,
                    "cross_lo": meta["cross_lo"],
                    "cross_hi": meta["cross_hi"],
                    "nearest_fiber_ms": nearest,
                    "dt_ms": abs(nearest - ev["upload_time_ms"]),
                }
            )
    out.sort(key=lambda x: (x["gantry_key"], x["dt_ms"]))
    return out


def mileage_window_around_gantry(
    gantry_mileage: float,
    direction: int,
    *,
    before_m: float = 100.0,
    after_m: float = 600.0,
) -> tuple[float, float]:
    """卡口前 before_m、后 after_m（沿行车方向）。

    港澳向(1)：里程递增 → [m-before, m+after]
    北京向(2)：里程递减 → [m-after, m+before]
    """
    if int(direction) == 2:
        return gantry_mileage - after_m, gantry_mileage + before_m
    return gantry_mileage - before_m, gantry_mileage + after_m


def list_multi_gantry_plates(
    con: sqlite3.Connection,
    *,
    min_gantries: int = 2,
    exclude_default: bool = True,
    exclude_gantries: frozenset[str] | None = EXCLUDED_GANTRY_KEYS,
) -> list[dict[str, Any]]:
    """出现在多个卡口的车牌（标注主入口）."""
    where = ["1=1"]
    params: list[Any] = []
    if exclude_default:
        where.append("is_default_plate = 0")
    if exclude_gantries:
        placeholders = ",".join("?" * len(exclude_gantries))
        where.append(f"gantry_key NOT IN ({placeholders})")
        params.extend(sorted(exclude_gantries))
    where_sql = " AND ".join(where)
    params.append(min_gantries)
    rows = con.execute(
        f"""
        SELECT
            plate_number,
            COUNT(DISTINCT gantry_key) AS gantry_count,
            COUNT(*) AS capture_count,
            MIN(upload_time_ms) AS t_start_ms,
            MAX(upload_time_ms) AS t_end_ms,
            MIN(direction) AS direction
        FROM gantry_events
        WHERE {where_sql}
        GROUP BY plate_number
        HAVING gantry_count >= ?
        ORDER BY gantry_count DESC, capture_count DESC, plate_number
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def plate_captures(
    con: sqlite3.Connection,
    plate_number: str,
    *,
    exclude_gantries: frozenset[str] | None = EXCLUDED_GANTRY_KEYS,
) -> list[dict[str, Any]]:
    if exclude_gantries:
        placeholders = ",".join("?" * len(exclude_gantries))
        rows = con.execute(
            f"""
            SELECT *
            FROM gantry_events
            WHERE plate_number = ?
              AND gantry_key NOT IN ({placeholders})
            ORDER BY upload_time_ms
            """,
            (plate_number, *sorted(exclude_gantries)),
        ).fetchall()
    else:
        rows = con.execute(
            """
            SELECT *
            FROM gantry_events
            WHERE plate_number = ?
            ORDER BY upload_time_ms
            """,
            (plate_number,),
        ).fetchall()
    return [dict(r) for r in rows]


def _window_relation_flags(
    window_points: list[dict[str, Any]],
    *,
    direction: int,
    cross_lo: float,
    cross_hi: float,
) -> dict[str, Any]:
    """窗内点相对穿越段的关系标记."""
    inside_pts: list[dict[str, Any]] = []
    before_pts: list[dict[str, Any]] = []
    after_pts: list[dict[str, Any]] = []
    for p in window_points:
        m = float(p["mileage"])
        if _is_inside_crossing(m, cross_lo, cross_hi):
            inside_pts.append(p)
        elif _is_before_crossing(m, cross_lo, cross_hi, direction):
            before_pts.append(p)
        elif _is_after_crossing(m, cross_lo, cross_hi, direction):
            after_pts.append(p)
    latest = max(window_points, key=lambda p: int(p["time_ms"]))
    latest_inside = _is_inside_crossing(float(latest["mileage"]), cross_lo, cross_hi)
    has_in = bool(inside_pts)
    has_before = bool(before_pts)
    has_after = bool(after_pts)
    only_inside = has_in and not has_before and not has_after
    only_before = has_before and not has_in and not has_after
    only_after = has_after and not has_in and not has_before
    straddle = (has_in + has_before + has_after) >= 2
    return {
        "inside_pts": inside_pts,
        "before_pts": before_pts,
        "after_pts": after_pts,
        "latest": latest,
        "latest_inside": latest_inside,
        "only_inside": only_inside,
        "only_before": only_before,
        "only_after": only_after,
        "straddle": straddle,
    }


def _dict_point_to_tuple(p: dict[str, Any]) -> tuple:
    return (
        int(p["time_ms"]),
        float(p["mileage"]),
        float(p.get("speed") or 0),
        int(p["lane"]),
        int(p.get("type_code") or 0),
    )


def _avg_inside_feature(inside_pts: list[dict[str, Any]]) -> dict[str, Any]:
    from statistics import mean

    times = [int(p["time_ms"]) for p in inside_pts]
    miles = [float(p["mileage"]) for p in inside_pts]
    speeds = [float(p.get("speed") or 0) for p in inside_pts]
    from collections import Counter

    lanes = Counter(int(p["lane"]) for p in inside_pts)
    types = Counter(int(p.get("type_code") or 0) for p in inside_pts)
    return {
        "time_ms": int(mean(times)),
        "mileage": float(mean(miles)),
        "speed": float(mean(speeds)),
        "lane": int(lanes.most_common(1)[0][0]),
        "type_code": int(types.most_common(1)[0][0]),
        "feature_source": "observed",
        "point_count": len(inside_pts),
        "compute_delta": True,
    }


def _feature_from_window_relation(
    window_points: list[dict[str, Any]],
    *,
    direction: int,
    gantry_key: str,
    gantry_mileage: float,
    cross_lo: float,
    cross_hi: float,
    snap_mileage: float,
    dataset_id: str,
    track_id: str,
) -> dict[str, Any] | None:
    """时空窗筛出轨迹后，按与穿越段关系计算穿越特征（再用于 Δ）.

    1) 覆盖穿越段（窗内有段内点）→ 观测：段内点平均时间/里程，再算 Δ
    2) 仅段后 → 回插：距穿越段最近点匀速回插到抓拍线，再算 Δ
    3) 仅段前 → 没进穿越段：不算 Δ
    """
    del snap_mileage  # 仅段前不再用抓拍线近点
    flags = _window_relation_flags(
        window_points, direction=direction, cross_lo=cross_lo, cross_hi=cross_hi
    )
    inside_pts = flags["inside_pts"]
    after_pts = flags["after_pts"]
    before_pts = flags["before_pts"]

    # 1) 覆盖穿越段 → 观测（段内点均值）
    if inside_pts:
        feat = _avg_inside_feature(inside_pts)
        if flags["only_inside"]:
            feat["window_case"] = "inside"
        elif flags["straddle"]:
            feat["window_case"] = "cover_straddle"
        else:
            feat["window_case"] = "cover"
        return feat

    # 2) 仅段后（或无段内但有段后，如段前+段后跳过段内）→ 回插
    if after_pts and (flags["only_after"] or flags["straddle"]):
        ref_dict = min(
            after_pts,
            key=lambda p: (
                _distance_to_crossing_segment(float(p["mileage"]), cross_lo, cross_hi),
                -int(p["time_ms"]),
            ),
        )
        syn = _synthesize_cv_crossing(
            dataset_id=dataset_id,
            track_id=track_id,
            direction=direction,
            gantry_key=gantry_key,
            crossing_index=0,
            cross_lo=cross_lo,
            cross_hi=cross_hi,
            gantry_mileage=gantry_mileage,
            ref=_dict_point_to_tuple(ref_dict),
            feature_source="back_interp",
        )
        if syn is None:
            return None
        return {
            "time_ms": int(syn[6]),
            "mileage": float(syn[7]),
            "speed": float(syn[8]),
            "lane": int(syn[9]),
            "type_code": int(syn[11]),
            "feature_source": "back_interp",
            "point_count": 0,
            "window_case": "after" if flags["only_after"] else "straddle_after",
            "fiber_uid": syn[0],
            "compute_delta": True,
        }

    # 3) 仅段前 → 没进穿越段，不算 Δ
    if flags["only_before"] and before_pts:
        ref = max(before_pts, key=lambda p: int(p["time_ms"]))
        return {
            "time_ms": int(ref["time_ms"]),
            "mileage": float(ref["mileage"]),
            "speed": float(ref.get("speed") or 0),
            "lane": int(ref["lane"]),
            "type_code": int(ref.get("type_code") or 0),
            "feature_source": "not_entered",
            "point_count": len(before_pts),
            "window_case": "before",
            "compute_delta": False,
        }

    return None


def tracks_near_capture(
    con: sqlite3.Connection,
    *,
    upload_time_ms: int,
    gantry_mileage: float,
    direction: int,
    gantry_key: str,
    head_lane_code: int | None = None,
    vehicle_class: str | None = None,
    time_pad_ms: int = 10_000,
    before_m: float = 100.0,
    after_m: float = 600.0,
) -> list[dict[str, Any]]:
    """标注候选：时空窗筛轨迹 → 按与穿越段关系算特征 → 再算 Δ.

    1) 时空窗：时间±pad ∩ 卡口前 before_m～后 after_m ∩ 同向
    2) 特征：
       - 覆盖穿越段：观测（段内点均值）→ 算 Δ
       - 仅段后：回插到抓拍线 → 算 Δ
       - 仅段前：没进穿越段 → 不算 Δ
    """
    from collections import defaultdict

    t0 = upload_time_ms - time_pad_ms
    t1 = upload_time_ms + time_pad_ms
    m0, m1 = mileage_window_around_gantry(
        gantry_mileage, direction, before_m=before_m, after_m=after_m
    )
    snap_mile = expected_mileage(gantry_mileage, direction)

    window_points = query_fiber_spatiotemporal(
        con,
        t0,
        t1,
        m0,
        m1,
        direction=direction,
        drive="auto",
    )
    if not window_points:
        return []

    by_track: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in window_points:
        by_track[str(p["track_id"])].append(p)

    meta_row = con.execute(
        "SELECT * FROM gantry_meta WHERE gantry_key=? AND direction=?",
        (gantry_key, direction),
    ).fetchone()
    if meta_row:
        cross_lo = float(meta_row["cross_lo"])
        cross_hi = float(meta_row["cross_hi"])
    else:
        if int(direction) == 2:
            cross_lo, cross_hi = gantry_mileage + 15.0, gantry_mileage + 30.0
        else:
            cross_lo, cross_hi = gantry_mileage - 30.0, gantry_mileage - 15.0

    info = dataset_info(con)
    dataset_id = info["dataset_id"] if info else ""

    out: list[dict[str, Any]] = []
    for tid, wpts in by_track.items():
        feat = _feature_from_window_relation(
            wpts,
            direction=direction,
            gantry_key=gantry_key,
            gantry_mileage=gantry_mileage,
            cross_lo=cross_lo,
            cross_hi=cross_hi,
            snap_mileage=snap_mile,
            dataset_id=dataset_id,
            track_id=tid,
        )
        if feat is None:
            continue

        times = [int(p["time_ms"]) for p in wpts]
        miles = [float(p["mileage"]) for p in wpts]
        lane = int(feat["lane"])
        typ = int(feat.get("type_code") or 0)
        v_cls = _fiber_vehicle_class(typ)
        v_match = None
        if vehicle_class is not None:
            v_match = 1 if str(v_cls) == str(vehicle_class) else 0

        compute_delta = bool(feat.get("compute_delta", True))
        if compute_delta:
            ref_t = int(feat["time_ms"])
            ref_m = float(feat["mileage"])
            dt = abs(ref_t - upload_time_ms)
            dm = abs(ref_m - snap_mile)
            d_lane = (
                abs(lane - int(head_lane_code)) if head_lane_code is not None else None
            )
        else:
            ref_t = int(feat["time_ms"])
            ref_m = float(feat["mileage"])
            dt = None
            dm = None
            d_lane = None

        out.append(
            {
                "track_id": tid,
                "direction": int(direction),
                "point_count": int(feat.get("point_count") or len(wpts)),
                "t_min_ms": min(times),
                "t_max_ms": max(times),
                "mileage_min": min(miles),
                "mileage_max": max(miles),
                "best_dt_ms": dt,
                "best_dm_m": dm,
                "best_time_ms": ref_t,
                "best_mileage": ref_m,
                "fiber_uid": feat.get("fiber_uid")
                or f"{tid}|{gantry_key}|{feat['feature_source']}",
                "crossing_index": 0,
                "avg_speed": float(feat.get("speed") or 0),
                "mode_lane": lane,
                "lane_delta": d_lane,
                "vehicle_class": v_cls,
                "vehicle_match": v_match,
                "feature_source": feat["feature_source"],
                "window_case": feat.get("window_case"),
                "expected_mileage": snap_mile,
                "compute_delta": compute_delta,
                "source": "window_then_crossing_feature",
            }
        )

    # 有 Δ 的按 Δ 排序；没进穿越段的排在后面
    out.sort(
        key=lambda x: (
            0 if x.get("compute_delta", True) else 1,
            x["best_dt_ms"] if x["best_dt_ms"] is not None else 1e18,
            x["best_dm_m"] if x["best_dm_m"] is not None else 1e18,
            x["lane_delta"] if x["lane_delta"] is not None else 99,
            -x["point_count"],
        )
    )
    return out


def _query_track_tail_head(
    con: sqlite3.Connection,
    track_id: str,
    direction: int,
    *,
    n_tail: int = 3,
    n_head: int = 3,
) -> dict[str, list[dict[str, Any]]]:
    """只取轨迹的末尾 n_tail 个点和开头 n_head 个点, 避免全量查询."""
    tail_rows = con.execute(
        """
        SELECT time_ms, mileage, speed, lane, type_code, track_id, direction
        FROM fiber_points INDEXED BY idx_fiber_track_time
        WHERE track_id=? AND direction=?
        ORDER BY time_ms DESC LIMIT ?
        """,
        (track_id, direction, n_tail),
    ).fetchall()
    head_rows = con.execute(
        """
        SELECT time_ms, mileage, speed, lane, type_code, track_id, direction
        FROM fiber_points INDEXED BY idx_fiber_track_time
        WHERE track_id=? AND direction=?
        ORDER BY time_ms ASC LIMIT ?
        """,
        (track_id, direction, n_head),
    ).fetchall()
    return {
        "tail": [dict(r) for r in reversed(tail_rows)],
        "head": [dict(r) for r in head_rows],
    }


def kinematic_boundary_consistency(
    con: sqlite3.Connection,
    track_id_earlier: str,
    direction_earlier: int,
    track_id_later: str,
    direction_later: int,
    *,
    pts_earlier: list[dict[str, Any]] | None = None,
    pts_later: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """检查两段轨迹在边界处的运动学一致性.

    取前一段的末尾点和后一段的起始点, 对比:
      - 里程连续性 (mileage_gap)
      - 速度连续性 (speed_diff)
      - 车道连续性 (lane_diff)
      - 时间间隙 (time_gap)

    返回 dict, score 越低表示衔接越自然.
    """
    if pts_earlier is not None:
        pts_a = pts_earlier
    else:
        pts_a = _query_track_tail_head(con, track_id_earlier, direction_earlier)["tail"]
    if pts_later is not None:
        pts_b = pts_later
    else:
        pts_b = _query_track_tail_head(con, track_id_later, direction_later)["head"]

    empty: dict[str, Any] = {
        "consistent": False,
        "score": float("inf"),
        "time_gap_s": None,
        "mileage_gap_m": None,
        "speed_diff": None,
        "lane_diff": None,
        "detail": "missing_points",
    }
    if not pts_a or not pts_b:
        return empty

    last_a = pts_a[-1]
    first_b = pts_b[0]

    t_gap = int(first_b["time_ms"]) - int(last_a["time_ms"])
    m_gap = abs(float(first_b["mileage"]) - float(last_a["mileage"]))
    s_a = float(last_a.get("speed") or 0)
    s_b = float(first_b.get("speed") or 0)
    s_diff = abs(s_a - s_b)
    l_a = int(last_a.get("lane") or 0)
    l_b = int(first_b.get("lane") or 0)
    l_diff = abs(l_a - l_b)

    # 加权综合分 (越低越好)
    t_score = max(0, t_gap) / 1000.0
    m_score = m_gap * 0.5
    s_score = s_diff * 0.3
    l_score = l_diff * 5.0
    combined = t_score + m_score + s_score + l_score

    return {
        "consistent": t_gap >= 0 and m_gap < 300 and s_diff < 25,
        "score": round(combined, 1),
        "time_gap_s": round(t_gap / 1000.0, 1),
        "mileage_gap_m": round(m_gap, 1),
        "speed_diff": round(s_diff, 1),
        "lane_diff": l_diff,
        "speed_a": round(s_a, 1),
        "speed_b": round(s_b, 1),
        "mileage_a": round(float(last_a["mileage"]), 1),
        "mileage_b": round(float(first_b["mileage"]), 1),
        "time_a_ms": int(last_a["time_ms"]),
        "time_b_ms": int(first_b["time_ms"]),
        "detail": "",
    }


def chain_kinematic_consistency(
    con: sqlite3.Connection,
    track_chain: list[tuple[str, int]],
) -> list[dict[str, Any]]:
    """对轨迹链依次检查相邻两段的运动学一致性.

    track_chain: [(track_id, direction), ...], 按行驶顺序排列.
    内部缓存每个 track 的首尾点, 避免重复 SQL.
    """
    # 预缓存所有 track 的首尾点 (每个 track 只查一次)
    cache: dict[tuple[str, int], dict[str, list[dict[str, Any]]]] = {}
    for tid, direction in track_chain:
        key = (tid, direction)
        if key not in cache:
            cache[key] = _query_track_tail_head(con, tid, direction)

    results: list[dict[str, Any]] = []
    for i in range(len(track_chain) - 1):
        tid_a, dir_a = track_chain[i]
        tid_b, dir_b = track_chain[i + 1]
        r = kinematic_boundary_consistency(
            con, tid_a, dir_a, tid_b, dir_b,
            pts_earlier=cache[(tid_a, dir_a)]["tail"],
            pts_later=cache[(tid_b, dir_b)]["head"],
        )
        r["from_idx"] = i
        r["to_idx"] = i + 1
        r["from_track"] = tid_a
        r["to_track"] = tid_b
        results.append(r)
    return results


def plate_capture_track_candidates(
    con: sqlite3.Connection,
    plate_number: str,
    *,
    time_pad_ms: int = 10_000,
    before_m: float = 100.0,
    after_m: float = 600.0,
) -> list[dict[str, Any]]:
    """车牌各卡口抓拍 + 时空窗筛轨迹 + 按关系算穿越特征 + Δ."""
    captures = plate_captures(con, plate_number)
    results: list[dict[str, Any]] = []
    for cap in captures:
        tracks = tracks_near_capture(
            con,
            upload_time_ms=int(cap["upload_time_ms"]),
            gantry_mileage=float(cap["gantry_mileage"]),
            direction=int(cap["direction"]),
            gantry_key=str(cap["gantry_key"]),
            head_lane_code=int(cap["head_lane_code"]),
            vehicle_class=str(cap["vehicle_class"]),
            time_pad_ms=time_pad_ms,
            before_m=before_m,
            after_m=after_m,
        )
        m0, m1 = mileage_window_around_gantry(
            float(cap["gantry_mileage"]),
            int(cap["direction"]),
            before_m=before_m,
            after_m=after_m,
        )
        results.append(
            {
                "capture": cap,
                "mileage_lo": m0,
                "mileage_hi": m1,
                "t_lo": int(cap["upload_time_ms"]) - time_pad_ms,
                "t_hi": int(cap["upload_time_ms"]) + time_pad_ms,
                "expected_mileage": expected_mileage(
                    float(cap["gantry_mileage"]), int(cap["direction"])
                ),
                "tracks": tracks,
            }
        )
    return results
