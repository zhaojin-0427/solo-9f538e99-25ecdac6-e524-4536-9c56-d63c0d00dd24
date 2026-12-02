"""业务逻辑：线路登记、工单（开工/改填/验收）、前台开闭查询。

封闭规则（派生自“在办单”，无需额外状态）：
    一张 OPEN 工单封闭的区域 = 本线路当前落地区（旧线） ∪ 本单填过的全部区域。
    验收通过后工单不再是 OPEN，本单的封闭随之解除；其他在办单的封闭不受影响。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from fastapi import HTTPException

from . import db


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------- 查询辅助

def _route_zones(conn: sqlite3.Connection, route_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT zone FROM route_zones WHERE route_id = ? ORDER BY zone", (route_id,)
    ).fetchall()
    return [r["zone"] for r in rows]


def _open_order_id(conn: sqlite3.Connection, route_id: int) -> int | None:
    row = conn.execute(
        "SELECT id FROM work_orders WHERE route_id = ? AND status = 'OPEN'", (route_id,)
    ).fetchone()
    return row["id"] if row else None


def _route_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "zones": _route_zones(conn, row["id"]),
        "open_order_id": _open_order_id(conn, row["id"]),
        "created_at": row["created_at"],
    }


def _get_route_or_404(conn: sqlite3.Connection, route_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM routes WHERE id = ?", (route_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"线路 {route_id} 不存在")
    return row


def _get_order_or_404(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"工单 {order_id} 不存在")
    return row


def _order_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    oid = row["id"]
    new_zones = [r["zone"] for r in conn.execute(
        "SELECT zone FROM order_current_zones WHERE order_id = ? ORDER BY zone", (oid,))]
    ever = [r["zone"] for r in conn.execute(
        "SELECT zone FROM order_zones WHERE order_id = ? ORDER BY zone", (oid,))]
    sealed: list[int] = []
    if row["status"] == "OPEN":
        sealed = sorted(set(_route_zones(conn, row["route_id"])) | set(ever))
    route_name = conn.execute(
        "SELECT name FROM routes WHERE id = ?", (row["route_id"],)).fetchone()["name"]
    return {
        "id": oid,
        "route_id": row["route_id"],
        "route_name": route_name,
        "status": row["status"],
        "version": row["version"],
        "new_zones": new_zones,
        "ever_filled_zones": ever,
        "sealed_zones": sealed,
        "created_at": row["created_at"],
        "accepted_at": row["accepted_at"],
    }


# ---------------------------------------------------------------- 线路

def create_route(conn: sqlite3.Connection, name: str, zones: list[int]) -> dict:
    """登记线路及其落地区编号。"""
    with db.transaction(conn):
        try:
            cur = conn.execute("INSERT INTO routes (name) VALUES (?)", (name.strip(),))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"线路名称已存在：{name}")
        rid = cur.lastrowid
        conn.executemany(
            "INSERT INTO route_zones (route_id, zone) VALUES (?, ?)",
            [(rid, z) for z in zones],
        )
        row = conn.execute("SELECT * FROM routes WHERE id = ?", (rid,)).fetchone()
        return _route_out(conn, row)


def list_routes(conn: sqlite3.Connection) -> list[dict]:
    with db.transaction(conn, immediate=False):
        rows = conn.execute("SELECT * FROM routes ORDER BY id").fetchall()
        return [_route_out(conn, r) for r in rows]


def get_route(conn: sqlite3.Connection, route_id: int) -> dict:
    with db.transaction(conn, immediate=False):
        return _route_out(conn, _get_route_or_404(conn, route_id))


# ---------------------------------------------------------------- 工单

def open_work_order(conn: sqlite3.Connection, route_id: int, zones: list[int]) -> dict:
    """开工：每条线只开一张在办单，开工时填新线落地区。"""
    with db.transaction(conn):
        _get_route_or_404(conn, route_id)
        try:
            cur = conn.execute("INSERT INTO work_orders (route_id) VALUES (?)", (route_id,))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"线路 {route_id} 已有在办单，每条线只开一张在办单")
        oid = cur.lastrowid
        conn.executemany(
            "INSERT INTO order_current_zones (order_id, zone) VALUES (?, ?)",
            [(oid, z) for z in zones],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO order_zones (order_id, zone) VALUES (?, ?)",
            [(oid, z) for z in zones],
        )
        row = conn.execute("SELECT * FROM work_orders WHERE id = ?", (oid,)).fetchone()
        return _order_out(conn, row)


def list_work_orders(conn: sqlite3.Connection) -> list[dict]:
    with db.transaction(conn, immediate=False):
        rows = conn.execute("SELECT * FROM work_orders ORDER BY id").fetchall()
        return [_order_out(conn, r) for r in rows]


def get_work_order(conn: sqlite3.Connection, order_id: int) -> dict:
    with db.transaction(conn, immediate=False):
        return _order_out(conn, _get_order_or_404(conn, order_id))


def update_work_order_zones(conn: sqlite3.Connection, order_id: int, zones: list[int]) -> dict:
    """改填新线落地区：整体替换当前值，历史区域仍保留在封闭范围，版号 +1。"""
    with db.transaction(conn):
        row = _get_order_or_404(conn, order_id)
        if row["status"] != "OPEN":
            raise HTTPException(409, f"工单 {order_id} 已验收，不能改填")
        conn.execute("DELETE FROM order_current_zones WHERE order_id = ?", (order_id,))
        conn.executemany(
            "INSERT INTO order_current_zones (order_id, zone) VALUES (?, ?)",
            [(order_id, z) for z in zones],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO order_zones (order_id, zone) VALUES (?, ?)",
            [(order_id, z) for z in zones],
        )
        conn.execute(
            "UPDATE work_orders SET version = version + 1 WHERE id = ?", (order_id,))
        row = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_out(conn, row)


def accept_work_order(conn: sqlite3.Connection, order_id: int, version: int) -> dict:
    """验收：按所见版号提交，单据已改就退回；通过后换用新线落地区，只解除本单封闭。"""
    with db.transaction(conn):
        row = _get_order_or_404(conn, order_id)
        if row["status"] != "OPEN":
            raise HTTPException(409, f"工单 {order_id} 已验收，不能重复验收")
        if row["version"] != version:
            raise HTTPException(
                409,
                f"单据已改，验收退回：提交版号 {version}，当前版号 {row['version']}，"
                "请按最新单据重新验收",
            )
        zones = [r["zone"] for r in conn.execute(
            "SELECT zone FROM order_current_zones WHERE order_id = ? ORDER BY zone",
            (order_id,))]
        # 换用新线的落地区
        conn.execute("DELETE FROM route_zones WHERE route_id = ?", (row["route_id"],))
        conn.executemany(
            "INSERT INTO route_zones (route_id, zone) VALUES (?, ?)",
            [(row["route_id"], z) for z in zones],
        )
        # 单据变为 ACCEPTED 后不再是 OPEN，本单的封闭随之解除（其他在办单不受影响）
        conn.execute(
            "UPDATE work_orders SET status = 'ACCEPTED', accepted_at = ? WHERE id = ?",
            (_now(), order_id),
        )
        row = conn.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_out(conn, row)


# ---------------------------------------------------------------- 前台开闭查询

def front_desk_board(conn: sqlite3.Connection) -> dict:
    """按同一已提交状态（单个读事务快照）列出可开放线路，并注明封闭来源。

    读库语句数固定为 4 条，与线路数、在办单数无关（稀疏共用场景下尤其重要，
    旧实现每条线路都要与全部在办单两两比对，且按单回查区域）：
      1. 全部线路；2. 全部线路当前落地区；
      3. 全部在办单（OPEN，每条线至多一张）；4. 在办单填过的全部区域。
    内存里构建 zone -> 在办单 的倒排索引，匹配时只遍历本线落地区与实际封到
    这些区的单据，工作量只随区域记录数和实际命中数增长。
    """
    with db.transaction(conn, immediate=False):
        # 语句 1：全部线路（看板按线路 id 排序）
        routes = conn.execute("SELECT * FROM routes ORDER BY id").fetchall()
        # 语句 2：全部线路当前落地区（一次取回，内存按线路分组）
        route_zone_rows = conn.execute(
            "SELECT route_id, zone FROM route_zones ORDER BY route_id, zone"
        ).fetchall()
        # 语句 3：全部在办单（部分唯一索引保证每条线至多一张 OPEN）
        orders = conn.execute(
            "SELECT wo.id AS id, wo.route_id AS route_id, r.name AS route_name "
            "FROM work_orders wo "
            "JOIN routes r ON r.id = wo.route_id "
            "WHERE wo.status = 'OPEN' ORDER BY wo.id"
        ).fetchall()
        # 语句 4：在办单“填过的全部区域”（改填历史只增不丢；只取 OPEN 单）
        ever_rows = conn.execute(
            "SELECT oz.order_id AS order_id, oz.zone AS zone "
            "FROM order_zones oz "
            "JOIN work_orders wo ON wo.id = oz.order_id "
            "WHERE wo.status = 'OPEN'"
        ).fetchall()

        route_zone_map: dict[int, list[int]] = {r["id"]: [] for r in routes}
        for row in route_zone_rows:
            route_zone_map[row["route_id"]].append(row["zone"])

        order_info: dict[int, sqlite3.Row] = {o["id"]: o for o in orders}

        # 一张在办单封闭的区域 = 本线路当前落地区 ∪ 本单填过的全部区域。
        # 倒排索引 zone -> 封到该区域的在办单 id 集合：每张单只登记它实际封闭
        # 的区域，看板按线路落地区查索引即可命中封单，不再做 线路×在办单 比对。
        zone_to_orders: dict[int, set[int]] = {}
        for o in orders:
            for zone in route_zone_map.get(o["route_id"], ()):  # 旧线落地区
                zone_to_orders.setdefault(zone, set()).add(o["id"])
        for row in ever_rows:                                          # 填过的全部区域
            zone_to_orders.setdefault(row["zone"], set()).add(row["order_id"])

        openable: list[dict] = []
        blocked: list[dict] = []
        for r in routes:
            zones = route_zone_map.get(r["id"], [])
            # 命中工作只遍历本线落地区，以及实际封到这些区的在办单。
            hits: dict[int, list[int]] = {}
            for zone in zones:
                for oid in zone_to_orders.get(zone, ()):
                    hits.setdefault(oid, []).append(zone)
            item = {"route_id": r["id"], "name": r["name"], "zones": sorted(zones)}
            if hits:
                # 沿用原排序：封闭来源按工单号升序，重叠区域升序。
                item["sealed_by"] = [
                    {
                        "order_id": oid,
                        "route_id": order_info[oid]["route_id"],
                        "route_name": order_info[oid]["route_name"],
                        "overlap_zones": sorted(hits[oid]),
                    }
                    for oid in sorted(hits)
                ]
                blocked.append(item)
            else:
                openable.append(item)
        return {
            "generated_at": _now(),
            "openable_routes": openable,
            "blocked_routes": blocked,
        }


# ---------------------------------------------------------------- 演示数据

DEMO_ROUTES = [
    ("线路A", [1, 2]),
    ("线路B", [2, 3]),
    ("线路C", [7, 8]),
    ("线路D", [5]),
]


def seed_demo(conn: sqlite3.Connection | None = None) -> None:
    """库为空时写入演示线路（A/B 共用落地区 2，D 独占落地区 5）。"""
    own = conn is None
    conn = conn or db.connect()
    try:
        with db.transaction(conn):
            count = conn.execute("SELECT COUNT(*) AS c FROM routes").fetchone()["c"]
            if count == 0:
                for name, zones in DEMO_ROUTES:
                    cur = conn.execute("INSERT INTO routes (name) VALUES (?)", (name,))
                    conn.executemany(
                        "INSERT INTO route_zones (route_id, zone) VALUES (?, ?)",
                        [(cur.lastrowid, z) for z in zones],
                    )
    finally:
        if own:
            conn.close()


def reset_all(conn: sqlite3.Connection) -> dict:
    """清空全部数据并重新写入演示线路（仅用于演示）。"""
    with db.transaction(conn):
        for table in ("order_current_zones", "order_zones", "work_orders",
                      "route_zones", "routes"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM sqlite_sequence")  # 演示单号从 1 开始
    seed_demo(conn)
    return {"detail": "已重置为演示初始数据", "routes": list_routes(conn)}
