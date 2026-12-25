"""目前放在前端站上的公開內容：每一個檔案的名字，與它是哪一版。

給 publish.py 比對用：「該公開的」（db/intro.public_objects）跟這張表的差別，就是還沒補
上去的東西。一列代表「確定已經放上去了」，放成功之後才寫。
"""

from __future__ import annotations


def fingerprints(cur) -> dict[str, str]:
    cur.execute("SELECT name, fingerprint FROM published_object")
    return dict(cur.fetchall())


def mark(cur, name: str, fingerprint: str) -> None:
    cur.execute(
        "INSERT INTO published_object (name, fingerprint) VALUES (%s, %s) "
        "ON CONFLICT (name) DO UPDATE SET fingerprint = EXCLUDED.fingerprint",
        (name, fingerprint),
    )


def forget(cur, name: str) -> None:
    cur.execute("DELETE FROM published_object WHERE name = %s", (name,))


def forget_all(cur) -> None:
    """前端站上的東西不見了（例如換了一個新的站）：當作全部都還沒放。"""
    cur.execute("DELETE FROM published_object")
