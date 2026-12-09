import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone

POE2_ACCOUNT = (os.getenv("POE2_ACCOUNT") or "").strip()
POE2_LEAGUE_CONFIG = (os.getenv("POE2_LEAGUE") or "").strip() or "AUTO"
DISCORD_WEBHOOK_URL = (os.getenv("DISCORD_WEBHOOK_URL") or "").strip()
USER_AGENT = (os.getenv("POE_USER_AGENT") or "").strip() or "poe2-sold-notifier/1.0"
STATE_FILE = (os.getenv("STATE_FILE") or "").strip() or "poe2_listings_state.json"

# true の場合、自分がオフラインの時だけ通知する（誤通知防止）
NOTIFY_OFFLINE_ONLY = ((os.getenv("NOTIFY_OFFLINE_ONLY") or "true").strip().lower() == "true")
# オフライン時に一度に大量に消えた場合の誤通知ガード閾値
MAX_SAFE_REMOVALS = int((os.getenv("MAX_SAFE_REMOVALS") or "15").strip())
# 同じガード状態がこの回数（デフォルト3回=約30分）続いたら自動再同期して復帰する
GUARD_RESYNC_THRESHOLD = int((os.getenv("GUARD_RESYNC_THRESHOLD") or "3").strip())
# AUTO 時にスキップしたい旧リーグ・イベントリーグ名があればカンマ区切りで指定可能
IGNORE_LEAGUES = {
    s.strip().lower()
    for s in (os.getenv("IGNORE_LEAGUES") or "").split(",")
    if s.strip()
}

BASE_URL = "https://www.pathofexile.com/api/trade2"


def http_json(url: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as res:
        body = res.read().decode("utf-8")
        return json.loads(body) if body else {}


def resolve_league() -> str:
    """POE2_LEAGUE が AUTO の場合、公式APIから最新のソフトコア・チャレンジリーグを自動検出する"""
    if POE2_LEAGUE_CONFIG.upper() != "AUTO":
        return POE2_LEAGUE_CONFIG

    data = http_json(f"{BASE_URL}/data/leagues", method="GET")
    poe2_leagues = [
        entry for entry in data.get("result", [])
        if entry.get("realm") == "poe2" and entry.get("id")
    ]
    all_ids = [entry["id"] for entry in poe2_leagues]
    print(f"[LEAGUES] available={all_ids}")

    excluded_keywords = ("hardcore", "hc ", "ssf", "solo self-found", "ruthless")
    challenge_softcore: list[str] = []
    for entry in poe2_leagues:
        lid = entry["id"]
        low = lid.lower()
        if low in ("standard", "hardcore") or low in IGNORE_LEAGUES:
            continue
        if any(k in low for k in excluded_keywords):
            continue
        challenge_softcore.append(lid)

    if challenge_softcore:
        return challenge_softcore[0]
    return "Standard"


def make_fingerprint(item: dict) -> str:
    """同じ個体の値段変更・タブ移動を見分けるための指紋"""
    sig = {
        "name": item.get("name", ""),
        "typeLine": item.get("typeLine", ""),
        "ilvl": item.get("ilvl", 0),
        "corrupted": bool(item.get("corrupted", False)),
        "implicitMods": item.get("implicitMods", []),
        "explicitMods": item.get("explicitMods", []),
        "enchantMods": item.get("enchantMods", []),
    }
    raw = json.dumps(sig, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def search_my_listings(league: str) -> tuple[str, list[str], int]:
    league_encoded = urllib.parse.quote(league)
    url = f"{BASE_URL}/search/poe2/{league_encoded}"
    # 最大100件制限に当たっても高額アイテムを優先監視するため高い順(desc)にする
    payload = {
        "query": {
            "status": {"option": "any"},
            "filters": {
                "trade_filters": {
                    "disabled": False,
                    "filters": {
                        "account": {"input": POE2_ACCOUNT}
                    },
                }
            },
        },
        "sort": {"price": "desc"},
    }
    data = http_json(url, method="POST", payload=payload)
    ids = data.get("result", [])
    total = int(data.get("total", len(ids)))
    return data.get("id", ""), ids, total


def fetch_items(query_id: str, item_ids: list[str]) -> tuple[dict[str, dict], bool | None]:
    fetched: dict[str, dict] = {}
    is_online: bool | None = None

    for i in range(0, len(item_ids), 10):
        chunk = item_ids[i : i + 10]
        ids_param = ",".join(chunk)
        query_param = urllib.parse.quote(query_id)
        url = f"{BASE_URL}/fetch/{ids_param}?query={query_param}"
        data = http_json(url, method="GET")
        for entry in data.get("result", []):
            if not isinstance(entry, dict) or entry.get("gone"):
                continue
            item_id = entry.get("id")
            if not item_id:
                continue
            item = entry.get("item", {})
            listing = entry.get("listing", {})
            price = listing.get("price") or {}

            account_info = listing.get("account") or {}
            if is_online is None:
                is_online = bool(account_info.get("online"))

            name_parts = [item.get("name", ""), item.get("typeLine", "")]
            full_name = " ".join(p for p in name_parts if p).strip() or "Unknown Item"

            amount = price.get("amount")
            currency = price.get("currency")
            price_str = f"{amount} {currency}" if amount is not None and currency else "価格未設定"

            fetched[item_id] = {
                "name": full_name,
                "price": price_str,
                "icon": item.get("icon", ""),
                "stash": listing.get("stash", {}).get("name", ""),
                "fp": make_fingerprint(item),
            }
        if i + 10 < len(item_ids):
            time.sleep(1.5)

    return fetched, is_online


def find_still_listed_ids(query_id: str, candidate_ids: list[str]) -> set[str]:
    """100件上限で押し出されただけの出品を fetch で生存確認して除外する"""
    still_listed: set[str] = set()
    for i in range(0, len(candidate_ids), 10):
        chunk = candidate_ids[i : i + 10]
        ids_param = ",".join(chunk)
        query_param = urllib.parse.quote(query_id)
        url = f"{BASE_URL}/fetch/{ids_param}?query={query_param}"
        try:
            data = http_json(url, method="GET")
        except urllib.error.HTTPError as e:
            print(f"[WARN] Still-listed check skipped (HTTP {e.code}).")
            break
        for entry in data.get("result", []):
            if isinstance(entry, dict) and entry.get("id") and not entry.get("gone"):
                still_listed.add(entry["id"])
        if i + 10 < len(candidate_ids):
            time.sleep(1.5)
    return still_listed


def post_discord(payload: dict):
    http_json(
        DISCORD_WEBHOOK_URL,
        method="POST",
        payload=payload,
        headers={"User-Agent": "PoE2TradeWatcher/1.0"},
    )


def send_info_notification(title: str, description: str, color: int = 0x5865F2):
    embed = {
        "title": title,
        "description": description,
        "color": color,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    post_discord({"username": "PoE2 Trade Watcher", "embeds": [embed]})


def send_discord_notification(sold_items: list[dict], league: str):
    for i in range(0, len(sold_items), 10):
        batch = sold_items[i : i + 10]
        embeds = []
        for item in batch:
            embed = {
                "title": f"💰 売れました: {item['name']}",
                "color": 0xF5B041,
                "fields": [
                    {"name": "出品価格", "value": item["price"], "inline": True},
                    {"name": "スタッシュ", "value": item.get("stash") or "-", "inline": True},
                ],
                "footer": {"text": f"League: {league}"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            if item.get("icon"):
                embed["thumbnail"] = {"url": item["icon"]}
            embeds.append(embed)

        post_discord({"username": "PoE2 Trade Watcher", "embeds": embeds})
        if i + 10 < len(sold_items):
            time.sleep(1.0)


def load_state() -> dict | None:
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if isinstance(raw, dict) and "items" in raw and isinstance(raw["items"], dict):
        return {
            "league": raw.get("league"),
            "items": raw["items"],
            "last_online": bool(raw.get("last_online", False)),
            "guard_streak": int(raw.get("guard_streak", 0)),
            "warned_over_cap": bool(raw.get("warned_over_cap", False)),
        }
    if isinstance(raw, dict):
        return {
            "league": "Standard",
            "items": raw,
            "last_online": False,
            "guard_streak": 0,
            "warned_over_cap": False,
        }
    return None


def save_state(
    league: str,
    items: dict[str, dict],
    *,
    last_online: bool = False,
    guard_streak: int = 0,
    warned_over_cap: bool = False,
):
    payload = {
        "league": league,
        "items": items,
        "last_online": last_online,
        "guard_streak": guard_streak,
        "warned_over_cap": warned_over_cap,
    }
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def main():
    if not POE2_ACCOUNT or not DISCORD_WEBHOOK_URL:
        print("[ERROR] POE2_ACCOUNT and DISCORD_WEBHOOK_URL must be set.")
        sys.exit(1)

    active_league = resolve_league()
    print(f"[LEAGUE] active={active_league}")
    time.sleep(0.5)

    query_id, current_ids, total_listings = search_my_listings(active_league)
    over_cap = total_listings > len(current_ids)
    if over_cap:
        print(
            f"[WARN] Total listings ({total_listings}) exceeds API search cap ({len(current_ids)}). "
            "Monitoring top priced items first."
        )

    current_set = set(current_ids)
    state = load_state()

    # 初回実行時
    if state is None:
        initial_items, is_online = fetch_items(query_id, current_ids) if current_ids else ({}, False)
        save_state(
            active_league,
            initial_items,
            last_online=bool(is_online),
            guard_streak=0,
            warned_over_cap=over_cap,
        )
        print(f"[INIT] Registered {len(initial_items)} listings in {active_league}.")
        return

    prev_league = state["league"]
    prev_items = state["items"]
    prev_last_online = state["last_online"]
    prev_guard_streak = state["guard_streak"]
    prev_warned_over_cap = state["warned_over_cap"]

    # リーグが切り替わった場合は誤通知せず新リーグで再初期化＋切替通知
    if prev_league is not None and prev_league != active_league:
        initial_items, is_online = fetch_items(query_id, current_ids) if current_ids else ({}, False)
        save_state(
            active_league,
            initial_items,
            last_online=bool(is_online),
            guard_streak=0,
            warned_over_cap=over_cap,
        )
        send_info_notification(
            "🎉 新リーグを検知して自動切り替えしました",
            f"監視対象リーグを **{prev_league}** → **{active_league}** に変更しました。\n現在の出品数: {len(initial_items)} 件",
        )
        print(
            f"[SWITCH] League changed {prev_league} -> {active_league}. "
            f"Registered {len(initial_items)} listings."
        )
        return

    # 100件超過を初めて検知したら Discord にも1回だけお知らせ
    warned_over_cap = prev_warned_over_cap
    if over_cap and not prev_warned_over_cap:
        send_info_notification(
            "ℹ️ 出品数が 100 件を超えました",
            f"現在の出品総数は **{total_listings} 件** です（API の検索上限は 100 件）。\n"
            "高額上位 100 件を優先監視し、圏外への押し出しは再確認して誤通知を防ぎます。",
            color=0xFEE75C,
        )
        warned_over_cap = True
    elif not over_cap:
        warned_over_cap = False

    prev_set = set(prev_items.keys())
    removed_ids = list(prev_set - current_set)
    added_ids = list(current_set - prev_set)

    # 先にオンライン判定を行う（オンライン中の変更は自分の操作とみなしてそのまま更新しデッドロックを防ぐ）
    added_items: dict[str, dict] = {}
    is_online: bool | None = None
    if added_ids:
        time.sleep(1.0)
        added_items, is_online = fetch_items(query_id, added_ids)
    elif current_ids:
        time.sleep(1.0)
        _, is_online = fetch_items(query_id, [current_ids[0]])
    else:
        # 出品が0件のときは直前のオンライン状態を引き継ぐ（プレイ中に最後の1〜2件を下げた誤通知を防ぐ）
        is_online = prev_last_online

    # オンライン中（NOTIFY_OFFLINE_ONLY=true）はガードを掛けず最新状態へそのまま同期
    if NOTIFY_OFFLINE_ONLY and is_online:
        new_items = {k: v for k, v in prev_items.items() if k in current_set}
        new_items.update(added_items)
        save_state(
            active_league,
            new_items,
            last_online=True,
            guard_streak=0,
            warned_over_cap=warned_over_cap,
        )
        print(
            f"[ONLINE] Synced state without notifying. "
            f"active={len(current_ids)}, total={total_listings}, "
            f"removed={len(removed_ids)}, added={len(added_ids)}"
        )
        return

    # オフライン時のみ誤通知ガードを適用（3回連続=約30分で自動再同期して復帰）
    is_zero_drop = len(current_ids) == 0 and len(prev_items) >= 3
    is_mass_drop = (
        len(removed_ids) >= MAX_SAFE_REMOVALS
        and len(prev_items) > 0
        and (len(removed_ids) / len(prev_items)) >= 0.5
    )

    if is_zero_drop or is_mass_drop:
        new_streak = prev_guard_streak + 1
        if new_streak < GUARD_RESYNC_THRESHOLD:
            if new_streak == 1:
                send_info_notification(
                    "⚠️ 出品数が急に大きく減ったため一時保留しています",
                    f"出品数が **{len(prev_items)} 件 → {len(current_ids)} 件** に急減しました（リーグ: {active_league}）。\n"
                    f"API の一時的な異常による誤通知を防ぐため通知を保留しています。\n"
                    f"この状態が {GUARD_RESYNC_THRESHOLD} 回（約 {GUARD_RESYNC_THRESHOLD * 10} 分）続いた場合は最新状態に自動再同期します。",
                    color=0xED4245,
                )
            save_state(
                active_league,
                prev_items,
                last_online=bool(is_online),
                guard_streak=new_streak,
                warned_over_cap=warned_over_cap,
            )
            print(
                f"[GUARD] Hold ({new_streak}/{GUARD_RESYNC_THRESHOLD}): "
                f"prev={len(prev_items)}, current={len(current_ids)}, removed={len(removed_ids)}"
            )
            return

        # 閾値回数連続したら本物の変化として再同期（大量スパムはせず1通だけ通知）
        new_items = {k: v for k, v in prev_items.items() if k in current_set}
        new_items.update(added_items)
        save_state(
            active_league,
            new_items,
            last_online=bool(is_online),
            guard_streak=0,
            warned_over_cap=warned_over_cap,
        )
        send_info_notification(
            "🔄 出品リストを最新状態に自動再同期しました",
            f"減少状態が続いたため、**{active_league}** の監視リストを最新状態（**{len(new_items)} 件**）に再同期しました。\n"
            "ここからの差分は通常どおり通知されます。",
            color=0x57F287,
        )
        print(
            f"[RESYNC] Guard held {new_streak} times; resynced state to {len(new_items)} listings."
        )
        return

    # 値段変更・タブ移動の除外（増えたアイテムと同じ指紋を相殺）
    added_fp_counts = Counter(item.get("fp") or item["name"] for item in added_items.values())
    candidate_ids: list[str] = []
    relisted_count = 0

    for item_id in removed_ids:
        item = prev_items.get(item_id)
        if not item:
            continue
        fp = item.get("fp") or item["name"]
        if added_fp_counts[fp] > 0:
            added_fp_counts[fp] -= 1
            relisted_count += 1
        else:
            candidate_ids.append(item_id)

    # 100件上限に当たっている場合は、圏外に押し出されただけの出品を fetch で生存確認して除外
    pushed_out_count = 0
    if over_cap and candidate_ids:
        time.sleep(1.0)
        still_listed = find_still_listed_ids(query_id, candidate_ids)
        if still_listed:
            pushed_out_count = len(still_listed)
            candidate_ids = [cid for cid in candidate_ids if cid not in still_listed]

    sold_items = [prev_items[cid] for cid in candidate_ids if cid in prev_items]

    if sold_items:
        send_discord_notification(sold_items, active_league)
        print(
            f"[NOTIFY] Sent {len(sold_items)} sale notification(s) "
            f"(relisted={relisted_count}, pushed_out={pushed_out_count})."
        )
    else:
        print(
            f"[OK] No sales in {active_league}. active={len(current_ids)}, "
            f"total={total_listings}, added={len(added_ids)}, "
            f"relisted={relisted_count}, pushed_out={pushed_out_count}"
        )

    new_items = {k: v for k, v in prev_items.items() if k in current_set}
    new_items.update(added_items)
    save_state(
        active_league,
        new_items,
        last_online=bool(is_online),
        guard_streak=0,
        warned_over_cap=warned_over_cap,
    )


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(f"[HTTP ERROR] status={e.code}")
        sys.exit(1)
