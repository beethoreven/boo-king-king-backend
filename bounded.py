"""行程內快取的大小上限。

快取的鍵只要有一部分是請求帶來的（日期、email、token），數量就由外面決定。有效期限管
的是「資料多舊」，管不到「有幾筆」：過期的那一筆要等下一次剛好查到同一個鍵才會被蓋掉。
所以每一份這種快取放東西之前，都先呼叫 make_room。
"""

from __future__ import annotations

from typing import Callable


def make_room(entries: dict, limit: int, expired: Callable[[object], bool]) -> None:
    """entries 已經滿了就清出空間：先丟掉過期的，還是滿就整份清空。

    整份清空的代價只是接下來幾次重查，換到的是不必記每一筆的使用順序。平常數量離上限
    很遠，這裡第一行就回去了。

    ★ 呼叫端要拿著保護 entries 的那把鎖。
    """
    if len(entries) < limit:
        return
    for key in [k for k, v in entries.items() if expired(v)]:
        del entries[key]
    if len(entries) >= limit:
        entries.clear()
