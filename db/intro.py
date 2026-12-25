"""劇本簡介頁（/mmg/<id>）的資料：讀、寫、驗證。

## 這一頁是公開的

不用登入就看得到，網址可以貼到 LINE 群組或社群。內容分兩種：

  店家編輯的   封面圖、劇本簡介、角色（名稱＋介紹＋圖片，最多 12 個）、
               老闆的話、類型標籤（最多 8 個）
  自動帶入的   名稱、時長、人數、售價（平日／假日）、訂金、額外註記
               ——都是劇本本來就有的欄位，沒有值就不回（前端就不顯示）

★ 訂金只有「這家店有收訂金」（functions.deposit = on）時才回。不收訂金的店，
  簡介頁上不該出現一個「訂金 NT$ 0」。

★ **只有下架（inactive）的劇本不公開**（404）；上架與「尚未上架」都看得到。
  尚未上架的戲要先拿簡介頁去打廣告，所以一定要打得開。
  跟玩家的劇本清單不同：清單只列上架中、還沒過預約截止的；簡介頁不看
  上架時間，也不看預約截止（end_booking 只代表「不再接預約」，見 db/listing.py）。

## 訪客看到的不是從這裡讀的

公開的內容在店家存檔時推一份到前端站，瀏覽由那邊直接回（見 publish.py）。這裡只管資料：
讀寫驗證，以及列出「現在該公開哪些檔案」（public_objects）。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass

from db import functions

log = logging.getLogger(__name__)

# 字數上限。超過就擋下來並說清楚上限是多少，不要默默截斷——截斷的話，
# 店家貼了一大段、存檔成功，簡介頁卻少了後半段，他不會知道為什麼。
SYNOPSIS_MAX = 3000
OWNER_NOTE_MAX = 3000
# 角色：劇本是 4~10 人，留一點餘裕給 NPC。
CHARACTERS_MAX = 12
CHARACTER_NAME_MAX = 30
CHARACTER_DESCRIPTION_MAX = 1000
TAGS_MAX = 8
TAG_MAX_CHARS = 12

# 簡介頁公開的條件（見檔案開頭）：只有下架的不公開。
PUBLIC_SQL = "(status <> 'inactive')"

_FIELDS = (
    "id, name, period, players, price, price_holiday, booking_cost, booking_cost_holiday, "
    "extra_note, intro_synopsis, intro_owner_note, intro_tags, cover_version, "
    "cover_image IS NOT NULL"
)


class IntroError(ValueError):
    """店家送來的內容不合規定。訊息直接給店家看。"""


def _cover_path(mmg_id: int, version: int, *, public: bool) -> str:
    """封面的網址路徑。公開的在前端站上（檔名帶版本號，換圖就是新網址，可以放心快取）；
    管理員預覽用的在這個後端，要帶登入憑證，下架的也看得到。"""
    if public:
        return f"/img/{mmg_id}/cover-{version}.webp"
    return f"/api/admin/mmg/{mmg_id}/cover/{version}.webp"


def _character_path(mmg_id: int, character_id: int, version: int, *, public: bool) -> str:
    if public:
        return f"/img/{mmg_id}/character-{character_id}-{version}.webp"
    return f"/api/admin/mmg/{mmg_id}/characters/{character_id}/{version}.webp"


def _payload(cur, row, *, public: bool) -> dict:
    (mid, name, period, players, price, price_holiday, cost, cost_holiday,
     extra_note, synopsis, owner_note, tags, cover_version, has_cover) = row
    deposit = functions.deposit_required(cur)
    out = {
        "id": mid,
        "name": name,
        # NUMERIC → float，JSON 序列化不了 Decimal。
        "period": float(period) if period is not None else None,
        "players": players,
        "price": price,
        "price_holiday": price_holiday,
        "booking_cost": cost if deposit else None,
        "booking_cost_holiday": cost_holiday if deposit else None,
        "extra_note": extra_note,
        "synopsis": synopsis,
        "characters": _characters(cur, mid, public=public),
        "owner_note": owner_note,
        "tags": list(tags or []),
        "cover_path": _cover_path(mid, cover_version, public=public) if has_cover else None,
    }
    return out


def _characters(cur, mmg_id: int, *, public: bool) -> list[dict]:
    """這一齣的角色，照順序。圖片只給網址（同封面）。"""
    cur.execute(
        "SELECT id, name, description, image IS NOT NULL, image_version FROM mmg_character "
        "WHERE mmg_id = %s ORDER BY position, id",
        (mmg_id,),
    )
    return [
        {
            "id": cid,
            "name": name,
            "description": description,
            "image_path": _character_path(mmg_id, cid, version, public=public) if has_image else None,
        }
        for cid, name, description, has_image, version in cur.fetchall()
    ]


@dataclass(frozen=True)
class PublicObject:
    """前端站上該有的一個檔案。body 是 None 的是圖片，要用的時候才讀（image_bytes）。"""

    fingerprint: str                # 內容變了它就變
    body: bytes | None = None
    mmg_id: int = 0
    character_id: int | None = None
    version: int = 0


def public_objects(cur) -> dict[str, PublicObject]:
    """這家店現在該公開的全部檔案：{前端站上的路徑（沒有開頭的 /）: 內容}。

    每一齣沒下架的劇本一份內容（intro/<編號>.json），加上它的封面與角色圖。
    """
    cur.execute(f"SELECT {_FIELDS} FROM mmg WHERE {PUBLIC_SQL} ORDER BY id")
    out: dict[str, PublicObject] = {}
    for row in cur.fetchall():
        payload = _payload(cur, row, public=True)
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        out[f"intro/{payload['id']}.json"] = PublicObject(
            fingerprint=hashlib.sha256(body).hexdigest(), body=body)
    # 圖片的版本號寫在名字裡，名字在就代表內容是對的。
    cur.execute(
        "SELECT id, NULL, cover_version FROM mmg "
        f"WHERE cover_image IS NOT NULL AND {PUBLIC_SQL} "
        "UNION ALL "
        "SELECT c.mmg_id, c.id, c.image_version FROM mmg_character c "
        "JOIN mmg ON mmg.id = c.mmg_id "
        f"WHERE c.image IS NOT NULL AND {PUBLIC_SQL}"
    )
    for mmg_id, cid, version in cur.fetchall():
        path = (_cover_path(mmg_id, version, public=True) if cid is None
                else _character_path(mmg_id, cid, version, public=True))
        out[path[1:]] = PublicObject("-", mmg_id=mmg_id, character_id=cid, version=version)
    return out


def image_bytes(cur, obj: PublicObject) -> bytes | None:
    """public_objects 列出來的那張圖。讀的這一刻已經被換掉了就回 None。"""
    if obj.character_id is None:
        return get_cover(cur, obj.mmg_id, obj.version)
    return get_character_image(cur, obj.mmg_id, obj.character_id, obj.version)


def get_for_admin(cur, mmg_id: int) -> dict | None:
    """管理員編輯用：下架的也回，另外附上它現在公不公開。"""
    cur.execute(
        f"SELECT {_FIELDS}, {PUBLIC_SQL} FROM mmg WHERE id = %(id)s",
        {"id": mmg_id},
    )
    row = cur.fetchone()
    if row is None:
        return None
    out = _payload(cur, row[:-1], public=False)
    out["public"] = bool(row[-1])
    return out


def _text(data: dict, key: str, limit: int, label: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise IntroError(f"{label}必須是文字")
    # 統一換行符號：Windows 貼上來的 \r\n 存進去，前端顯示時會多一個空行。
    value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(value) > limit:
        raise IntroError(f"{label}最多 {limit} 字（目前 {len(value)} 字）")
    # 空白存成 NULL，讓「沒有」只有一種表示法（同 mmg.url、mmg.extra_note）。
    return value or None


def _tags(data: dict) -> list[str]:
    raw = data.get("tags")
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(t, str) for t in raw):
        raise IntroError("類型標籤必須是文字清單")
    tags: list[str] = []
    for t in raw:
        t = " ".join(t.split())          # 頭尾空白去掉、中間連續空白併成一個
        if not t or t in tags:           # 空的與重複的直接略過，不算錯
            continue
        if len(t) > TAG_MAX_CHARS:
            raise IntroError(f"類型標籤每個最多 {TAG_MAX_CHARS} 字（「{t}」有 {len(t)} 字）")
        tags.append(t)
    if len(tags) > TAGS_MAX:
        raise IntroError(f"類型標籤最多 {TAGS_MAX} 個（目前 {len(tags)} 個）")
    return tags


def update_text(cur, mmg_id: int, data: dict) -> bool:
    """存劇本簡介、角色、老闆的話、類型標籤。劇本不存在回 False。

    全部一起存（整份覆蓋）。編輯頁一次送全部，沒有「只改其中一個」的情境。
    """
    synopsis = _text(data, "synopsis", SYNOPSIS_MAX, "劇本簡介")
    owner_note = _text(data, "owner_note", OWNER_NOTE_MAX, "老闆的話")
    tags = _tags(data)
    characters = _character_list(data)
    cur.execute(
        "UPDATE mmg SET intro_synopsis = %s, intro_owner_note = %s, intro_tags = %s "
        "WHERE id = %s",
        (synopsis, owner_note, tags, mmg_id),
    )
    if cur.rowcount != 1:
        return False
    _save_characters(cur, mmg_id, characters)
    return True


def _character_list(data: dict) -> list[tuple[int | None, str, str | None]]:
    """[(既有角色的 id 或 None, 名稱, 介紹)]，照畫面上的順序。

    ★ 名稱必填：沒有名稱就不能有介紹或圖片。整個空白的條目
      由前端丟掉；送到這裡還沒有名稱的，一律擋下來說是第幾個。
    """
    raw = data.get("characters")
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(c, dict) for c in raw):
        raise IntroError("角色資料格式不對")
    if len(raw) > CHARACTERS_MAX:
        raise IntroError(f"角色最多 {CHARACTERS_MAX} 個（目前 {len(raw)} 個）")
    out = []
    for n, c in enumerate(raw, start=1):
        cid = c.get("id")
        if cid is not None and (not isinstance(cid, int) or isinstance(cid, bool)):
            raise IntroError("角色資料格式不對")
        out.append((cid, *_one_character(c, n)))
    ids = [cid for cid, _n, _d in out if cid is not None]
    if len(ids) != len(set(ids)):
        raise IntroError("角色資料格式不對")
    return out


def _one_character(c: dict, n: int) -> tuple[str, str | None]:
    """(名稱, 介紹)。名稱必填（見 _character_list）。n 是第幾個，放進錯誤訊息。"""
    name = _text(c, "name", CHARACTER_NAME_MAX, f"第 {n} 個角色的名稱")
    if name is None:
        raise IntroError(f"第 {n} 個角色沒有填角色名稱")
    name = " ".join(name.split())          # 名稱是一行字：換行、連續空白併成一個空白
    description = _text(c, "description", CHARACTER_DESCRIPTION_MAX, f"第 {n} 個角色的介紹")
    return name, description


def create_character(cur, mmg_id: int, data: dict, n: int) -> int | None:
    """單獨新增一個角色（排在最後面），回傳 id；劇本不存在回 None。

    給「還沒存過的角色要放圖」用：圖片在選的當下就上傳，而上傳要有角色 id。
    n 是它在編輯畫面上是第幾個，只用在錯誤訊息。
    """
    name, description = _one_character(data, n)
    cur.execute("SELECT 1 FROM mmg WHERE id = %s FOR UPDATE", (mmg_id,))
    if cur.fetchone() is None:
        return None
    cur.execute("SELECT count(*), coalesce(max(position) + 1, 0) FROM mmg_character WHERE mmg_id = %s",
                (mmg_id,))
    count, position = cur.fetchone()
    if count >= CHARACTERS_MAX:
        raise IntroError(f"角色最多 {CHARACTERS_MAX} 個")
    cur.execute(
        "INSERT INTO mmg_character (mmg_id, position, name, description) VALUES (%s, %s, %s, %s) "
        "RETURNING id",
        (mmg_id, position, name, description),
    )
    return cur.fetchone()[0]


def _save_characters(cur, mmg_id: int, characters: list[tuple[int | None, str, str | None]]) -> None:
    """整份覆蓋：清單裡沒有的角色刪掉（圖片一起），有 id 的更新，沒有的新增。"""
    keep = [cid for cid, _n, _d in characters if cid is not None]
    if keep:
        cur.execute("SELECT id FROM mmg_character WHERE mmg_id = %s AND id = ANY(%s)", (mmg_id, keep))
        if len(cur.fetchall()) != len(keep):
            # 別的分頁已經刪掉了這個角色，或 id 是別齣戲的。不要猜，請他重新整理。
            raise IntroError("角色資料已經在別的地方改過了，請重新整理頁面再編輯")
    cur.execute("DELETE FROM mmg_character WHERE mmg_id = %s AND NOT (id = ANY(%s))", (mmg_id, keep))
    for pos, (cid, name, description) in enumerate(characters):
        if cid is None:
            cur.execute(
                "INSERT INTO mmg_character (mmg_id, position, name, description) VALUES (%s, %s, %s, %s)",
                (mmg_id, pos, name, description),
            )
        else:
            cur.execute(
                "UPDATE mmg_character SET position = %s, name = %s, description = %s WHERE id = %s",
                (pos, name, description, cid),
            )


def set_cover(cur, mmg_id: int, webp: bytes | None) -> int | None:
    """換封面（webp=None 就是刪掉）。回傳新的版本號；劇本不存在回 None。

    ★ 刪掉也要加版本號：前端拿到的圖片網址帶著舊版本，不加的話瀏覽器會繼續
      顯示快取住的那張「已經刪掉的圖」。
    """
    cur.execute(
        "UPDATE mmg SET cover_image = %s, cover_version = cover_version + 1 "
        "WHERE id = %s RETURNING cover_version",
        (webp, mmg_id),
    )
    row = cur.fetchone()
    return row[0] if row else None


def get_cover(cur, mmg_id: int, version: int) -> bytes | None:
    """取封面圖。版本對不上（舊網址）回 None。上不上架都給，由呼叫端決定誰看得到。"""
    cur.execute("SELECT cover_image FROM mmg WHERE id = %s AND cover_version = %s", (mmg_id, version))
    row = cur.fetchone()
    return bytes(row[0]) if row and row[0] is not None else None


def set_character_image(cur, mmg_id: int, character_id: int, webp: bytes | None) -> bool:
    """換角色圖（webp=None 就是刪掉），版本號一律加一（理由同 set_cover）。
    角色不存在或不是這一齣的回 False。"""
    cur.execute(
        "UPDATE mmg_character SET image = %s, image_version = image_version + 1 "
        "WHERE id = %s AND mmg_id = %s",
        (webp, character_id, mmg_id),
    )
    return cur.rowcount == 1


def get_character_image(cur, mmg_id: int, character_id: int, version: int) -> bytes | None:
    """取角色圖。版本對不上、或不是這一齣的回 None（其餘同 get_cover）。"""
    cur.execute(
        "SELECT image FROM mmg_character WHERE id = %s AND mmg_id = %s AND image_version = %s",
        (character_id, mmg_id, version),
    )
    row = cur.fetchone()
    return bytes(row[0]) if row and row[0] is not None else None


# 24 小時內最多存幾筆瀏覽紀錄。這是出事時追查用的，不是統計；它不用登入就會產生，沒有總量
# 上限的話，從很多來源一直送就能塞滿資料庫的空間，整家店都不能再寫入。一筆不到 1 KB、保留
# 90 天，這個數字最多佔六十幾 MB。
VIEWS_PER_DAY = 1_000


def insert_views(cur, rows: list[tuple]) -> int:
    """把暫存在記憶體的瀏覽紀錄一次寫進來，回傳寫了幾筆。rows 是 (mmg_id, ip,
    forwarded_for, user_agent, viewed_at)。超過 VIEWS_PER_DAY 的不存，留下的是最早的那些。

    ★ 先過濾掉已經不存在的劇本：紀錄暫存的期間劇本可能被刪了，外鍵會讓整批
      寫入失敗——為了一筆舊紀錄丟掉一整批，不划算。
    """
    if not rows:
        return 0
    cur.execute("SELECT count(*) FROM intro_view WHERE viewed_at > NOW() - interval '1 day'")
    room = max(0, VIEWS_PER_DAY - cur.fetchone()[0])
    cur.execute("SELECT id FROM mmg WHERE id = ANY(%s)", (list({r[0] for r in rows}),))
    alive = {r[0] for r in cur.fetchall()}
    known = [r for r in rows if r[0] in alive]
    keep = known[:room]
    if len(keep) < len(known):
        log.warning("簡介頁瀏覽紀錄一天最多存 %d 筆，這次有 %d 筆沒存",
                    VIEWS_PER_DAY, len(known) - len(keep))
    if keep:
        cur.executemany(
            "INSERT INTO intro_view (mmg_id, ip, forwarded_for, user_agent, viewed_at) "
            "VALUES (%s, %s, %s, %s, %s)",
            keep,
        )
    return len(keep)


# 瀏覽紀錄保留幾天。隱私權政策（privacy.html）寫的是同一個數字，要改就一起改。
VIEW_RETENTION_DAYS = 90


def purge_views(cur) -> int:
    """清掉超過保留期限的瀏覽紀錄。每日排程呼叫。"""
    cur.execute(
        "DELETE FROM intro_view WHERE viewed_at < NOW() - make_interval(days => %s)",
        (VIEW_RETENTION_DAYS,),
    )
    return cur.rowcount
