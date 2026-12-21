"""Durable session snapshots and atomic turn commits."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


class SessionConflict(RuntimeError):
    """表示另一个请求已经更新会话，当前快照不能再提交。"""
    pass


def encode(value):
    """生成紧凑的 JSON 字符串，保留中文并拒绝非标准数值。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@dataclass
class Snapshot:
    """装载当前会话的版本、待办副本和用于组装上下文的历史。"""
    revision: int
    todos: list[dict]
    turns: list[tuple[int, str | None, str]]


class Store:
    """在 SQLite 中保存各用户会话、待办和对话记录。"""
    def __init__(self, path):
        """接收数据库路径，按需创建会话和轮次表。"""
        self.path = Path(path)
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    owner TEXT NOT NULL, id TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0, todos TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (owner, id)
                );
                CREATE TABLE IF NOT EXISTS turns (
                    owner TEXT NOT NULL, session_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    messages TEXT NOT NULL, excerpt TEXT NOT NULL, trace TEXT NOT NULL,
                    PRIMARY KEY (owner, session_id, revision),
                    FOREIGN KEY (owner, session_id) REFERENCES sessions(owner, id)
                );
            """)

    def connect(self):
        """创建带外键校验的 SQLite 连接，供短事务使用。"""
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def create(self, owner):
        """为指定用户创建独立会话并返回会话 ID。"""
        session_id = uuid4().hex
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO sessions(owner, id) VALUES (?, ?)", (owner, session_id))
        return session_id

    def list(self, owner):
        """返回指定用户的会话 ID 和各会话的已保存轮数。"""
        with closing(self.connect()) as db:
            return db.execute(
                "SELECT id, revision FROM sessions WHERE owner = ? ORDER BY rowid DESC", (owner,)
            ).fetchall()

    def snapshot(self, owner, session_id):
        """在同一个读事务里读取该会话的版本、待办和近期历史。"""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            session = db.execute(
                "SELECT revision, todos FROM sessions WHERE owner = ? AND id = ?",
                (owner, session_id),
            ).fetchone()
            if session is None:
                raise ValueError("找不到此用户的会话")
            revision, todos = session
            turns = db.execute(
                """
                SELECT revision, CASE WHEN revision > ? THEN messages END, excerpt
                FROM turns WHERE owner = ? AND session_id = ?
                ORDER BY revision DESC LIMIT 120
                """,
                (revision - 4, owner, session_id),
            ).fetchall()
        return Snapshot(revision, json.loads(todos), turns)

    def commit(self, owner, session_id, snapshot, messages, excerpt, trace):
        """仅在会话版本未变时保存对话和工具轨迹。"""
        with closing(self.connect()) as db, db:
            result = db.execute(
                """
                UPDATE sessions SET revision = revision + 1
                WHERE owner = ? AND id = ? AND revision = ?
                """,
                (owner, session_id, snapshot.revision),
            )
            # 版本不一致说明其他请求先提交了，退出时事务会回滚。
            if result.rowcount != 1:
                raise SessionConflict("会话已有其他消息提交，请查看后重新发送")
            db.execute(
                "INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?)",
                (owner, session_id, snapshot.revision + 1, encode(messages), excerpt, encode(trace)),
            )

    def history(self, owner, session_id):
        """按轮次顺序读取一个会话的完整消息和工具轨迹。"""
        with closing(self.connect()) as db:
            if db.execute(
                "SELECT 1 FROM sessions WHERE owner = ? AND id = ?", (owner, session_id)
            ).fetchone() is None:
                raise ValueError("找不到此用户的会话")
            rows = db.execute(
                """
                SELECT revision, messages, trace FROM turns WHERE owner = ? AND session_id = ?
                ORDER BY revision
                """,
                (owner, session_id),
            )
            return [
                {"turn": revision, "messages": json.loads(messages), "trace": json.loads(trace)}
                for revision, messages, trace in rows
            ]

