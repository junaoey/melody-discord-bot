import sqlite3
from typing import Tuple


class ShopDatabase:
    def __init__(self, db_path: str = "shop.db") -> None:
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    balance REAL NOT NULL DEFAULT 0.0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    product_id TEXT NOT NULL,
                    price REAL NOT NULL,
                    gift_link TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()

    def get_balance(self, user_id: int) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT balance FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            return float(row[0]) if row else 0.0

    def add_balance(self, user_id: int, amount: float) -> float:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, balance) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET balance = balance + excluded.balance
                """,
                (user_id, amount),
            )
            conn.commit()
            return self.get_balance(user_id)

    def deduct_balance(self, user_id: int, amount: float) -> Tuple[bool, float]:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE users SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
                (amount, user_id, amount),
            )
            conn.commit()
            new_bal = self.get_balance(user_id)
            return (cur.rowcount > 0), new_bal

    def log_order(self, user_id: int, product_id: str, price: float, gift_link: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO orders (user_id, product_id, price, gift_link) VALUES (?, ?, ?, ?)",
                (user_id, product_id, price, gift_link),
            )
            conn.commit()
