"""Слой работы с базой данных SQLite.

Используется стандартный модуль sqlite3 (без внешних зависимостей).
Все запросы выполняются в отдельном потоке через asyncio.to_thread,
чтобы не блокировать event loop бота.
"""

import asyncio
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

DB_PATH = Path(__file__).resolve().parent / "finance.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY,
    username   TEXT,
    first_name TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    type       TEXT NOT NULL CHECK (type IN ('expense', 'income')),
    amount     REAL NOT NULL,
    category   TEXT NOT NULL,
    comment    TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_operations_user_time
    ON operations (user_id, created_at);

CREATE TABLE IF NOT EXISTS categories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    type       TEXT NOT NULL CHECK (type IN ('expense', 'income')),
    name       TEXT NOT NULL,
    emoji      TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (user_id, type, name)
);

CREATE INDEX IF NOT EXISTS idx_categories_user
    ON categories (user_id, type);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id INTEGER NOT NULL,
    key     TEXT NOT NULL,
    value   TEXT,
    PRIMARY KEY (user_id, key)
);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    """Создаёт таблицы, если их ещё нет. Вызывается один раз при старте бота."""
    with _connect() as conn:
        conn.executescript(_SCHEMA)


def now_iso() -> str:
    """Текущее локальное время в формате БД (ГГГГ-ММ-ДД ЧЧ:ММ:СС)."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


async def fetchall(query: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
    def _execute() -> list[sqlite3.Row]:
        with _connect() as conn:
            return conn.execute(query, params).fetchall()
    return await asyncio.to_thread(_execute)


async def fetchone(query: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
    def _execute() -> sqlite3.Row | None:
        with _connect() as conn:
            return conn.execute(query, params).fetchone()
    return await asyncio.to_thread(_execute)


async def execute(query: str, params: Sequence[Any] = ()) -> int:
    """Выполняет запрос на изменение данных, возвращает lastrowid."""
    def _execute() -> int:
        with _connect() as conn:
            cur = conn.execute(query, params)
            conn.commit()
            return cur.lastrowid
    return await asyncio.to_thread(_execute)


# ---------------------------------------------------------------------------
# Репозиторий: пользователи и операции
# ---------------------------------------------------------------------------

async def upsert_user(user_id: int, username: str | None, first_name: str | None) -> None:
    """Добавляет пользователя или обновляет его имя/ник при повторном обращении."""
    await execute(
        """
        INSERT INTO users (user_id, username, first_name, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username   = excluded.username,
            first_name = excluded.first_name
        """,
        (user_id, username, first_name, now_iso()),
    )


async def add_operation(
    user_id: int,
    op_type: str,
    amount: float,
    category: str,
    comment: str | None = None,
    created_at: datetime | None = None,
) -> int:
    """Сохраняет операцию (expense/income), возвращает её id.

    Если created_at не задан, используется текущее время. Позволяет
    добавлять операции за прошедшие дни.
    """
    ts = created_at.strftime("%Y-%m-%d %H:%M:%S") if created_at else now_iso()
    return await execute(
        """
        INSERT INTO operations (user_id, type, amount, category, comment, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (user_id, op_type, amount, category, comment, ts),
    )


async def get_operation(user_id: int, op_id: int) -> sqlite3.Row | None:
    return await fetchone(
        "SELECT * FROM operations WHERE id = ? AND user_id = ?",
        (op_id, user_id),
    )


async def delete_operation(user_id: int, op_id: int) -> bool:
    """Удаляет операцию, если она принадлежит пользователю. Возвращает успех."""
    def _delete() -> bool:
        with _connect() as conn:
            cur = conn.execute(
                "DELETE FROM operations WHERE id = ? AND user_id = ?",
                (op_id, user_id),
            )
            conn.commit()
            return cur.rowcount > 0
    return await asyncio.to_thread(_delete)


async def get_operations(
    user_id: int,
    start: str | None = None,
    end: str | None = None,
    op_type: str | None = None,
    category: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> list[sqlite3.Row]:
    """Операции пользователя за период (start <= created_at < end), новые сверху."""
    query = "SELECT * FROM operations WHERE user_id = ?"
    params: list[Any] = [user_id]
    if start is not None:
        query += " AND created_at >= ?"
        params.append(start)
    if end is not None:
        query += " AND created_at < ?"
        params.append(end)
    if op_type is not None:
        query += " AND type = ?"
        params.append(op_type)
    if category is not None:
        query += " AND category = ?"
        params.append(category)
    query += " ORDER BY created_at DESC, id DESC"
    if limit is not None:
        query += f" LIMIT {int(limit)}"
    if offset is not None:
        query += f" OFFSET {int(offset)}"
    return await fetchall(query, params)


async def get_totals(
    user_id: int,
    start: str | None = None,
    end: str | None = None,
) -> list[sqlite3.Row]:
    """Суммы и количество операций по типам (expense/income) за период."""
    query = """
        SELECT type, SUM(amount) AS total, COUNT(*) AS cnt
        FROM operations
        WHERE user_id = ?
    """
    params: list[Any] = [user_id]
    if start is not None:
        query += " AND created_at >= ?"
        params.append(start)
    if end is not None:
        query += " AND created_at < ?"
        params.append(end)
    query += " GROUP BY type"
    return await fetchall(query, params)


async def get_category_totals(
    user_id: int,
    start: str | None = None,
    end: str | None = None,
    op_type: str = "expense",
) -> list[sqlite3.Row]:
    """Суммы по категориям за период, отсортированы по убыванию суммы."""
    query = """
        SELECT category, SUM(amount) AS total, COUNT(*) AS cnt
        FROM operations
        WHERE user_id = ? AND type = ?
    """
    params: list[Any] = [user_id, op_type]
    if start is not None:
        query += " AND created_at >= ?"
        params.append(start)
    if end is not None:
        query += " AND created_at < ?"
        params.append(end)
    query += " GROUP BY category ORDER BY total DESC"
    return await fetchall(query, params)


async def get_categories(user_id: int) -> list[sqlite3.Row]:
    """Все категории пользователя (по типам) с количеством и суммой операций.

    Используется Mini App для выбора «существующих» категорий и фильтров.
    """
    return await fetchall(
        """
        SELECT type, category, COUNT(*) AS cnt, SUM(amount) AS total,
               MAX(created_at) AS last_used
        FROM operations
        WHERE user_id = ?
        GROUP BY type, category
        ORDER BY cnt DESC, category ASC
        """,
        (user_id,),
    )


# ---------------------------------------------------------------------------
# Репозиторий: настраиваемые категории
# ---------------------------------------------------------------------------

async def list_categories(user_id: int) -> list[sqlite3.Row]:
    """Список сохранённых категорий пользователя (расходы и доходы)."""
    return await fetchall(
        "SELECT * FROM categories WHERE user_id = ? ORDER BY type, name",
        (user_id,),
    )


async def get_category(
    user_id: int, cat_type: str, name: str
) -> sqlite3.Row | None:
    return await fetchone(
        "SELECT * FROM categories WHERE user_id = ? AND type = ? AND name = ?",
        (user_id, cat_type, name),
    )


async def get_category_by_id(user_id: int, cat_id: int) -> sqlite3.Row | None:
    return await fetchone(
        "SELECT * FROM categories WHERE user_id = ? AND id = ?",
        (user_id, cat_id),
    )


async def upsert_category(
    user_id: int,
    cat_type: str,
    name: str,
    emoji: str | None = None,
    update_emoji: bool = False,
) -> None:
    """Добавляет категорию.

    По умолчанию существующая категория не меняется (update_emoji=False),
    чтобы при сохранении операций не затирать выбранный пользователем эмодзи.
    """
    if update_emoji:
        query = """
            INSERT INTO categories (user_id, type, name, emoji, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, type, name) DO UPDATE SET emoji = excluded.emoji
        """
    else:
        query = """
            INSERT INTO categories (user_id, type, name, emoji, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, type, name) DO NOTHING
        """
    await execute(query, (user_id, cat_type, name, emoji, now_iso()))


async def rename_category(
    user_id: int,
    cat_type: str,
    old_name: str,
    new_name: str,
    emoji: str | None = None,
) -> int:
    """Переименовывает категорию и все её операции.

    Возвращает количество операций, у которых изменилась категория.
    """
    def _run() -> int:
        with _connect() as conn:
            existing = conn.execute(
                "SELECT emoji FROM categories WHERE user_id = ? AND type = ? AND name = ?",
                (user_id, cat_type, old_name),
            ).fetchone()
            final_emoji = emoji if emoji is not None else (
                existing["emoji"] if existing else None
            )
            cur = conn.execute(
                """
                UPDATE operations SET category = ?
                WHERE user_id = ? AND type = ? AND category = ?
                """,
                (new_name, user_id, cat_type, old_name),
            )
            moved = cur.rowcount
            conn.execute(
                "DELETE FROM categories WHERE user_id = ? AND type = ? AND name = ?",
                (user_id, cat_type, old_name),
            )
            conn.execute(
                """
                INSERT INTO categories (user_id, type, name, emoji, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, type, name) DO UPDATE SET
                    emoji = COALESCE(excluded.emoji, categories.emoji)
                """,
                (user_id, cat_type, new_name, final_emoji, now_iso()),
            )
            conn.commit()
            return moved

    return await asyncio.to_thread(_run)


async def delete_category(
    user_id: int,
    cat_type: str,
    name: str,
    fallback: str = "прочее",
    fallback_emoji: str = "📦",
) -> tuple[bool, int]:
    """Удаляет категорию, перенося её операции в fallback-категорию.

    Возвращает (найдена ли категория, сколько операций перенесено).
    """
    def _run() -> tuple[bool, int]:
        with _connect() as conn:
            row = conn.execute(
                "SELECT id FROM categories WHERE user_id = ? AND type = ? AND name = ?",
                (user_id, cat_type, name),
            ).fetchone()
            if not row:
                return False, 0
            moved = 0
            if name != fallback:
                cur = conn.execute(
                    """
                    UPDATE operations SET category = ?
                    WHERE user_id = ? AND type = ? AND category = ?
                    """,
                    (fallback, user_id, cat_type, name),
                )
                moved = cur.rowcount
                if moved:
                    conn.execute(
                        """
                        INSERT INTO categories (user_id, type, name, emoji, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(user_id, type, name) DO NOTHING
                        """,
                        (user_id, cat_type, fallback, fallback_emoji, now_iso()),
                    )
            conn.execute(
                "DELETE FROM categories WHERE user_id = ? AND type = ? AND name = ?",
                (user_id, cat_type, name),
            )
            conn.commit()
            return True, moved

    return await asyncio.to_thread(_run)


async def get_setting(user_id: int, key: str) -> str | None:
    row = await fetchone(
        "SELECT value FROM user_settings WHERE user_id = ? AND key = ?",
        (user_id, key),
    )
    return row["value"] if row else None


async def set_setting(user_id: int, key: str, value: str) -> None:
    await execute(
        """
        INSERT INTO user_settings (user_id, key, value)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value
        """,
        (user_id, key, value),
    )