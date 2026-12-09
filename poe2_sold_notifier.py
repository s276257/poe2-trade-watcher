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

POE2_ACCOUNT = os.environ["POE2_ACCOUNT"].strip()
POE2_LEAGUE = os.environ["POE2_LEAGUE"].strip()
DISCORD_WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"].strip()
USER_AGENT = os.getenv("POE_USER_AGENT", "poe2-sold-notifier/1.0").strip()
STATE_FILE = os.getenv("STATE_FILE", "poe2_listings_state.json")
# true の場合、自分がオフラインの時だけ通知する（誤通知防止）
NOTIFY_OFFLINE_ONLY = os.getenv("NOTIFY_OFFLINE_ONLY", "true").lower() == "true"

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


def search_my_listings() -> tuple[str, list[str]]:
    league_encoded = urllib.parse.quote(POE2_LEAGUE)
    url = f"{BASE_URL}/search/poe2/{league_encoded}"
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
        "sort": {"price": "asc"},
    }
    data = http_json(url, method="POST", payload=payload)
    return data.get("id", ""), data.get("result", [])


def fetch_items(query_id: str, item_ids: list[str]) -> tuple[dict[str, dict], bool | None]:
    fetched: dict[str, dict] = {}
    is_online: bool | None = None

    for i in range(0, len(item_ids), 10):
        chunk = item_ids[i : i + 10]
        url = f"{BASE_URL}/fetch/{",".join(chunk)}?query={urllib.parse.quote(query_id)}"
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


def send_discord_notification(sold_items: list[dict]):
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
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            if item.get("icon"):
                embed["thumbnail"] = {"url": item["icon"]}
            embeds.append(embed)

        http_json(
            DISCORD_WEBHOOK_URL,
            method="POST",
            payload={"username": "PoE2 Trade Watcher", "embeds": embeds},
            headers={"User-Agent": "PoE2TradeWatcher/1.0"},
        )
        if i + 10 < len(sold_items):
            time.sleep(1.0)


def load_state() -> dict[str, dict] | None:
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict[str, dict]):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


def main():
    query_id, current_ids = search_my_listings()
    current_set = set(current_ids)
    prev_state = load_state()

    if prev_state is None:
        initial_state, _ = fetch_items(query_id, current_ids) if current_ids else ({}, False)
        save_state(initial_state)
        print(f"[INIT] Registered {len(initial_state)} listings.")
        return

    prev_set = set(prev_state.keys())
    removed_ids = list(prev_set - current_set)
    added_ids = list(current_set - prev_set)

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
        item = prev_state.get(item_id)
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
            send_discord_notification(sold_items)
            print(
                f"[NOTIFY] Sent {len(sold_items)} sale notification(s) "
                f"(relisted={relisted_count}, online={bool(is_online)})."
            )
    else:
        print(
            f"[OK] No sales. active={len(current_ids)}, "
            f"added={len(added_ids)}, relisted={relisted_count}"
        )

    new_state = {k: v for k, v in prev_state.items() if k in current_set}
    new_state.update(added_items)
    save_state(new_state)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(f"[HTTP ERROR] status={e.code}")
        sys.exit(1)
