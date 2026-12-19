"""SQLite conversation archive; synchronous methods belong in Qt workers.

Every operation owns a connection and transaction. No GUI, network request,
screen image, credential, or Mem0 implementation belongs in this module.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from pathlib import Path, PureWindowsPath
import sqlite3
import threading
from typing import Iterator
from uuid import UUID, uuid4

from .chronology import register_timestamp_order
from ..chat_images import IMAGE_ERRORS, IMAGE_ID
from ..chat_files import checked_file_metadata
from ..agents.service import _ERROR_MESSAGES as AGENT_ERRORS
from ..execution_trace import normalize_execution, merge_execution, interrupted_execution
from ..agent_presentation import AGENT_ACTIVITY, public_agent_trace_sql
from ..perception.adaptive_engine import (
    APP_CATEGORIES, FEEDBACK_REWARDS, WEAK_FEEDBACK, InteractionPreference, classify_app_category, update_preference,
)


SCHEMA_VERSION = 3
REMOTE_SYNC_SCHEMA_VERSION = 14
REMOTE_SYNC_MAX_CHANGES = 10000
REMOTE_SYNC_MAX_CHANGE_BYTES = 32 * 1024 * 1024
REMOTE_SYNC_PRUNE_BATCH = 512

_IMAGE_REFERENCE_SOURCES = """SELECT 'message' AS source_kind, m.id AS source_id,
    m.id AS message_id, m.conversation_id, m.metadata FROM messages AS m
    UNION ALL SELECT 'event', e.id, m.id, e.conversation_id, e.metadata
    FROM screen_events AS e LEFT JOIN messages AS m
    ON m.screen_event_id=e.id AND m.conversation_id=e.conversation_id"""


def maintain_remote_sync(connection: sqlite3.Connection) -> None:
    """Trim only the derived journal, using trigger-maintained O(1) counters.

    Removing a batch makes compaction infrequent under normal chat traffic.
    The high watermark survives an empty journal; floor is the last removed
    sequence and marks exactly which clients must obtain a fresh snapshot.
    All maintenance stays in the caller's write transaction.
    """
    state = connection.execute("SELECT * FROM remote_sync_state WHERE id = 1").fetchone()
    over_count = state["entry_count"] > REMOTE_SYNC_MAX_CHANGES
    over_bytes = state["payload_bytes"] > REMOTE_SYNC_MAX_CHANGE_BYTES
    if not over_count and not over_bytes:
        return
    target_count = max(0, REMOTE_SYNC_MAX_CHANGES - REMOTE_SYNC_PRUNE_BATCH)
    target_bytes = max(0, REMOTE_SYNC_MAX_CHANGE_BYTES - REMOTE_SYNC_MAX_CHANGE_BYTES // 8)
    remove_count = state["entry_count"] - target_count if over_count else 0
    remove_bytes = state["payload_bytes"] - target_bytes if over_bytes else 0
    count, size, cutoff = 0, 0, 0
    for row in connection.execute("""SELECT seq, length(CAST(payload AS BLOB)) AS size
            FROM remote_sync_changes ORDER BY seq"""):
        cutoff = row["seq"]
        count += 1
        size += row["size"]
        if count >= remove_count and size >= remove_bytes:
            break
    if cutoff:
        connection.execute("DELETE FROM remote_sync_changes WHERE seq <= ?", (cutoff,))


def remote_sync_projection(entity: str, prefix: str = "") -> str:
    """SQL JSON projection shared by the change journal and initial snapshot.

    This is an explicit public-field list, never a serialized database row.
    In particular, observation metadata, local paths and private summaries do
    not belong on the remote protocol. ``entity`` and ``prefix`` are internal
    constants, not values accepted from the network.
    """
    column = lambda name: prefix + name
    if entity == "conversation":
        fields = ("id", "title", "created_at", "updated_at", "message_count")
    elif entity == "screen_event":
        fields = ("id", "conversation_id", "observed_at", "source_kind")
    elif entity == "message":
        fields = ("id", "conversation_id", "role", "content", "created_at", "source")
    else:
        raise ValueError("Unknown synchronization entity")
    pairs = [f"'{name}', {column(name)}" for name in fields]
    if entity == "conversation":
        # Keep this a JSON boolean, rather than SQLite's integer 0/1. Peers
        # must distinguish an explicitly automatic title from an older host
        # which did not publish title provenance at all.
        pairs.append("'title_manual', json(CASE WHEN " + column("title_manual")
                     + " = 1 THEN 'true' ELSE 'false' END)")
    if entity == "message":
        metadata = column("metadata")
        status = f"json_extract({metadata}, '$.request_status')"
        reply = f"json_extract({metadata}, '$.reply_to')"
        # CASE must guard json_extract itself: older damaged metadata must not
        # make otherwise unrelated local archive writes start failing.
        pairs.append("'request_status', CASE WHEN json_valid(" + metadata + ") THEN CASE WHEN "
                     + status + " = 'queued' THEN 'pending' WHEN "
                     + status + " IN ('pending','failed','complete','cancelled','interrupted') THEN "
                     + status + " END END")
        pairs.append("'reply_to', CASE WHEN json_valid(" + metadata + ") THEN CASE WHEN "
                     + f"json_type({metadata}, '$.reply_to') = 'text' AND "
                     + f"EXISTS (SELECT 1 FROM messages AS reply_user WHERE reply_user.id = {reply} "
                     + f"AND reply_user.conversation_id = {column('conversation_id')} "
                     + "AND reply_user.role = 'user') THEN " + reply + " END END")
        image = f"json_extract({metadata}, '$.image_id')"
        pairs.append("'image_id', CASE WHEN json_valid(" + metadata + ") THEN CASE WHEN "
                     + f"{column('role')} = 'user' AND json_type({metadata}, '$.image_id') = 'text' "
                     + f"AND length({image}) = 64 AND {image} NOT GLOB '*[^0-9a-f]*' "
                     + "THEN " + image + " END END")
        file_id = f"json_extract({metadata}, '$.file_id')"
        file_name = f"json_extract({metadata}, '$.file_name')"
        file_size = f"json_extract({metadata}, '$.file_size')"
        file_mime = f"json_extract({metadata}, '$.file_mime')"
        valid_file = (f"{column('role')} = 'user' AND json_type({metadata}, '$.file_id') = 'text' "
                      f"AND length({file_id}) = 64 AND {file_id} NOT GLOB '*[^0-9a-f]*' "
                      f"AND json_type({metadata}, '$.file_name') = 'text' AND length({file_name}) BETWEEN 1 AND 160 "
                      f"AND {file_name} NOT IN ('.','..') AND instr({file_name}, '/') = 0 "
                      f"AND instr({file_name}, char(92)) = 0 AND instr({file_name}, ':') = 0 "
                      f"AND instr({file_name}, char(10)) = 0 AND instr({file_name}, char(13)) = 0 "
                      f"AND json_type({metadata}, '$.file_size') = 'integer' AND {file_size} BETWEEN 0 AND 33554432 "
                      f"AND json_type({metadata}, '$.file_mime') = 'text' AND length({file_mime}) BETWEEN 3 AND 120")
        for key, value in (("file_id", file_id), ("file_name", file_name), ("file_size", file_size), ("file_mime", file_mime)):
            pairs.append(f"'{key}', CASE WHEN json_valid({metadata}) THEN CASE WHEN {valid_file} THEN {value} END END")
        image_error = f"json_extract({metadata}, '$.image_error_code')"
        codes = ",".join("'" + code + "'" for code in IMAGE_ERRORS)
        pairs.append("'image_error', CASE WHEN json_valid(" + metadata + ") THEN CASE WHEN "
                     + f"{column('role')} = 'user' AND {status} = 'failed' AND {image_error} IN ({codes}) "
                     + "THEN " + image_error + " END END")
        mode = f"json_extract({metadata}, '$.execution_mode')"
        pairs.append("'execution_mode', CASE WHEN json_valid(" + metadata + ") THEN CASE WHEN "
                     + mode + " = 'agent' THEN 'agent' END END")
        agent_error = f"json_extract({metadata}, '$.agent_error_code')"
        error_codes = ",".join("'" + code + "'" for code in AGENT_ERRORS)
        pairs.append("'agent_error_code', CASE WHEN json_valid(" + metadata + ") THEN CASE WHEN "
                     + status + " IN ('failed','cancelled','interrupted') AND " + agent_error
                     + f" IN ({error_codes}) THEN " + agent_error + " END END")
        labels = ",".join("'" + label.replace("'", "''") + "'" for label in sorted(AGENT_ACTIVITY))
        pairs.append("'agent_activity', CASE WHEN json_valid(" + metadata + ") THEN CASE WHEN "
                     + status + " = 'pending' THEN (SELECT json_extract(value, '$.label') FROM json_each("
                     + metadata + ", '$.execution.events') WHERE "
                     + "CASE WHEN type = 'object' THEN CASE WHEN json_extract(value, '$.kind') IS NOT 'commentary' "
                     + f"THEN json_extract(value, '$.label') END END IN ({labels}) "
                     + "ORDER BY CAST(key AS INTEGER) DESC LIMIT 1) END END")
        pairs.append("'agent_trace', json(" + public_agent_trace_sql(metadata, column("role"), mode) + ")")
    return "json_object(" + ", ".join(pairs) + ")"


class StoreError(RuntimeError):
    """Static errors safe to show without SQLite paths or message contents."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise StoreError("会话或消息标识无效。")
    if any(ord(char) < 32 for char in value):
        raise StoreError("会话或消息标识无效。")
    return value


def _queued_identifier(value: str) -> str:
    try:
        parsed = UUID(value) if isinstance(value, str) and len(value) == 36 else None
        if parsed is None or parsed.int == 0 or str(parsed) != value:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise StoreError("排队任务标识无效。") from None
    return value


def _queued_scope(value: str) -> str:
    if (not isinstance(value, str) or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)):
        raise StoreError("排队任务授权范围无效。")
    return value


def _text(value: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise StoreError("消息或会话文本不能为空。")
    return value


def _metadata(value: dict | None) -> str:
    if value is not None and not isinstance(value, dict):
        raise StoreError("消息附加信息格式无效。")
    try:
        return json.dumps(value or {}, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise StoreError("消息附加信息格式无效。") from None


def _decoded(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    result = dict(row)
    if "metadata" in result:
        try:
            metadata = json.loads(result["metadata"])
        except (TypeError, ValueError):
            raise StoreError("聊天记录附加信息损坏，请保留数据库后重试。") from None
        if not isinstance(metadata, dict):
            raise StoreError("聊天记录附加信息损坏，请保留数据库后重试。")
        result["metadata"] = metadata
    for key in ("title_generated", "title_manual"):
        if key in result:
            result[key] = bool(result[key])
    return result


class ConversationStore:
    """Explicit conversation IDs prevent cross-session writes and lookups.

    Construction does no disk I/O. Call ``initialize`` from a worker before
    use. Initializing is also lazy for callers that only perform one operation.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._init_lock = threading.Lock()
        self._initialized = False

    @contextmanager
    def _connection(self, *, initialize: bool = True) -> Iterator[sqlite3.Connection]:
        if initialize and not self._initialized:
            self.initialize()
        connection = None
        try:
            connection = sqlite3.connect(str(self.path), timeout=5.0)
            connection.row_factory = sqlite3.Row
            register_timestamp_order(connection)
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            with connection:
                yield connection
                if connection.total_changes:
                    maintain_remote_sync(connection)
        except sqlite3.Error:
            raise StoreError("聊天数据库操作失败，请检查本地存储空间和文件权限。") from None
        except OSError:
            raise StoreError("无法访问聊天数据库，请检查本地存储路径和权限。") from None
        finally:
            if connection is not None:
                connection.close()

    def initialize(self) -> None:
        with self._init_lock:
            if self._initialized:
                return
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                raise StoreError("无法创建聊天数据库目录，请检查本地存储权限。") from None
            with self._connection(initialize=False) as connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise StoreError("聊天数据库来自更新版本，请升级程序后再打开。")
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("BEGIN IMMEDIATE")
                if version < 1:
                    self._migrate_v1(connection)
                    connection.execute("PRAGMA user_version = 1")
                if version < 2:
                    self._migrate_v2(connection)
                    connection.execute("PRAGMA user_version = 2")
                if version < 3:
                    self._migrate_v3(connection)
                    connection.execute("PRAGMA user_version = 3")
                self._migrate_remote_sync(connection)
                self._migrate_interaction_preferences(connection)
            # Only advertise initialization after the migration commits.
            self._initialized = True

    @staticmethod
    def _migrate_interaction_preferences(connection: sqlite3.Connection) -> None:
        """Additive host-local preference weights for adaptive proactive decisions."""
        connection.execute("""CREATE TABLE IF NOT EXISTS interaction_preferences (
            app_category TEXT NOT NULL CHECK(app_category IN
                ('coding','writing','reading','media','meeting_or_fullscreen','other')),
            event_kind TEXT NOT NULL CHECK(length(trim(event_kind)) > 0),
            ema_reward REAL NOT NULL DEFAULT 0.0 CHECK(ema_reward BETWEEN -1.0 AND 1.0),
            trial_count INTEGER NOT NULL DEFAULT 0 CHECK(trial_count >= 0),
            importance_offset REAL NOT NULL DEFAULT 0.0 CHECK(importance_offset BETWEEN -0.15 AND 0.25),
            cooldown_multiplier REAL NOT NULL DEFAULT 1.0 CHECK(cooldown_multiplier BETWEEN 0.7 AND 3.0),
            updated_at TEXT NOT NULL,
            PRIMARY KEY(app_category, event_kind)
        )""")

        connection.execute("""CREATE TABLE IF NOT EXISTS app_snoozes (
            app_name TEXT PRIMARY KEY, expires_at TEXT NOT NULL)""")
        # Local receipts are deliberately outside the conversation sync journal.
        # Never infer a display or a choice for pre-existing messages.
        connection.execute("""CREATE TABLE IF NOT EXISTS visual_receipts (
            message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
            displayed_at TEXT, opened_at TEXT, expired_at TEXT,
            feedback_type TEXT CHECK(feedback_type IN ('mute_similar', 'dismiss')),
            feedback_at TEXT
        )""")

    @staticmethod
    def _app_key(app_name):
        return PureWindowsPath(_text(app_name)).name.strip().casefold()[:255]

    def list_app_snoozes(self):
        with self._connection() as connection:
            return dict(connection.execute("SELECT app_name, expires_at FROM app_snoozes WHERE expires_at > ?", (_now(),)))

    def get_app_snooze(self, app_name):
        if not isinstance(app_name, str) or not app_name.strip():
            return None
        with self._connection() as connection:
            row = connection.execute("SELECT expires_at FROM app_snoozes WHERE app_name=? AND expires_at>?",
                                     (self._app_key(app_name), _now())).fetchone()
            return row[0] if row else None

    def clear_app_snooze(self, app_name):
        with self._connection() as connection:
            return connection.execute("DELETE FROM app_snoozes WHERE app_name=?", (self._app_key(app_name),)).rowcount

    def delete_interaction_preference(self, app_category, event_kind):
        with self._connection() as connection:
            return connection.execute("DELETE FROM interaction_preferences WHERE app_category=? AND event_kind=?",
                                      (app_category, event_kind)).rowcount

    @staticmethod
    def _migrate_remote_sync(connection: sqlite3.Connection) -> None:
        """Add a separately versioned, host-owned synchronization journal.

        Keep the archive's public user_version at v3: its existing schema and
        older tooling remain compatible. All remote additions are additive and
        are versioned independently, in the same migration transaction.
        """
        connection.execute("""CREATE TABLE IF NOT EXISTS remote_sync_schema (
            id INTEGER PRIMARY KEY CHECK(id = 1), version INTEGER NOT NULL)""")
        row = connection.execute("SELECT version FROM remote_sync_schema WHERE id = 1").fetchone()
        version = row[0] if row is not None else 0
        if version > REMOTE_SYNC_SCHEMA_VERSION:
            raise StoreError("远程同步数据库来自更新版本，请升级程序后再打开。")
        if version == REMOTE_SYNC_SCHEMA_VERSION:
            return
        if version in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13):
            if version == 1:
                ConversationStore._migrate_remote_retention(connection)
            ConversationStore._migrate_remote_image_refs(connection, publish_conversations=True)
            return
        statements = (
            """CREATE TABLE remote_sync_changes (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                entity TEXT NOT NULL, entity_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL, deleted INTEGER NOT NULL CHECK(deleted IN (0,1)),
                payload TEXT NOT NULL)""",
            """CREATE TABLE remote_sync_tombstones (
                entity TEXT NOT NULL, entity_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL, PRIMARY KEY(entity, entity_id))""",
            """CREATE TABLE remote_sync_snapshots (
                id TEXT PRIMARY KEY, created_at REAL NOT NULL, watermark INTEGER NOT NULL)""",
            """CREATE TABLE remote_sync_snapshot_items (
                snapshot_id TEXT NOT NULL REFERENCES remote_sync_snapshots(id) ON DELETE CASCADE,
                ordinal INTEGER NOT NULL, entity TEXT NOT NULL, entity_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(snapshot_id, ordinal))""",
            """CREATE TABLE remote_sync_operations (
                device_id TEXT NOT NULL, request_id TEXT NOT NULL, payload_hash TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','complete','expired')),
                result TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                expires_at REAL, ephemeral INTEGER NOT NULL CHECK(ephemeral IN (0,1)),
                PRIMARY KEY(device_id, request_id))""",
        )
        for statement in statements:
            connection.execute(statement)
        for entity, table in (("conversation", "conversations"), ("message", "messages"),
                              ("screen_event", "screen_events")):
            cid = "NEW.id" if entity == "conversation" else "NEW.conversation_id"
            old_cid = "OLD.id" if entity == "conversation" else "OLD.conversation_id"
            projection = remote_sync_projection(entity, "NEW.")
            # Tombstones outlive clear/delete. A retried old operation cannot
            # recreate a deleted message or a deleted conversation identifier.
            connection.execute(f"""CREATE TRIGGER remote_sync_{entity}_no_resurrection
                BEFORE INSERT ON {table}
                WHEN EXISTS (SELECT 1 FROM remote_sync_tombstones
                    WHERE entity = '{entity}' AND entity_id = NEW.id)
                BEGIN SELECT RAISE(ABORT, 'deleted synchronization identifier'); END""")
            for operation in ("INSERT", "UPDATE"):
                connection.execute(f"""CREATE TRIGGER remote_sync_{entity}_{operation.lower()}
                    AFTER {operation} ON {table}
                    BEGIN INSERT INTO remote_sync_changes
                        (entity, entity_id, conversation_id, deleted, payload)
                        VALUES ('{entity}', NEW.id, {cid}, 0, {projection}); END""")
            connection.execute(f"""CREATE TRIGGER remote_sync_{entity}_delete
                AFTER DELETE ON {table}
                BEGIN
                    INSERT OR IGNORE INTO remote_sync_tombstones(entity, entity_id, conversation_id)
                        VALUES ('{entity}', OLD.id, {old_cid});
                    INSERT INTO remote_sync_changes(entity, entity_id, conversation_id, deleted, payload)
                        VALUES ('{entity}', OLD.id, {old_cid}, 1, '{{}}');
                END""")
        connection.execute("INSERT INTO remote_sync_schema(id, version) VALUES (1, 1)")
        ConversationStore._migrate_remote_retention(connection)
        ConversationStore._migrate_remote_image_refs(connection)

    @staticmethod
    def _migrate_remote_retention(connection: sqlite3.Connection) -> None:
        """v2: bounded journal accounting, without resetting change sequence."""
        # v1 cached up to three larger snapshots. They are derived data: drop
        # them on this upgrade so the tighter bound applies immediately.
        connection.execute("DELETE FROM remote_sync_snapshots")
        connection.execute("""CREATE TABLE remote_sync_state (
            id INTEGER PRIMARY KEY CHECK(id = 1), floor_seq INTEGER NOT NULL,
            high_seq INTEGER NOT NULL, entry_count INTEGER NOT NULL,
            payload_bytes INTEGER NOT NULL)""")
        # This aggregate runs only once during migration, not on every write.
        connection.execute("""INSERT INTO remote_sync_state
            (id, floor_seq, high_seq, entry_count, payload_bytes)
            SELECT 1,
                coalesce(min(seq) - 1, (SELECT coalesce(max(seq), 0) FROM sqlite_sequence
                    WHERE name = 'remote_sync_changes')),
                max(coalesce(max(seq), 0), (SELECT coalesce(max(seq), 0) FROM sqlite_sequence
                    WHERE name = 'remote_sync_changes')),
                count(*), coalesce(sum(length(CAST(payload AS BLOB))), 0)
            FROM remote_sync_changes""")
        connection.execute("""CREATE TRIGGER remote_sync_journal_added
            AFTER INSERT ON remote_sync_changes BEGIN
                UPDATE remote_sync_state SET high_seq = max(high_seq, NEW.seq),
                    entry_count = entry_count + 1,
                    payload_bytes = payload_bytes + length(CAST(NEW.payload AS BLOB)) WHERE id = 1;
            END""")
        connection.execute("""CREATE TRIGGER remote_sync_journal_removed
            AFTER DELETE ON remote_sync_changes BEGIN
                UPDATE remote_sync_state SET floor_seq = max(floor_seq, OLD.seq),
                    entry_count = max(0, entry_count - 1),
                    payload_bytes = max(0, payload_bytes - length(CAST(OLD.payload AS BLOB))) WHERE id = 1;
            END""")
        for entity, table in (("conversation", "conversations"), ("message", "messages"),
                              ("screen_event", "screen_events")):
            cid = "NEW.id" if entity == "conversation" else "NEW.conversation_id"
            before = remote_sync_projection(entity, "OLD.")
            after = remote_sync_projection(entity, "NEW.")
            # A private summary/title-generator flag update does not warrant
            # another public record. Request status/reply changes still do.
            connection.execute(f"DROP TRIGGER remote_sync_{entity}_update")
            connection.execute(f"""CREATE TRIGGER remote_sync_{entity}_update
                AFTER UPDATE ON {table} WHEN {before} IS NOT {after}
                BEGIN INSERT INTO remote_sync_changes
                    (entity, entity_id, conversation_id, deleted, payload)
                    VALUES ('{entity}', NEW.id, {cid}, 0, {after}); END""")
        connection.execute("UPDATE remote_sync_schema SET version = ? WHERE id = 1",
                           (2,))

    @staticmethod
    def _migrate_remote_image_refs(connection: sqlite3.Connection, *,
                                   publish_conversations: bool = False) -> None:
        """Refresh public projections without rewriting immutable journal rows.

        v14 publishes document attachment names, sizes and opaque references.
        v13 publishes specific computer actions and subagent lifecycle labels,
        while still excluding desktop-only commentary and operation details.
        v12 publishes DeepSeek Harness tool labels and errors after upgrade.
        v11 publishes direct-request delegation labels in existing traces.
        v10 maps queued to wire pending and refreshes startup error labels;
        v9 publishes boolean title provenance. Already caught-up clients
        receive conversation and public execution records; old journal payloads, operation
        receipts, tombstones and archive data remain unchanged.
        """
        connection.execute("DELETE FROM remote_sync_snapshots")
        for entity, table in (("message", "messages"), ("conversation", "conversations")):
            after = remote_sync_projection(entity, "NEW.")
            before = remote_sync_projection(entity, "OLD.")
            cid = "NEW.id" if entity == "conversation" else "NEW.conversation_id"
            for operation in ("insert", "update"):
                connection.execute(f"DROP TRIGGER remote_sync_{entity}_{operation}")
                condition = f" WHEN {before} IS NOT {after}" if operation == "update" else ""
                connection.execute(f"""CREATE TRIGGER remote_sync_{entity}_{operation}
                    AFTER {operation.upper()} ON {table}{condition}
                    BEGIN INSERT INTO remote_sync_changes
                        (entity, entity_id, conversation_id, deleted, payload)
                        VALUES ('{entity}', NEW.id, {cid}, 0, {after}); END""")
        if publish_conversations:
            projection = remote_sync_projection("conversation")
            connection.execute(f"""INSERT INTO remote_sync_changes
                (entity, entity_id, conversation_id, deleted, payload)
                SELECT 'conversation', id, id, 0, {projection} FROM conversations ORDER BY id""")
            message_projection = remote_sync_projection("message", "record.")
            connection.execute(f"""INSERT INTO remote_sync_changes
                (entity, entity_id, conversation_id, deleted, payload)
                SELECT 'message', record.id, record.conversation_id, 0, {message_projection} FROM messages AS record
                WHERE CASE WHEN json_valid(record.metadata)
                    THEN json_extract(record.metadata, '$.request_status') = 'queued' ELSE 0 END
                    OR json_type({message_projection}, '$.agent_trace') = 'object'
                ORDER BY record.id""")
            maintain_remote_sync(connection)
        connection.execute("UPDATE remote_sync_schema SET version = ? WHERE id = 1",
                           (REMOTE_SYNC_SCHEMA_VERSION,))

    @staticmethod
    def _migrate_v1(connection: sqlite3.Connection) -> None:
        statements = (
            """CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY, title TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active'
            )""",
            """CREATE TABLE IF NOT EXISTS screen_events (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                observed_at TEXT NOT NULL, app_name TEXT NOT NULL DEFAULT '',
                context_summary TEXT NOT NULL, event_type TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}',
                UNIQUE(id, conversation_id)
            )""",
            """CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                content TEXT NOT NULL CHECK(length(trim(content)) > 0),
                created_at TEXT NOT NULL,
                source TEXT NOT NULL CHECK(source IN ('user', 'assistant', 'proactive_screen')),
                screen_event_id TEXT,
                metadata TEXT NOT NULL DEFAULT '{}',
                FOREIGN KEY(screen_event_id, conversation_id)
                    REFERENCES screen_events(id, conversation_id) ON DELETE CASCADE,
                CHECK((role = 'user' AND source = 'user' AND screen_event_id IS NULL)
                    OR (role = 'assistant' AND source = 'assistant' AND screen_event_id IS NULL)
                    OR (role = 'assistant' AND source = 'proactive_screen'
                        AND screen_event_id IS NOT NULL))
            )""",
            "CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations(updated_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_event ON messages(screen_event_id) WHERE screen_event_id IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_events_conversation ON screen_events(conversation_id, observed_at DESC)",
        )
        for statement in statements:
            connection.execute(statement)

    @staticmethod
    def _migrate_v2(connection: sqlite3.Connection) -> None:
        existing = {row[1] for row in connection.execute("PRAGMA table_info(conversations)")}
        additions = {
            "title_generated": "INTEGER NOT NULL DEFAULT 0 CHECK(title_generated IN (0,1))",
            "title_manual": "INTEGER NOT NULL DEFAULT 0 CHECK(title_manual IN (0,1))",
            "summary_through_id": "TEXT",
            "message_count": "INTEGER NOT NULL DEFAULT 0 CHECK(message_count >= 0)",
        }
        for name, declaration in additions.items():
            if name not in existing:
                connection.execute(f"ALTER TABLE conversations ADD COLUMN {name} {declaration}")
        connection.execute("""UPDATE conversations SET message_count =
            (SELECT count(*) FROM messages WHERE messages.conversation_id = conversations.id)""")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS message_added_count AFTER INSERT ON messages
            BEGIN UPDATE conversations SET message_count = message_count + 1
                WHERE id = NEW.conversation_id; END""")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS message_removed_count AFTER DELETE ON messages
            BEGIN UPDATE conversations SET message_count = max(0, message_count - 1)
                WHERE id = OLD.conversation_id; END""")

    @staticmethod
    def _migrate_v3(connection: sqlite3.Connection) -> None:
        """Keep legacy event IDs while separating camera and screen provenance."""
        connection.execute("""ALTER TABLE screen_events ADD COLUMN source_kind
            TEXT NOT NULL DEFAULT 'screen' CHECK(source_kind IN ('screen', 'camera'))""")
        # SQLite cannot widen a CHECK constraint in place. Copy explicit rowids
        # as well, since equal timestamps use rowid to retain message order.
        connection.execute("""CREATE TABLE messages_v3 (
            id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
            content TEXT NOT NULL CHECK(length(trim(content)) > 0),
            created_at TEXT NOT NULL,
            source TEXT NOT NULL CHECK(source IN ('user', 'assistant', 'proactive_screen', 'proactive_camera')),
            screen_event_id TEXT,
            metadata TEXT NOT NULL DEFAULT '{}',
            FOREIGN KEY(screen_event_id, conversation_id)
                REFERENCES screen_events(id, conversation_id) ON DELETE CASCADE,
            CHECK((role = 'user' AND source = 'user' AND screen_event_id IS NULL)
                OR (role = 'assistant' AND source = 'assistant' AND screen_event_id IS NULL)
                OR (role = 'assistant' AND source IN ('proactive_screen', 'proactive_camera')
                    AND screen_event_id IS NOT NULL))
        )""")
        connection.execute("""INSERT INTO messages_v3
            (rowid, id, conversation_id, role, content, created_at, source, screen_event_id, metadata)
            SELECT rowid, id, conversation_id, role, content, created_at, source, screen_event_id, metadata
            FROM messages""")
        connection.execute("DROP TRIGGER IF EXISTS message_added_count")
        connection.execute("DROP TRIGGER IF EXISTS message_removed_count")
        connection.execute("DROP TABLE messages")
        connection.execute("ALTER TABLE messages_v3 RENAME TO messages")
        connection.execute("CREATE INDEX idx_messages_conversation ON messages(conversation_id, created_at)")
        connection.execute("""CREATE UNIQUE INDEX idx_messages_event ON messages(screen_event_id)
            WHERE screen_event_id IS NOT NULL""")
        connection.execute("""CREATE TRIGGER message_added_count AFTER INSERT ON messages
            BEGIN UPDATE conversations SET message_count = message_count + 1
                WHERE id = NEW.conversation_id; END""")
        connection.execute("""CREATE TRIGGER message_removed_count AFTER DELETE ON messages
            BEGIN UPDATE conversations SET message_count = max(0, message_count - 1)
                WHERE id = OLD.conversation_id; END""")

    @staticmethod
    def _ensure_conversation(connection: sqlite3.Connection, conversation_id: str,
                             fallback_title: str, timestamp: str) -> None:
        title = " ".join(fallback_title.split())[:32] or "新对话"
        connection.execute("""INSERT OR IGNORE INTO conversations
            (id, title, summary, created_at, updated_at, status)
            VALUES (?, ?, '', ?, ?, 'active')""", (conversation_id, title, timestamp, timestamp))

    @staticmethod
    def _touch(connection: sqlite3.Connection, conversation_id: str, timestamp: str) -> None:
        # A delayed assistant result must not move updated_at backwards.
        connection.execute("""UPDATE conversations SET updated_at = CASE
            WHEN aura_timestamp(updated_at) = '~'
                OR aura_timestamp(?) > aura_timestamp(updated_at) THEN ?
            ELSE updated_at END WHERE id = ?""", (timestamp, timestamp, conversation_id))

    def list_conversations(self, query: str = "") -> list[dict]:
        _text(query, allow_empty=True)
        with self._connection() as connection:
            if query.strip():
                # Escape LIKE metacharacters so the UI performs a literal search.
                pattern = "%" + query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                rows = connection.execute("""SELECT c.*, (
                        SELECT m.id FROM messages m WHERE m.conversation_id = c.id
                        AND m.content LIKE ? ESCAPE '\\'
                        ORDER BY aura_timestamp(m.created_at) DESC, m.rowid DESC LIMIT 1
                    ) AS matched_message_id FROM conversations c
                    WHERE c.message_count > 0 AND (c.title LIKE ? ESCAPE '\\'
                        OR EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id
                                   AND m.content LIKE ? ESCAPE '\\'))
                    ORDER BY aura_timestamp(c.updated_at) DESC, c.id DESC""", (pattern, pattern, pattern)).fetchall()
            else:
                rows = connection.execute("""SELECT * FROM conversations WHERE message_count > 0
                    ORDER BY aura_timestamp(updated_at) DESC, id DESC""").fetchall()
            return [_decoded(row) for row in rows]

    def get_conversation(self, conversation_id: str) -> dict | None:
        _identifier(conversation_id)
        with self._connection() as connection:
            return _decoded(connection.execute("SELECT * FROM conversations WHERE id = ?",
                                               (conversation_id,)).fetchone())

    def load_messages(self, conversation_id: str) -> list[dict]:
        _identifier(conversation_id)
        with self._connection() as connection:
            rows = connection.execute("""SELECT m.*, r.feedback_type AS reminder_feedback FROM messages AS m
                LEFT JOIN visual_receipts AS r ON r.message_id = m.id
                WHERE m.conversation_id = ?
                ORDER BY aura_timestamp(m.created_at) ASC, m.rowid ASC""", (conversation_id,)).fetchall()
            messages = [_decoded(row) for row in rows]
            events = {row["id"]: _decoded(row) for row in connection.execute(
                "SELECT * FROM screen_events WHERE conversation_id = ?", (conversation_id,))}
            for message in messages:
                feedback = message.pop("reminder_feedback")
                event_id = message.get("screen_event_id")
                if event_id:
                    event = dict(events[event_id])
                    event["message_id"] = message["id"]
                    event["comment"] = message["content"]
                    if feedback:
                        event["reminder_feedback"] = feedback
                    message["screen_event"] = event
            return messages

    def image_reference_summary(self, image_ids) -> dict[str, dict[str, int]]:
        """Worker-only reference counts, without returning archive identities."""
        return self._image_reference_state(image_ids, include_revision=False)

    def image_reference_snapshot(self, image_ids) -> dict[str, dict[str, int | str]]:
        """Counts and an opaque digest of each exact message/CID reference set."""
        return self._image_reference_state(image_ids, include_revision=True)

    def _image_reference_state(self, image_ids, *, include_revision):
        """Worker-only counts across archive metadata, without reading text.

        Optional root references may be absent/null. A present pair follows
        the existing protocol: an array of objects with a required image_id.
        Ambiguous or corrupt references fail closed before returning counts.
        """
        if (not isinstance(image_ids, (list, tuple)) or len(image_ids) > 50
                or any(not isinstance(value, str) or not IMAGE_ID.fullmatch(value) for value in image_ids)):
            raise StoreError("图片引用查询参数无效。")
        wanted = tuple(dict.fromkeys(image_ids))
        if not wanted:
            return {}
        damaged = "聊天记录图片引用信息损坏，暂时无法确认图片使用情况。"
        sources = "WITH sources AS (" + _IMAGE_REFERENCE_SOURCES + ")"
        with self._connection() as connection:
            # SELECT does not start a transaction in Python's default SQLite
            # mode. Pin one read snapshot for validation and the final counts.
            connection.execute("BEGIN")
            invalid_json = connection.execute(sources + """ SELECT EXISTS(
                SELECT 1 FROM sources WHERE CASE WHEN json_valid(metadata)
                THEN json_type(metadata) IS NOT 'object' ELSE 1 END)""").fetchone()[0]
            if invalid_json:
                raise StoreError(damaged)
            invalid_reference = connection.execute(sources + """,
                fields AS (SELECT s.source_kind,s.source_id,j.key,j.type,j.atom,j.value,
                    instr(json_extract(s.metadata,j.fullkey,j.fullkey),?) AS has_nul
                    FROM sources AS s,json_each(s.metadata) AS j
                    WHERE j.key IN ('image_id','context_image_id','desktop_image_id','context_image_pair')),
                pairs AS (SELECT f.source_kind,f.source_id,p.key AS pair_index,p.type,p.value
                    FROM fields AS f,json_each(CASE WHEN f.key='context_image_pair' AND f.type='array'
                        THEN f.value ELSE '[]' END) AS p WHERE f.key='context_image_pair'),
                pair_ids AS (SELECT p.source_kind,p.source_id,p.pair_index,j.type,j.atom,
                    instr(json_extract(p.value,j.fullkey,j.fullkey),?) AS has_nul
                    FROM pairs AS p LEFT JOIN json_each(CASE WHEN p.type='object'
                        THEN p.value ELSE '{}' END) AS j ON j.key='image_id')
                SELECT EXISTS(
                    SELECT 1 FROM fields WHERE
                        (key IN ('image_id','context_image_id','desktop_image_id') AND NOT
                            (type='null' OR (type='text' AND length(atom)=64
                                AND length(CAST(atom AS BLOB))=64 AND atom NOT GLOB '*[^0-9a-f]*' AND has_nul=0)))
                        OR (key='context_image_pair' AND type NOT IN ('null','array'))
                    UNION ALL SELECT 1 FROM fields GROUP BY source_kind,source_id,key HAVING count(*)>1
                    UNION ALL SELECT 1 FROM pairs WHERE type IS NOT 'object'
                    UNION ALL SELECT 1 FROM pair_ids WHERE type IS NOT 'text'
                        OR length(atom)!=64 OR length(CAST(atom AS BLOB))!=64 OR atom GLOB '*[^0-9a-f]*' OR has_nul!=0
                    UNION ALL SELECT 1 FROM pair_ids
                        GROUP BY source_kind,source_id,pair_index HAVING count(*)>1)""", (r"\u0000", r"\u0000")).fetchone()[0]
            if invalid_reference:
                raise StoreError(damaged)
            placeholders = ",".join("(?)" for _ in wanted)
            reference_cte = ("WITH wanted(image_id) AS (VALUES " + placeholders + "), sources AS ("
                + _IMAGE_REFERENCE_SOURCES + """), refs AS (
                    SELECT s.message_id,s.conversation_id,j.atom AS image_id
                    FROM sources AS s,json_each(s.metadata) AS j
                    WHERE j.key IN ('image_id','context_image_id','desktop_image_id') AND j.type='text'
                    UNION ALL SELECT s.message_id,s.conversation_id,i.atom
                    FROM sources AS s,json_each(s.metadata) AS f,
                        json_each(CASE WHEN f.key='context_image_pair' AND f.type='array'
                            THEN f.value ELSE '[]' END) AS p,json_each(p.value) AS i
                    WHERE f.key='context_image_pair' AND i.key='image_id' AND i.type='text')""")
            rows = connection.execute(reference_cte + """ SELECT w.image_id,count(DISTINCT r.message_id) AS message_count,
                    count(DISTINCT r.conversation_id) AS conversation_count,
                    max(CASE WHEN r.image_id IS NOT NULL AND r.message_id IS NULL THEN 1 ELSE 0 END) AS orphan
                FROM wanted AS w LEFT JOIN refs AS r ON r.image_id=w.image_id GROUP BY w.image_id""", wanted).fetchall()
            if any(row["orphan"] for row in rows):
                raise StoreError("图片引用关系无法确认，请保留聊天记录后重试。")
            counts = {row["image_id"]: {"message_count": row["message_count"],
                      "conversation_count": row["conversation_count"]} for row in rows}
            if include_revision:
                hashers = {image_id: hashlib.sha256(b"aura.image-reference-set.v1\0") for image_id in wanted}
                for image_id, hasher in hashers.items():
                    encoded = image_id.encode("utf-8")
                    hasher.update(len(encoded).to_bytes(8, "big"))
                    hasher.update(encoded)
                # Stream only identity columns. Length prefixes distinguish
                # arbitrary legacy IDs without a delimiter collision, while
                # DISTINCT removes duplicate paths for the same message.
                for reference in connection.execute(reference_cte + """
                    SELECT DISTINCT r.image_id,r.message_id,r.conversation_id
                    FROM refs AS r JOIN wanted AS w ON w.image_id=r.image_id
                    ORDER BY r.image_id,r.message_id,r.conversation_id""", wanted):
                    hasher = hashers[reference["image_id"]]
                    for name in ("image_id", "message_id", "conversation_id"):
                        encoded = _identifier(reference[name]).encode("utf-8")
                        hasher.update(len(encoded).to_bytes(8, "big"))
                        hasher.update(encoded)
                for image_id, hasher in hashers.items():
                    counts[image_id]["reference_revision"] = hasher.hexdigest()
            return {image_id: counts[image_id] for image_id in wanted}

    def read_conversation_generation(self, conversation_id: str) -> str | None:
        """Read the same first-message identity without materializing history.

        Timestamp normalization and rowid tie-breaking must match load_messages:
        imports may use different UTC offsets or arrive out of chronological
        order. This is an observation, not a new execution authorization.
        """
        _identifier(conversation_id)
        with self._connection() as connection:
            row = connection.execute("""SELECT id FROM messages WHERE conversation_id = ?
                ORDER BY aura_timestamp(created_at) ASC, rowid ASC LIMIT 1""", (conversation_id,)).fetchone()
            return row[0] if row is not None else None

    def read_message(self, conversation_id: str, message_id: str) -> dict | None:
        """Read one exact host queue identity using an operation-owned connection."""
        _queued_identifier(conversation_id)
        _queued_identifier(message_id)
        with self._connection() as connection:
            return _decoded(connection.execute("SELECT * FROM messages WHERE conversation_id = ? AND id = ?",
                (conversation_id, message_id)).fetchone())

    def save_queued_agent_message(self, conversation_id: str, message_id: str, content: str, *,
                                  origin_peer_id: str, operation_id: str,
                                  authorization_scope: str, settings_scope: str,
                                  image_id: str | None = None,
                                  file_metadata: dict | None = None,
                                  created_at: str | None = None) -> dict:
        """Persist host-approved queue origin atomically; never mint a grant.

        Remote imports cannot set this private origin. Retries must match its
        immutable identity and return the existing row without overwriting a
        newer execution/status/result. Existing conversations only.
        """
        _queued_identifier(conversation_id)
        _queued_identifier(message_id)
        _queued_identifier(operation_id)
        for value in (origin_peer_id, authorization_scope, settings_scope):
            _queued_scope(value)
        if image_id is not None:
            _queued_scope(image_id)
        file_metadata = checked_file_metadata(file_metadata)
        if image_id is not None and file_metadata:
            raise StoreError("一次只能发送一个附件。")
        _text(content)
        timestamp = _text(created_at) if created_at is not None else _now()
        try:
            content.encode("utf-8")
            timestamp.encode("utf-8")
        except UnicodeError:
            raise StoreError("排队消息文本格式无效。") from None
        origin = {"version": 1, "peer_id": origin_peer_id, "request_id": operation_id,
                  "authorization_scope": authorization_scope, "settings_scope": settings_scope}
        metadata = {"request_status": "queued", "execution_mode": "agent", "agent_queue_origin": origin}
        if image_id is not None:
            metadata["image_id"] = image_id
        metadata.update(file_metadata)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)).fetchone():
                raise StoreError("排队任务对应的会话不存在。")
            if connection.execute("""SELECT 1 FROM remote_sync_tombstones
                    WHERE (entity = 'message' AND entity_id = ?)
                        OR (entity = 'conversation' AND entity_id = ?) LIMIT 1""",
                    (message_id, conversation_id)).fetchone():
                raise StoreError("已删除的排队消息不能恢复。")
            existing = _decoded(connection.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())
            if existing is not None:
                previous = existing["metadata"]
                if (existing["conversation_id"] != conversation_id or existing["role"] != "user"
                        or existing["source"] != "user" or existing.get("screen_event_id") is not None
                        or existing["content"] != content or previous.get("execution_mode") != "agent"
                        or previous.get("agent_queue_origin") != origin or previous.get("image_id") != image_id
                        or previous.get("file_id") != file_metadata.get("file_id")):
                    raise StoreError("排队消息身份或内容发生冲突。")
                return existing
            connection.execute("""INSERT INTO messages
                (id, conversation_id, role, content, created_at, source, metadata)
                VALUES (?, ?, 'user', ?, ?, 'user', ?)""",
                (message_id, conversation_id, content, timestamp, _metadata(metadata)))
            self._touch(connection, conversation_id, timestamp)
            return _decoded(connection.execute("SELECT * FROM messages WHERE id = ? AND conversation_id = ?",
                (message_id, conversation_id)).fetchone())

    def append_message(self, conversation_id: str, role: str, content: str, source: str,
                       *, message_id: str | None = None, metadata: dict | None = None,
                       created_at: str | None = None) -> dict:
        _identifier(conversation_id)
        message_id = _identifier(message_id or str(uuid4()))
        _text(content)
        if (role, source) not in {("user", "user"), ("assistant", "assistant")}:
            raise StoreError("消息角色或来源无效，画面评论必须通过事件接口保存。")
        encoded = _metadata(metadata)
        timestamp = _text(created_at) if created_at is not None else _now()
        with self._connection() as connection:
            self._ensure_conversation(connection, conversation_id, content, timestamp)
            connection.execute("""INSERT INTO messages
                (id, conversation_id, role, content, created_at, source, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (message_id, conversation_id, role, content, timestamp, source, encoded))
            self._touch(connection, conversation_id, timestamp)
            return _decoded(connection.execute("SELECT * FROM messages WHERE id = ?",
                                               (message_id,)).fetchone())

    def append_screen_comment(self, conversation_id: str, content: str, *, event_id: str,
                              app_name: str, context_summary: str, event_type: str,
                              observed_at: str | None = None, metadata: dict | None = None,
                              message_id: str | None = None, source_kind: str = "screen",
                              created_at: str | None = None) -> dict:
        """Save a visual event; the legacy name/container also supports cameras."""
        if not isinstance(source_kind, str) or source_kind not in {"screen", "camera"}:
            raise StoreError("画面来源必须为屏幕或摄像头。")
        _identifier(conversation_id)
        _identifier(event_id)
        message_id = _identifier(message_id or str(uuid4()))
        _text(content)
        _text(app_name, allow_empty=True)
        _text(context_summary)
        _text(event_type)
        encoded = _metadata(metadata)
        timestamp = _text(observed_at) if observed_at is not None else _now()
        message_timestamp = _text(created_at) if created_at is not None else timestamp
        with self._connection() as connection:
            self._ensure_conversation(connection, conversation_id, context_summary, message_timestamp)
            connection.execute("""INSERT INTO screen_events
                (id, conversation_id, observed_at, app_name, context_summary, event_type, metadata, source_kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (event_id, conversation_id, timestamp,
                app_name, context_summary, event_type, encoded, source_kind))
            connection.execute("""INSERT INTO messages
                (id, conversation_id, role, content, created_at, source, screen_event_id, metadata)
                VALUES (?, ?, 'assistant', ?, ?, ?, ?, '{}')""",
                (message_id, conversation_id, content, message_timestamp, "proactive_" + source_kind, event_id))
            self._touch(connection, conversation_id, message_timestamp)
            result = _decoded(connection.execute("SELECT * FROM messages WHERE id = ?",
                                                (message_id,)).fetchone())
            event = _decoded(connection.execute("SELECT * FROM screen_events WHERE id = ?",
                                               (event_id,)).fetchone())
            event["message_id"] = message_id
            event["comment"] = content
            result["screen_event"] = event
            return result

    def complete_request(self, conversation_id: str, user_message_id: str, content: str,
                         *, emotion: str = "neutral", execution=None, artifact_refs=(), delivery=None) -> dict:
        """Save the assistant turn and complete its user turn in one transaction.

        A disk failure cannot leave a reply with a retryable user turn. Replaying
        a completed request returns its existing reply instead of duplicating it.
        """
        _identifier(conversation_id)
        _identifier(user_message_id)
        _text(content)
        if (not isinstance(artifact_refs, (tuple, list)) or len(artifact_refs) > 16
                or any(not isinstance(ref, str) or not re.fullmatch(r"artifact_[a-f0-9]{64}", ref) for ref in artifact_refs)):
            raise StoreError("交付文件标识无效。")
        if execution is not None:
            execution = normalize_execution(execution)
        timestamp, message_id = _now(), str(uuid4())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            user = _decoded(connection.execute(
                "SELECT * FROM messages WHERE id = ? AND conversation_id = ? AND role = 'user'",
                (user_message_id, conversation_id)).fetchone())
            if user is None:
                raise StoreError("指定用户消息不存在，无法保存回复。")
            existing = connection.execute("""SELECT * FROM messages
                WHERE conversation_id = ? AND role = 'assistant' AND source = 'assistant'
                AND json_extract(metadata, '$.reply_to') = ? LIMIT 1""",
                (conversation_id, user_message_id)).fetchone()
            if existing is not None:
                user["metadata"].pop("image_error_code", None)
                connection.execute("UPDATE messages SET metadata = ? WHERE id = ? AND conversation_id = ?",
                                   (_metadata(dict(user["metadata"], request_status="complete")),
                                    user_message_id, conversation_id))
                return _decoded(existing)
            metadata = dict(user["metadata"], request_status="complete")
            metadata.pop("image_error_code", None)
            metadata.pop("agent_error_code", None)
            if execution is not None:
                metadata["execution"] = merge_execution(metadata.get("execution"), execution)
            assistant_metadata = {"emotion": emotion, "reply_to": user_message_id}
            if delivery is not None:
                assistant_metadata["delivery"] = delivery
            if artifact_refs:
                assistant_metadata["artifact_refs"] = list(dict.fromkeys(artifact_refs))
            if metadata.get("execution_mode") == "agent":
                assistant_metadata["execution_mode"] = "agent"
            if isinstance(metadata.get("execution"), dict):
                assistant_metadata["execution"] = normalize_execution(metadata["execution"])
            connection.execute("""INSERT INTO messages
                (id, conversation_id, role, content, created_at, source, metadata)
                VALUES (?, ?, 'assistant', ?, ?, 'assistant', ?)""",
                (message_id, conversation_id, content, timestamp,
                  _metadata(assistant_metadata)))
            connection.execute("UPDATE messages SET metadata = ? WHERE id = ? AND conversation_id = ?",
                               (_metadata(metadata), user_message_id, conversation_id))
            self._touch(connection, conversation_id, timestamp)
            return _decoded(connection.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())

    def get_screen_event(self, event_id: str, conversation_id: str) -> dict | None:
        _identifier(event_id)
        _identifier(conversation_id)
        with self._connection() as connection:
            return _decoded(connection.execute("""SELECT e.*, m.id AS message_id, m.content AS comment
                FROM screen_events e LEFT JOIN messages m ON m.screen_event_id = e.id
                    AND m.conversation_id = e.conversation_id
                WHERE e.id = ? AND e.conversation_id = ?""", (event_id, conversation_id)).fetchone())

    def update_screen_event_proposal_status(
        self,
        conversation_id: str,
        message_id: str,
        status: str,
        *,
        resolved_at: str | None = None,
        linked_user_message_id: str | None = None,
        user_turn: dict | None = None,
    ) -> dict | None:
        """Atomically transition a pending screen proposal to a resolved state."""
        _identifier(conversation_id)
        _identifier(message_id)
        if not isinstance(status, str) or status not in {"accepted_agent", "accepted_explain", "dismissed", "snoozed", "less_often"}:
            raise StoreError("主动提案状态无效。")
        if linked_user_message_id is not None:
            _identifier(linked_user_message_id)
        timestamp = _text(resolved_at) if resolved_at is not None else _now()
        with self._connection() as connection:
            # A gesture should return promptly if another process holds the archive lock.
            connection.execute("PRAGMA busy_timeout = 250")
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT screen_event_id FROM messages WHERE id = ? AND conversation_id = ?",
                (message_id, conversation_id),
            ).fetchone()
            if row is None or not row["screen_event_id"]:
                return None
            event = _decoded(connection.execute(
                "SELECT * FROM screen_events WHERE id = ? AND conversation_id = ?",
                (row["screen_event_id"], conversation_id),
            ).fetchone())
            if event is None or event["source_kind"] != "screen":
                return None
            metadata = dict(event.get("metadata") or {})
            proposal = metadata.get("proposal")
            if not isinstance(proposal, dict) or proposal.get("status", "pending") != "pending":
                return None
            if user_turn is not None:
                if (status not in {"accepted_agent", "accepted_explain"} or user_turn["id"] != linked_user_message_id
                        or user_turn["conversation_id"] != conversation_id or user_turn["role"] != "user"):
                    raise StoreError("提案与任务消息不匹配。")
                connection.execute("""INSERT INTO messages (id, conversation_id, role, content, created_at, source, metadata)
                    VALUES (?, ?, 'user', ?, ?, 'user', ?)""", (linked_user_message_id, conversation_id,
                    _text(user_turn["content"]), user_turn["created_at"], _metadata(user_turn["metadata"])))
                self._touch(connection, conversation_id, user_turn["created_at"])
            preference, expires = None, None
            if status == "snoozed":
                app = self._app_key(event["app_name"])
                if not app:
                    raise StoreError("此次事件缺少应用信息。")
                expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="microseconds")
                connection.execute("""INSERT INTO app_snoozes VALUES (?,?) ON CONFLICT(app_name)
                    DO UPDATE SET expires_at=excluded.expires_at""", (app, expires))
            else:
                action = {"accepted_agent":"accept_agent", "accepted_explain":"accept_explain",
                          "dismissed":"dismiss", "less_often":"mute_similar"}[status]
                category = self._event_category(event)
                if category:
                    preference = self._feedback_in_transaction(connection, category,
                        (event["event_type"] or "other")[:40], action, timestamp)
            updated_proposal = dict(proposal)
            updated_proposal["status"] = status
            updated_proposal["resolved_at"] = timestamp
            if linked_user_message_id is not None:
                updated_proposal["linked_user_message_id"] = linked_user_message_id
            metadata["proposal"] = updated_proposal
            connection.execute(
                "UPDATE screen_events SET metadata = ? WHERE id = ? AND conversation_id = ?",
                (_metadata(metadata), event["id"], conversation_id),
            )
            event.update(metadata=metadata, message_id=message_id, updated_preference=preference, snoozed_until=expires)
            return event

    def recent_screen_events(self, conversation_id: str, query: str = "", limit: int = 3) -> list[dict]:
        _identifier(conversation_id)
        _text(query, allow_empty=True)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise StoreError("画面事件查询数量无效。")
        with self._connection() as connection:
            # Pull a small, current-session-only window. References such as “刚才”
            # have no lexical overlap; in that case return the newest events.
            rows = connection.execute("""SELECT e.*, m.id AS message_id, m.content AS comment
                FROM screen_events e JOIN messages m ON m.screen_event_id = e.id
                    AND m.conversation_id = e.conversation_id
                WHERE e.conversation_id = ? ORDER BY aura_timestamp(e.observed_at) DESC, e.rowid DESC LIMIT 250""",
                (conversation_id,)).fetchall()
            events = [_decoded(row) for row in rows]
            tokens = re.findall(r"[a-z0-9_.+-]{2,}|[\u3400-\u9fff]{2,}", query.casefold()[:2000])
            words = {w for w in tokens if w not in {"刚才", "之前", "看到", "那个", "一下", "怎么"}}
            for token in tokens:
                if ord(token[0]) >= 0x3400:
                    words.update(token[i:i+2] for i in range(len(token)-1)
                                 if token[i:i+2] not in {"刚才", "之前", "看到", "那个", "一下", "怎么"})
            if words:
                documents = [(event["context_summary"] + " " + event["comment"] + " " + event["app_name"]).casefold()
                             for event in events]
                hits = [{word for word in words if word in document} for document in documents]
                # Rare terms (e.g. 模块) identify a specific incident; common words mostly preserve recency.
                counts = Counter(word for matched in hits for word in matched)
                scored = [(sum((1 + min(8, len(word))) / counts[word] for word in matched), index, event)
                          for index, (matched, event) in enumerate(zip(hits, events))]
                if any(score for score, _, _ in scored):
                    events = [event for _, _, event in sorted(scored, key=lambda item: (-item[0], item[1]))]
            return events[:limit]

    @staticmethod
    def _preference_dict(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        return {
            "app_category": row["app_category"],
            "event_kind": row["event_kind"],
            "ema_reward": float(row["ema_reward"]),
            "trial_count": int(row["trial_count"]),
            "importance_offset": float(row["importance_offset"]),
            "cooldown_multiplier": float(row["cooldown_multiplier"]),
            "updated_at": row["updated_at"],
        }

    def get_interaction_preference(self, app_category: str, event_kind: str) -> dict | None:
        if app_category not in APP_CATEGORIES:
            raise StoreError("应用类别无效。")
        clean_kind = _text(event_kind)[:40]
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM interaction_preferences WHERE app_category = ? AND event_kind = ?",
                (app_category, clean_kind),
            ).fetchone()
            return self._preference_dict(row)

    def list_interaction_preferences(self) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM interaction_preferences ORDER BY trial_count DESC, updated_at DESC"
            ).fetchall()
            return [self._preference_dict(row) for row in rows]

    def upsert_interaction_preference(
        self,
        app_category: str,
        event_kind: str,
        *,
        ema_reward: float,
        trial_count: int,
        importance_offset: float,
        cooldown_multiplier: float,
        updated_at: str | None = None,
    ) -> dict:
        if app_category not in APP_CATEGORIES:
            raise StoreError("应用类别无效。")
        clean_kind = _text(event_kind)[:40]
        if (isinstance(trial_count, bool) or not isinstance(trial_count, int) or trial_count < 0
                or not -1.0 <= ema_reward <= 1.0
                or not -0.15 <= importance_offset <= 0.25
                or not 0.7 <= cooldown_multiplier <= 3.0):
            raise StoreError("交互偏好参数超出有效范围。")
        timestamp = _text(updated_at) if updated_at is not None else _now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""INSERT INTO interaction_preferences
                (app_category, event_kind, ema_reward, trial_count, importance_offset, cooldown_multiplier, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(app_category, event_kind) DO UPDATE SET
                    ema_reward = excluded.ema_reward,
                    trial_count = excluded.trial_count,
                    importance_offset = excluded.importance_offset,
                    cooldown_multiplier = excluded.cooldown_multiplier,
                    updated_at = excluded.updated_at""", (
                app_category, clean_kind, float(ema_reward), trial_count,
                float(importance_offset), float(cooldown_multiplier), timestamp,
            ))
            row = connection.execute(
                "SELECT * FROM interaction_preferences WHERE app_category = ? AND event_kind = ?",
                (app_category, clean_kind),
            ).fetchone()
            return self._preference_dict(row)

    @staticmethod
    def _event_category(event):
        trace = event["metadata"].get("decision_trace")
        category = trace.get("app_category") if isinstance(trace, dict) else None
        if isinstance(category, str) and category in APP_CATEGORIES:
            return category
        if event["app_name"].strip():
            return classify_app_category(event["app_name"], event["context_summary"])
        return None

    def record_visual_signal(self, message_id, outcome, *, conversation_id=None) -> bool:
        """Remember each display opportunity, open and timeout separately from learning."""
        column = {"displayed": "displayed_at", "bubble_click": "opened_at",
                  "natural_expire": "expired_at"}.get(outcome)
        if not column:
            return False
        _identifier(message_id)
        if conversation_id is not None:
            _identifier(conversation_id)
        with self._connection() as connection:
            connection.execute("PRAGMA busy_timeout = 250")
            result = connection.execute(f"""INSERT INTO visual_receipts (message_id, {column})
                SELECT id, ? FROM messages WHERE id = ? AND role = 'assistant'
                  AND source IN ('proactive_screen', 'proactive_camera')
                  AND (? IS NULL OR conversation_id = ?)
                ON CONFLICT(message_id) DO UPDATE SET {column} = excluded.{column}
                WHERE visual_receipts.{column} IS NULL""",
                (_now(), message_id, conversation_id, conversation_id))
            return result.rowcount == 1

    def record_message_feedback(self, message_id, feedback_type, *, conversation_id=None,
                                updated_at=None) -> dict | None:
        """Claim one ordinary screen comment and update its original preference atomically."""
        if feedback_type not in {"mute_similar", "dismiss"}:
            return None
        _identifier(message_id)
        if conversation_id is not None:
            _identifier(conversation_id)
        timestamp = _text(updated_at) if updated_at is not None else _now()
        with self._connection() as connection:
            connection.execute("PRAGMA busy_timeout = 250")
            connection.execute("BEGIN IMMEDIATE")
            event = _decoded(connection.execute("""SELECT e.* FROM screen_events AS e
                JOIN messages AS m ON m.screen_event_id = e.id AND m.conversation_id = e.conversation_id
                WHERE m.id = ? AND m.role = 'assistant' AND m.source = 'proactive_screen'
                AND e.source_kind = 'screen' AND (? IS NULL OR m.conversation_id = ?)""",
                (message_id, conversation_id, conversation_id)).fetchone())
            if not event or "proposal" in event["metadata"]:
                return None
            category = self._event_category(event)
            if not category or not event["event_type"].strip():
                return None
            claimed = connection.execute("""INSERT INTO visual_receipts (message_id, feedback_type, feedback_at)
                VALUES (?, ?, ?) ON CONFLICT(message_id) DO UPDATE SET
                feedback_type = excluded.feedback_type, feedback_at = excluded.feedback_at
                WHERE visual_receipts.feedback_type IS NULL""", (message_id, feedback_type, timestamp))
            if claimed.rowcount != 1:
                return None
            return self._feedback_in_transaction(connection, category, event["event_type"][:40],
                                                 feedback_type, timestamp)

    def record_interaction_feedback(
        self,
        app_category: str,
        event_kind: str,
        feedback_type: str,
        *,
        updated_at: str | None = None,
    ) -> dict | None:
        if feedback_type in WEAK_FEEDBACK:
            return self.get_interaction_preference(app_category, event_kind)
        if app_category not in APP_CATEGORIES or feedback_type not in FEEDBACK_REWARDS:
            raise StoreError("交互反馈参数无效。")
        clean_kind = _text(event_kind)[:40]
        timestamp = _text(updated_at) if updated_at is not None else _now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._feedback_in_transaction(connection, app_category, clean_kind, feedback_type, timestamp)

    def _feedback_in_transaction(self, connection, app_category, clean_kind, feedback_type, timestamp):
        existing = connection.execute(
            "SELECT * FROM interaction_preferences WHERE app_category = ? AND event_kind = ?",
            (app_category, clean_kind),
        ).fetchone()
        current = (
            InteractionPreference(
                app_category=existing["app_category"],
                event_kind=existing["event_kind"],
                ema_reward=float(existing["ema_reward"]),
                trial_count=int(existing["trial_count"]),
                importance_offset=float(existing["importance_offset"]),
                cooldown_multiplier=float(existing["cooldown_multiplier"]),
                updated_at=existing["updated_at"],
            )
            if existing is not None else None
        )
        updated = update_preference(current, app_category, clean_kind, feedback_type, updated_at=timestamp)
        connection.execute("""INSERT INTO interaction_preferences
            (app_category, event_kind, ema_reward, trial_count, importance_offset, cooldown_multiplier, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(app_category, event_kind) DO UPDATE SET
                ema_reward = excluded.ema_reward,
                trial_count = excluded.trial_count,
                importance_offset = excluded.importance_offset,
                cooldown_multiplier = excluded.cooldown_multiplier,
                updated_at = excluded.updated_at""", (
            updated.app_category, updated.event_kind, updated.ema_reward, updated.trial_count,
            updated.importance_offset, updated.cooldown_multiplier, updated.updated_at,
        ))
        row = connection.execute(
            "SELECT * FROM interaction_preferences WHERE app_category = ? AND event_kind = ?",
            (app_category, clean_kind),
        ).fetchone()
        return self._preference_dict(row)

    def reset_interaction_preferences(self) -> int:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute("DELETE FROM interaction_preferences")
            return int(cursor.rowcount)

    def rename_conversation(self, conversation_id: str, title: str) -> None:
        _identifier(conversation_id)
        _text(title)
        clean_title = " ".join(title.split())[:100]
        with self._connection() as connection:
            cursor = connection.execute("""UPDATE conversations SET title = ?, title_manual = 1,
                title_generated = 1 WHERE id = ?""", (clean_title, conversation_id))
            if not cursor.rowcount:
                raise StoreError("指定会话不存在，无法重命名。")

    def delete_conversation(self, conversation_id: str) -> None:
        _identifier(conversation_id)
        with self._connection() as connection:
            connection.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))

    def clear_messages(self, conversation_id: str) -> None:
        _identifier(conversation_id)
        with self._connection() as connection:
            connection.execute("DELETE FROM messages WHERE conversation_id = ?", (conversation_id,))
            connection.execute("DELETE FROM screen_events WHERE conversation_id = ?", (conversation_id,))
            connection.execute("""UPDATE conversations SET summary = '', summary_through_id = NULL,
                title = CASE WHEN title_manual = 1 THEN title ELSE '新对话' END,
                title_generated = CASE WHEN title_manual = 1 THEN 1 ELSE 0 END,
                updated_at = ? WHERE id = ?""", (_now(), conversation_id))

    def update_metadata(self, conversation_id: str, *, title: str | None = None,
                        summary: str | None = None, summary_through_id: str | None = None,
                        guard_message_id: str | None = None) -> None:
        _identifier(conversation_id)
        if title is not None:
            _text(title)
        if summary is not None:
            _text(summary, allow_empty=True)
        if summary_through_id is not None:
            _identifier(summary_through_id)
        if guard_message_id is not None:
            _identifier(guard_message_id)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # A title/overview job may finish after the user cleared this chat.
            # Only commit while the material it summarized still exists here.
            if guard_message_id is not None and not connection.execute(
                "SELECT 1 FROM messages WHERE id = ? AND conversation_id = ?",
                (guard_message_id, conversation_id)).fetchone():
                return
            if summary_through_id is not None and not connection.execute(
                "SELECT 1 FROM messages WHERE id = ? AND conversation_id = ?",
                (summary_through_id, conversation_id)).fetchone():
                raise StoreError("会话摘要对应的消息不属于该会话。")
            if title is not None:
                connection.execute("""UPDATE conversations SET title = ?, title_generated = 1
                    WHERE id = ? AND title_manual = 0 AND title_generated = 0""",
                    (" ".join(title.split())[:100], conversation_id))
            if summary is not None:
                connection.execute("""UPDATE conversations SET summary = ?, summary_through_id = ?
                    WHERE id = ?""", (summary, summary_through_id, conversation_id))

    def set_message_status(self, conversation_id: str, message_id: str, status: str, *,
                           image_error_code=None, agent_error_code=None, execution=None) -> None:
        """Keep failed attempts visible while excluding them from later context."""
        _identifier(conversation_id)
        _identifier(message_id)
        if status not in {"pending", "failed", "complete", "cancelled", "interrupted"}:
            raise StoreError("消息请求状态无效。")
        if image_error_code is not None and (status != "failed" or image_error_code not in IMAGE_ERRORS):
            raise StoreError("图片错误状态无效。")
        if agent_error_code is not None and (status not in {"failed", "cancelled", "interrupted"}
                                            or not isinstance(agent_error_code, str)
                                            or agent_error_code not in AGENT_ERRORS):
            raise StoreError("任务错误状态无效。")
        if execution is not None:
            execution = normalize_execution(execution)
        with self._connection() as connection:
            # Stop persistence and the finishing worker can update this row at
            # once. Lock before reading so neither overwrites newer metadata.
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT metadata FROM messages WHERE id = ? AND conversation_id = ?",
                                     (message_id, conversation_id)).fetchone()
            if row is None:
                raise StoreError("指定消息不存在，无法更新请求状态。")
            try:
                metadata = json.loads(row["metadata"])
                metadata["request_status"] = status
                if image_error_code is not None:
                    metadata["image_error_code"] = image_error_code
                elif status != "failed":
                    metadata.pop("image_error_code", None)
                if agent_error_code is not None:
                    metadata["agent_error_code"] = agent_error_code
                elif status in {"pending", "complete"}:
                    metadata.pop("agent_error_code", None)
                if execution is not None:
                    metadata["execution"] = merge_execution(metadata.get("execution"), execution)
                encoded = _metadata(metadata)
            except (TypeError, ValueError):
                raise StoreError("消息附加信息损坏，无法更新请求状态。") from None
            connection.execute("UPDATE messages SET metadata = ? WHERE id = ? AND conversation_id = ?",
                               (encoded, message_id, conversation_id))

    def update_execution(self, conversation_id: str, message_id: str, execution) -> None:
        """Persist public progress atomically, preserving a newer terminal state."""
        _identifier(conversation_id)
        _identifier(message_id)
        execution = normalize_execution(execution)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT metadata FROM messages WHERE id = ? AND conversation_id = ?",
                                     (message_id, conversation_id)).fetchone()
            if row is None:
                return  # A user may clear/delete the session while a task ends.
            metadata = json.loads(row["metadata"])
            metadata["execution"] = merge_execution(metadata.get("execution"), execution)
            connection.execute("UPDATE messages SET metadata = ? WHERE id = ? AND conversation_id = ?",
                               (_metadata(metadata), message_id, conversation_id))

    def reserve_agent_execution(self, conversation_id: str, message_id: str) -> None:
        """Reserve side effects once, including after crashes or chat retries.

        The marker follows the original user message and is deleted with it;
        tool failures never cause an implicit replay of already issued actions.
        """
        _identifier(conversation_id)
        _identifier(message_id)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT metadata FROM messages WHERE id = ? AND conversation_id = ? AND role = 'user'",
                                     (message_id, conversation_id)).fetchone()
            if row is None:
                raise StoreError("任务对应的用户消息不存在，本轮未启动任务助手。")
            metadata = json.loads(row["metadata"])
            if metadata.get("agent_execution_started"):
                raise StoreError("这条消息已经启动过任务助手；为避免重复操作，请先检查结果，再发送新的任务消息。")
            metadata["agent_execution_started"] = True
            connection.execute("UPDATE messages SET metadata = ? WHERE id = ? AND conversation_id = ?",
                               (_metadata(metadata), message_id, conversation_id))

    def recover_pending_message(self, conversation_id: str, message_id: str) -> dict:
        """Recover an orphaned pending turn without overwriting a newer state.

        A history worker may hold a pending snapshot while a request commits.
        Re-read and compare inside the write transaction; return the current
        row so the caller also discards its obsolete pending metadata.
        """
        message, _reply = self.reconcile_request(conversation_id, message_id)
        return message

    def reconcile_request(self, conversation_id: str, message_id: str) -> tuple[dict, dict | None]:
        """Reconcile an old request and its saved reply in the same transaction.

        Pre-atomic versions could commit the assistant reply before completing
        the user turn. An existing ordinary reply is authoritative; recovering
        that turn must not require another completion or replay old speech.
        """
        _identifier(conversation_id)
        _identifier(message_id)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            message = _decoded(connection.execute("SELECT * FROM messages WHERE id = ? AND conversation_id = ?",
                                                  (message_id, conversation_id)).fetchone())
            if message is None:
                raise StoreError("指定消息不存在，无法恢复请求状态。")
            reply = None
            if message["role"] == "user":
                reply = _decoded(connection.execute("""SELECT * FROM messages
                    WHERE conversation_id = ? AND role = 'assistant' AND source = 'assistant'
                    AND json_extract(metadata, '$.reply_to') = ? LIMIT 1""",
                    (conversation_id, message_id)).fetchone())
            old_status = message["metadata"].get("request_status")
            status = ("complete" if reply is not None else "interrupted"
                      if message["role"] == "user" and old_status == "pending" else old_status)
            execution = message["metadata"].get("execution")
            trace_interrupted = (status == "interrupted" and isinstance(execution, dict)
                                 and execution.get("state") == "running")
            if trace_interrupted:
                message["metadata"]["execution"] = interrupted_execution(execution)
            if status != old_status or trace_interrupted:
                message["metadata"]["request_status"] = status
                connection.execute("UPDATE messages SET metadata = ? WHERE id = ? AND conversation_id = ?",
                                   (_metadata(message["metadata"]), message_id, conversation_id))
            return message, reply

    def close(self) -> None:
        """No connection is shared or kept open; in-flight workers own theirs."""
