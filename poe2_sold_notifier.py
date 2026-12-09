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
# 一度に大量に消えた場合の誤通知ガード閾値
MAX_SAFE_REMOVALS = int((os.getenv("MAX_SAFE_REMOVALS") or "15").strip())
# AUTO 時にスキップしたい旧リーグ名があればカンマ区切りで指定可能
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


def post_discord(payload: dict):
    http_json(
        DISCORD_WEBHOOK_URL,
        method="POST",
        payload=payload,
        headers={"User-Agent": "PoE2TradeWatcher/1.0"},
    )


def send_league_switch_notification(old_league: str, new_league: str, count: int):
    embed = {
        "title": "🎉 新リーグを検知して自動切り替えしました",
        "description": f"監視対象リーグを **{old_league}** → **{new_league}** に変更しました。\n現在の出品数: {count} 件",
        "color": 0x5865F2,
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


def load_state() -> tuple[str | None, dict[str, dict]] | None:
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if isinstance(raw, dict) and "items" in raw and isinstance(raw["items"], dict):
        return raw.get("league"), raw["items"]
    if isinstance(raw, dict):
        return "Standard", raw
    return None


def save_state(league: str, items: dict[str, dict]):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"league": league, "items": items}, f, ensure_ascii=False)


def main():
    if not POE2_ACCOUNT or not DISCORD_WEBHOOK_URL:
        print("[ERROR] POE2_ACCOUNT and DISCORD_WEBHOOK_URL must be set.")
        sys.exit(1)

    active_league = resolve_league()
    print(f"[LEAGUE] active={active_league}")
    time.sleep(0.5)

    query_id, current_ids, total_listings = search_my_listings(active_league)
    if total_listings > len(current_ids):
        print(
            f"[WARN] Total listings ({total_listings}) exceeds API search cap ({len(current_ids)}). "
            "Monitoring top priced items first."
        )

    current_set = set(current_ids)
    loaded = load_state()

    # 初回実行時
    if loaded is None:
        initial_items, _ = fetch_items(query_id, current_ids) if current_ids else ({}, False)
        save_state(active_league, initial_items)
        print(f"[INIT] Registered {len(initial_items)} listings in {active_league}.")
        return

    prev_league, prev_items = loaded

    # リーグが切り替わった場合は誤通知せず新リーグで再初期化＋切替通知
    if prev_league is not None and prev_league != active_league:
        initial_items, _ = fetch_items(query_id, current_ids) if current_ids else ({}, False)
        save_state(active_league, initial_items)
        send_league_switch_notification(prev_league, active_league, len(initial_items))
        print(
            f"[SWITCH] League changed {prev_league} -> {active_league}. "
            f"Registered {len(initial_items)} listings."
        )
        return

    # 誤通知ガード1: 前回3件以上あったのに突然0件になった場合（API異常・設定ミス・移行直後等）
    if len(current_ids) == 0 and len(prev_items) >= 3:
        print(
            f"[GUARD] Current listings dropped suddenly from {len(prev_items)} to 0. "
            "Skipping notification and keeping previous state to prevent false alerts."
        )
        return

    prev_set = set(prev_items.keys())
    removed_ids = list(prev_set - current_set)
    added_ids = list(current_set - prev_set)

    # 誤通知ガード2: 一度に大量（閾値以上かつ50%以上）が消えた場合（API部分返却等の異常）
    if (
        len(removed_ids) >= MAX_SAFE_REMOVALS
        and len(prev_items) > 0
        and (len(removed_ids) / len(prev_items)) >= 0.5
    ):
        print(
            f"[GUARD] Too many listings disappeared at once ({len(removed_ids)}/{len(prev_items)}). "
            "Skipping notification and keeping previous state to prevent false alerts."
        )
        return

    added_items: dict[str, dict] = {}
    is_online: bool | None = None
    if added_ids:
        time.sleep(1.0)
        added_items, is_online = fetch_items(query_id, added_ids)

    if removed_ids and is_online is None and current_ids:
        time.sleep(1.0)
        _, is_online = fetch_items(query_id, [current_ids[0]])

    added_fp_counts = Counter(item.get("fp") or item["name"] for item in added_items.values())
    sold_items: list[dict] = []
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
            sold_items.append(item)

    if sold_items:
        if NOTIFY_OFFLINE_ONLY and is_online:
            print(
                f"[SKIP] Online right now; skipped {len(sold_items)} removal(s) "
                f"(relisted={relisted_count})."
            )
        else:
            send_discord_notification(sold_items, active_league)
            print(
                f"[NOTIFY] Sent {len(sold_items)} sale notification(s) "
                f"(relisted={relisted_count}, online={bool(is_online)})."
            )
    else:
        print(
            f"[OK] No sales in {active_league}. active={len(current_ids)}, "
            f"total={total_listings}, added={len(added_ids)}, relisted={relisted_count}"
        )

    new_items = {k: v for k, v in prev_items.items() if k in current_set}
    new_items.update(added_items)
    save_state(active_league, new_items)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(f"[HTTP ERROR] status={e.code}")
        sys.exit(1)
