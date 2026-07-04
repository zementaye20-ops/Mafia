"""
db.py — SQLite persistence layer.

Responsibilities:
1. Leaderboard  — long-term stats per (chat_id, user_id), including win
   streaks, role-specific stats, and spectator list.
2. Game snapshots — crash recovery.
3. Spectator registry — who is /watching each chat.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

DB_PATH = Path(__file__).parent / "mafia_bot.db"

_local = threading.local()


def _conn() -> sqlite3.Connection:
    if not hasattr(_local, "conn") or _local.conn is None:
        _local.conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        _local.conn.row_factory = sqlite3.Row
        _local.conn.execute("PRAGMA journal_mode=WAL")
        _local.conn.execute("PRAGMA foreign_keys=ON")
    return _local.conn


def init_db() -> None:
    """Create/migrate tables. Safe to call on every startup."""
    c = _conn()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS leaderboard (
            chat_id             INTEGER NOT NULL,
            user_id             INTEGER NOT NULL,
            username            TEXT    NOT NULL,
            games_played        INTEGER NOT NULL DEFAULT 0,
            wins_mafia          INTEGER NOT NULL DEFAULT 0,
            losses_mafia        INTEGER NOT NULL DEFAULT 0,
            wins_civilian       INTEGER NOT NULL DEFAULT 0,
            losses_civilian     INTEGER NOT NULL DEFAULT 0,
            correct_votes       INTEGER NOT NULL DEFAULT 0,
            doctor_saves        INTEGER NOT NULL DEFAULT 0,
            detective_hits      INTEGER NOT NULL DEFAULT 0,
            vigilante_kills     INTEGER NOT NULL DEFAULT 0,
            current_win_streak  INTEGER NOT NULL DEFAULT 0,
            best_win_streak     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (chat_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS game_snapshots (
            chat_id    INTEGER PRIMARY KEY,
            state_json TEXT    NOT NULL,
            updated_at REAL    NOT NULL DEFAULT (unixepoch('now','subsec'))
        );

        CREATE TABLE IF NOT EXISTS spectators (
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            PRIMARY KEY (chat_id, user_id)
        );
        """
    )
    # Non-destructive column migrations for existing DBs
    for col, defn in [
        ("vigilante_kills",    "INTEGER NOT NULL DEFAULT 0"),
        ("current_win_streak", "INTEGER NOT NULL DEFAULT 0"),
        ("best_win_streak",    "INTEGER NOT NULL DEFAULT 0"),
    ]:
        try:
            c.execute(f"ALTER TABLE leaderboard ADD COLUMN {col} {defn}")
        except sqlite3.OperationalError:
            pass  # column already exists
    c.commit()


# ──────────────────────────────────────────────────────────────
# Leaderboard
# ──────────────────────────────────────────────────────────────

def upsert_player(chat_id: int, user_id: int, username: str) -> None:
    _conn().execute(
        """
        INSERT INTO leaderboard (chat_id, user_id, username)
        VALUES (?, ?, ?)
        ON CONFLICT(chat_id, user_id) DO UPDATE SET username=excluded.username
        """,
        (chat_id, user_id, username),
    )
    _conn().commit()


def record_game_result(
    chat_id: int,
    user_id: int,
    username: str,
    *,
    won: bool,
    is_mafia: bool,
    correct_votes: int = 0,
    doctor_saves: int = 0,
    detective_hits: int = 0,
    vigilante_kills: int = 0,
) -> None:
    upsert_player(chat_id, user_id, username)
    win_col, loss_col = ("wins_mafia", "losses_mafia") if is_mafia else ("wins_civilian", "losses_civilian")
    win_delta  = 1 if won else 0
    loss_delta = 0 if won else 1

    # Streak update: if won, increment current; if lost, reset to 0
    # We read first so we can compute best_win_streak
    cur = _conn().execute(
        "SELECT current_win_streak, best_win_streak FROM leaderboard WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    )
    row = cur.fetchone()
    cur_streak  = (row["current_win_streak"] if row else 0)
    best_streak = (row["best_win_streak"]    if row else 0)

    if won:
        cur_streak += 1
        best_streak = max(best_streak, cur_streak)
    else:
        cur_streak = 0

    _conn().execute(
        f"""
        UPDATE leaderboard
        SET games_played        = games_played        + 1,
            {win_col}           = {win_col}           + ?,
            {loss_col}          = {loss_col}          + ?,
            correct_votes       = correct_votes       + ?,
            doctor_saves        = doctor_saves        + ?,
            detective_hits      = detective_hits      + ?,
            vigilante_kills     = vigilante_kills     + ?,
            current_win_streak  = ?,
            best_win_streak     = ?
        WHERE chat_id = ? AND user_id = ?
        """,
        (win_delta, loss_delta, correct_votes, doctor_saves,
         detective_hits, vigilante_kills, cur_streak, best_streak,
         chat_id, user_id),
    )
    _conn().commit()


def get_leaderboard(chat_id: int, filter_role: str | None = None, limit: int = 15) -> list[sqlite3.Row]:
    """
    Return leaderboard rows.
    filter_role: 'mafia' | 'doctor' | 'detective' | 'vigilante' | None (overall)
    """
    if filter_role == "mafia":
        order = "wins_mafia DESC, games_played DESC"
        extra = ", wins_mafia, losses_mafia"
    elif filter_role == "doctor":
        order = "doctor_saves DESC, games_played DESC"
        extra = ", doctor_saves"
    elif filter_role == "detective":
        order = "detective_hits DESC, games_played DESC"
        extra = ", detective_hits"
    elif filter_role == "vigilante":
        order = "vigilante_kills DESC, games_played DESC"
        extra = ", vigilante_kills"
    else:
        order = "total_wins DESC, best_win_streak DESC"
        extra = ""

    cur = _conn().execute(
        f"""
        SELECT username,
               games_played,
               wins_mafia + wins_civilian AS total_wins,
               wins_mafia,    losses_mafia,
               wins_civilian, losses_civilian,
               correct_votes, doctor_saves, detective_hits, vigilante_kills,
               current_win_streak, best_win_streak
               {extra}
        FROM leaderboard
        WHERE chat_id = ?
        ORDER BY {order}
        LIMIT ?
        """,
        (chat_id, limit),
    )
    return cur.fetchall()


# ──────────────────────────────────────────────────────────────
# Game snapshots
# ──────────────────────────────────────────────────────────────

def save_game_snapshot(chat_id: int, state: dict[str, Any]) -> None:
    _conn().execute(
        """
        INSERT INTO game_snapshots (chat_id, state_json, updated_at)
        VALUES (?, ?, unixepoch('now','subsec'))
        ON CONFLICT(chat_id) DO UPDATE
            SET state_json = excluded.state_json,
                updated_at = excluded.updated_at
        """,
        (chat_id, json.dumps(state)),
    )
    _conn().commit()


def load_game_snapshot(chat_id: int) -> dict[str, Any] | None:
    cur = _conn().execute(
        "SELECT state_json FROM game_snapshots WHERE chat_id = ?", (chat_id,)
    )
    row = cur.fetchone()
    return json.loads(row["state_json"]) if row else None


def delete_game_snapshot(chat_id: int) -> None:
    _conn().execute("DELETE FROM game_snapshots WHERE chat_id = ?", (chat_id,))
    _conn().commit()


def list_active_snapshots() -> list[int]:
    cur = _conn().execute("SELECT chat_id FROM game_snapshots")
    return [r["chat_id"] for r in cur.fetchall()]


# ──────────────────────────────────────────────────────────────
# Spectators
# ──────────────────────────────────────────────────────────────

def add_spectator(chat_id: int, user_id: int, username: str) -> None:
    _conn().execute(
        """
        INSERT INTO spectators (chat_id, user_id, username)
        VALUES (?, ?, ?)
        ON CONFLICT(chat_id, user_id) DO UPDATE SET username=excluded.username
        """,
        (chat_id, user_id, username),
    )
    _conn().commit()


def remove_spectator(chat_id: int, user_id: int) -> None:
    _conn().execute(
        "DELETE FROM spectators WHERE chat_id=? AND user_id=?", (chat_id, user_id)
    )
    _conn().commit()


def get_spectators(chat_id: int) -> list[sqlite3.Row]:
    cur = _conn().execute(
        "SELECT user_id, username FROM spectators WHERE chat_id=?", (chat_id,)
    )
    return cur.fetchall()


def clear_spectators(chat_id: int) -> None:
    _conn().execute("DELETE FROM spectators WHERE chat_id=?", (chat_id,))
    _conn().commit()
