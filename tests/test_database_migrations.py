from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import deque

import pytest

from tele_home_supervisor.models import database, persistence
from tele_home_supervisor.models.audit import AuditEntry
from tele_home_supervisor.models.bot_state import BotState
from tele_home_supervisor.models.network_inventory import (
    NetworkDeviceScan,
    NetworkInventoryScanSummary,
)


def test_fresh_database_applies_all_migrations(tmp_path) -> None:
    path = tmp_path / "state.sqlite3"

    assert database.migrate(path) == database.SCHEMA_VERSION
    assert database.schema_version(path) == database.SCHEMA_VERSION

    with database.connect(path) as connection:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]

    assert {
        "state_documents",
        "audit_entries",
        "magnet_cache",
        "legacy_imports",
        "network_device_scans",
        "network_inventory_summary",
    } <= tables
    assert journal_mode == "wal"
    assert path.stat().st_mode & 0o777 == 0o600


def test_upgrade_from_v1_preserves_existing_data(tmp_path) -> None:
    path = tmp_path / "state.sqlite3"
    connection = sqlite3.connect(path)
    try:
        for statement in database._MIGRATIONS[1]:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 1")
        connection.execute(
            """
            INSERT INTO state_documents(key, payload, updated_at)
            VALUES ('core', '{"gameoffers_muted":[7]}', 1.0)
            """
        )
        connection.commit()
    finally:
        connection.close()

    database.migrate(path)

    with database.connect(path) as connection:
        payload = connection.execute(
            "SELECT payload FROM state_documents WHERE key = 'core'"
        ).fetchone()["payload"]
        network_table = connection.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table' AND name = 'network_device_scans'
            """
        ).fetchone()

    assert json.loads(payload)["gameoffers_muted"] == [7]
    assert network_table is not None
    assert database.schema_version(path) == database.SCHEMA_VERSION


def test_newer_database_schema_is_rejected(tmp_path) -> None:
    path = tmp_path / "state.sqlite3"
    connection = sqlite3.connect(path)
    try:
        connection.execute(f"PRAGMA user_version = {database.SCHEMA_VERSION + 1}")
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="newer than supported"):
        database.migrate(path)


def test_legacy_json_stores_import_once(tmp_path) -> None:
    now = time.time()
    core_path = tmp_path / "bot_state.json"
    audit_path = tmp_path / "audit_log.json"
    magnet_path = tmp_path / "magnet_cache.json"
    inventory_path = tmp_path / "network_inventory.json"
    database_path = tmp_path / "state.sqlite3"

    core_path.write_text(
        json.dumps(
            {
                "gameoffers_muted": [11],
                "torrent_completion_subscribers": [22],
                "media_messages": [[11, 99, now]],
            }
        )
    )
    audit_path.write_text(
        json.dumps(
            {
                "11": [
                    {
                        "id": "audit-1",
                        "chat_id": 11,
                        "user_id": 12,
                        "user_name": "Idan",
                        "action": "health",
                        "target": None,
                        "status": "ok",
                        "duration_ms": 5,
                        "created_at": now,
                    }
                ]
            }
        )
    )
    magnet_path.write_text(
        json.dumps(
            [
                [
                    "magnet-1",
                    [
                        1.0,
                        {
                            "name": "Ubuntu",
                            "magnet": "magnet:?xt=urn:btih:test",
                            "seeders": 10,
                            "leechers": 2,
                        },
                    ],
                ]
            ]
        )
    )
    inventory_path.write_text(
        json.dumps(
            {
                "last_summary": {
                    "scan_id": "scan-1",
                    "scanned_at": now,
                    "targets": ["192.168.1.0/24"],
                    "devices_seen": 1,
                    "scanner": "nmap",
                },
                "devices": {
                    "192.168.1.10": [
                        {
                            "scan_id": "scan-1",
                            "scanned_at": now,
                            "ip": "192.168.1.10",
                            "status": "up",
                            "services": [
                                {"port": 22, "protocol": "tcp", "service": "ssh"}
                            ],
                        }
                    ]
                },
            }
        )
    )

    state = _legacy_state(
        database_path, core_path, audit_path, magnet_path, inventory_path
    )
    state.load_state()

    assert state.gameoffers_muted == {11}
    assert state.torrent_completion_subscribers == {22}
    assert state.get_audit_entries(11, 10)[0].action == "health"
    assert state.get_magnet("magnet-1") is not None
    assert state.latest_network_inventory()[0].services[0].service == "ssh"

    core_path.write_text(json.dumps({"gameoffers_muted": [999]}))
    reloaded = _legacy_state(
        database_path, core_path, audit_path, magnet_path, inventory_path
    )
    reloaded.load_state()

    assert reloaded.gameoffers_muted == {11}
    with database.connect(database_path) as connection:
        imports = connection.execute("SELECT source FROM legacy_imports").fetchall()
    assert {row["source"] for row in imports} == {
        "bot_state.json",
        "audit_log.json",
        "magnet_cache.json",
        "network_inventory.json",
    }


def test_audit_rows_remain_bounded_per_chat(tmp_path) -> None:
    state = BotState()
    state._database_file = tmp_path / "state.sqlite3"
    state.audit_log[5] = deque(maxlen=200)
    for index in range(250):
        state.audit_log[5].append(
            AuditEntry(
                id=f"audit-{index}",
                chat_id=5,
                user_id=5,
                user_name="user",
                action="test",
                target=None,
                status="ok",
                duration_ms=1,
                created_at=float(index),
            )
        )

    state.save_audit(force=True)

    with database.connect(state._database_file) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM audit_entries WHERE chat_id = 5"
        ).fetchone()[0]
    assert count == 200


def _legacy_state(
    database_path,
    core_path,
    audit_path,
    magnet_path,
    inventory_path,
) -> BotState:
    state = BotState()
    state._database_file = database_path
    state._state_file = core_path
    state._audit_file = audit_path
    state._magnet_file = magnet_path
    state._network_inventory_file = inventory_path
    return state


def test_connect_migrates_once_and_opens_single_connection(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "single.sqlite3"
    migrate_calls = 0
    open_calls: list[bool] = []
    real_migrate = database._migrate_connection
    real_open = database._open

    def tracked_migrate(connection):
        nonlocal migrate_calls
        migrate_calls += 1
        return real_migrate(connection)

    def tracked_open(db_path, *, initialize=True):
        open_calls.append(initialize)
        return real_open(db_path, initialize=initialize)

    monkeypatch.setattr(database, "_migrate_connection", tracked_migrate)
    monkeypatch.setattr(database, "_open", tracked_open)

    with database.connect(path) as connection:
        assert connection.execute("SELECT 1").fetchone()[0] == 1
    with database.connect(path) as connection:
        assert connection.execute("SELECT 1").fetchone()[0] == 1
    with database.connect(path) as connection:
        assert connection.execute("SELECT 1").fetchone()[0] == 1

    assert migrate_calls == 1
    assert open_calls == [True, False, False]


def test_incremental_audit_upsert_and_chat_clear(tmp_path) -> None:
    db_path = tmp_path / "audit.sqlite3"
    state = BotState(_database_file=db_path)

    state.record_audit_entry(
        AuditEntry(
            id="a-1",
            chat_id=1,
            user_id=1,
            user_name="u1",
            action="health",
            target=None,
            status="ok",
            duration_ms=1,
            created_at=10.0,
        )
    )
    state._last_save["audit"] = 0.0
    state.record_audit_entry(
        AuditEntry(
            id="a-2",
            chat_id=2,
            user_id=2,
            user_name="u2",
            action="ping",
            target=None,
            status="ok",
            duration_ms=2,
            created_at=20.0,
        )
    )

    state.clear_audit_entries(1)

    with database.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT id, chat_id FROM audit_entries ORDER BY id"
        ).fetchall()
    assert [(row["id"], row["chat_id"]) for row in rows] == [("a-2", 2)]


def test_incremental_magnet_upsert_and_retention_pruning(tmp_path) -> None:
    db_path = tmp_path / "magnets.sqlite3"
    now = time.time()
    persistence.write_magnets(
        db_path,
        [
            (
                "expired",
                now - 7200,
                '{"leechers":0,"magnet":"m0","name":"old","seeders":1}',
            ),
            (
                "keep-1",
                now - 10,
                '{"leechers":0,"magnet":"m1","name":"k1","seeders":1}',
            ),
            ("keep-2", now - 5, '{"leechers":0,"magnet":"m2","name":"k2","seeders":1}'),
            ("keep-3", now - 1, '{"leechers":0,"magnet":"m3","name":"k3","seeders":1}'),
        ],
        ttl_s=1800,
        max_entries=2,
        now=now,
    )

    with database.connect(db_path) as connection:
        keys = [
            row["cache_key"]
            for row in connection.execute(
                "SELECT cache_key FROM magnet_cache ORDER BY cached_at"
            ).fetchall()
        ]
    assert keys == ["keep-2", "keep-3"]


@pytest.mark.asyncio
async def test_sqlite_writes_offload_off_event_loop(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "async_io.sqlite3"
    state = BotState(_database_file=db_path)
    state._state_loaded = True
    loop_tid = threading.get_ident()
    recorded_tids: dict[str, int] = {}

    real_write_core = persistence.write_core
    real_write_audit = persistence.write_audit
    real_write_magnets = persistence.write_magnets
    real_write_inventory = persistence.write_network_inventory

    def wrap_core(*args, **kwargs):
        recorded_tids["core"] = threading.get_ident()
        return real_write_core(*args, **kwargs)

    def wrap_audit(*args, **kwargs):
        recorded_tids["audit"] = threading.get_ident()
        return real_write_audit(*args, **kwargs)

    def wrap_magnets(*args, **kwargs):
        recorded_tids["magnets"] = threading.get_ident()
        return real_write_magnets(*args, **kwargs)

    def wrap_inventory(*args, **kwargs):
        recorded_tids["inventory"] = threading.get_ident()
        return real_write_inventory(*args, **kwargs)

    monkeypatch.setattr(persistence, "write_core", wrap_core)
    monkeypatch.setattr(persistence, "write_audit", wrap_audit)
    monkeypatch.setattr(persistence, "write_magnets", wrap_magnets)
    monkeypatch.setattr(persistence, "write_network_inventory", wrap_inventory)

    now = time.time()
    state.set_torrent_completion_subscription(42, True)
    state.record_audit_entry(
        AuditEntry(
            id="async-1",
            chat_id=42,
            user_id=42,
            user_name="tester",
            action="status",
            target=None,
            status="ok",
            duration_ms=3,
            created_at=now,
        )
    )
    magnet_key = state.store_magnet("Linux ISO", "magnet:?xt=urn:btih:abc")
    state.record_network_inventory_scan(
        NetworkInventoryScanSummary(
            scan_id="scan-async",
            scanned_at=now,
            targets=["192.168.1.0/24"],
            devices_seen=1,
            scanner="nmap",
        ),
        [NetworkDeviceScan(scan_id="scan-async", scanned_at=now, ip="192.168.1.50")],
        retention_days=7,
        max_scans_per_device=5,
    )

    await state.flush_persistence()

    assert set(recorded_tids) == {"core", "audit", "magnets", "inventory"}
    assert all(tid != loop_tid for tid in recorded_tids.values())

    reloaded = BotState(_database_file=db_path)
    reloaded.load_state()
    assert reloaded.torrent_completion_enabled(42) is True
    assert reloaded.get_audit_entries(42, 5)[0].id == "async-1"
    assert reloaded.get_magnet(magnet_key) is not None
    assert reloaded.latest_network_inventory()[0].ip == "192.168.1.50"
