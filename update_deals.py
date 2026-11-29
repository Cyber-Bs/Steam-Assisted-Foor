#!/usr/bin/env python3
"""Собирает свежие скидки Steam и сохраняет их в data/deals.json.
Запускается автоматически через GitHub Actions каждые 3 часа."""
import html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

UA = "Mozilla/5.0 (compatible; SteamDealsHub/1.0)"
STEAM_URL = (
    "https://store.steampowered.com/search/results/?query&start={start}&count=100"
    "&specials=1&category1=998&cc=ru&l=russian&infinite=1&ignore_preferences=1"
)
CHEAPSHARK_URL = (
    "https://www.cheapshark.com/api/1.0/deals?storeID=1&onSale=1&pageSize=60"
    "&sortBy=Savings&desc=1&pageNumber={page}"
)
FEATURED_URL = "https://store.steampowered.com/api/featuredcategories?cc=ru&l=russian"
MAX_ITEMS = 9000
MIN_ITEMS = 10
OUT_FILE = os.path.join("data", "deals.json")


def get(url, retries=3):
    for i in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9"}
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            print("retry %d [%s]: %s" % (i + 1, e, url[:60]), file=sys.stderr)
            time.sleep(2 * (i + 1))
    return None


def parse_price(text):
    """'1 999 руб.' -> 1999.0, '1 999,50 руб.' -> 1999.5"""
    if not text:
        return None
    t = html.unescape(text).replace("\xa0", " ")
    m = re.search(r"\d[\d\s]*(?:[.,]\d{1,2})?", t)
    if not m:
        return None
    s = m.group(0).replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


ROW_RE = re.compile(r"<a\s[^>]*search_result_row[^>]*>.*?</a>", re.S)


def parse_steam_rows(results_html):
    items = []
    for row in ROW_RE.findall(results_html or ""):
        appid = re.search(r'data-ds-appid="(\d+)', row)
        name = re.search(r'<span class="title">(.*?)</span>', row, re.S)
        pct = re.search(r'discount_pct">\s*-?(\d+)\s*%', row) or re.search(
            r'data-discount="(\d+)"', row
        )
        orig = re.search(r'discount_original_price">(.*?)</div>', row, re.S)
        final = re.search(r'discount_final_price">(.*?)</div>', row, re.S)
        cents = re.search(r'data-price-final="(\d+)"', row)
        if not (appid and name and pct):
            continue
        discount = int(pct.group(1))
        new_price = parse_price(final.group(1)) if final else None
        if new_price is None and cents:
            new_price = int(cents.group(1)) / 100.0
        old_price = parse_price(orig.group(1)) if orig else None
        if old_price is None and new_price is not None and 0 < discount < 100:
            old_price = round(new_price / (1 - discount / 100.0))
        if discount <= 0 or new_price is None or old_price is None:
            continue
        items.append(
            {
                "id": int(appid.group(1)),
                "name": html.unescape(re.sub(r"<[^>]+>", "", name.group(1))).strip(),
                "discount": discount,
                "oldPrice": old_price,
                "newPrice": new_price,
                "currency": "RUB",
            }
        )
    return items


def from_steam():
    items, start, total = [], 0, None
    while start < MAX_ITEMS and (total is None or start < total):
        raw = get(STEAM_URL.format(start=start))
        if not raw:
            print("Steam: пустой ответ")
            break
        try:
            data = json.loads(raw)
        except ValueError:
            print("Steam: ответ не JSON, начало: " + raw[:300].replace("\n", " "))
            break
        rows = parse_steam_rows(data.get("results_html", ""))
        total = data.get("total_count", 0)
        if not rows:
            page = str(data.get("results_html", ""))
            idx = page.find("search_result_row")
            chunk = page[max(0, idx - 400) : idx + 2600] if idx >= 0 else page[:2600]
            chunk = re.sub(r"\s+", " ", chunk)
            print("Steam: игр не найдено, total=%s" % total)
            print("ПЕРВАЯ СТРОКА: " + chunk)
            break
        items.extend(rows)
        start += 100
        time.sleep(1)
    return items


def from_featured():
    raw = get(FEATURED_URL)
    if not raw:
        print("Featured: пустой ответ")
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        print("Featured: ответ не JSON, начало: " + raw[:200].replace("\n", " "))
        return []
    items = []
    for key in ("specials", "top_sellers", "new_releases"):
        block = data.get(key) or {}
        for it in block.get("items", []):
            try:
                if not it.get("discounted") or it.get("discount_percent", 0) <= 0:
                    continue
                items.append(
                    {
                        "id": int(it["id"]),
                        "name": it["name"],
                        "discount": int(it["discount_percent"]),
                        "oldPrice": it["original_price"] / 100.0,
                        "newPrice": it["final_price"] / 100.0,
                        "currency": it.get("currency") or "RUB",
                    }
                )
            except (KeyError, ValueError, TypeError):
                continue
    return items


def from_cheapshark():
    items = []
    for page in range(5):
        raw = get(CHEAPSHARK_URL.format(page=page))
        if not raw:
            break
        try:
            data = json.loads(raw)
        except ValueError:
            break
        for d in data:
            try:
                appid = int(d.get("steamAppID") or 0)
                disc = round(float(d["savings"]))
                if not appid or disc <= 0:
                    continue
                items.append(
                    {
                        "id": appid,
                        "name": d["title"],
                        "discount": disc,
                        "oldPrice": float(d["normalPrice"]),
                        "newPrice": float(d["salePrice"]),
                        "currency": "USD",
                    }
                )
            except (KeyError, ValueError, TypeError):
                continue
        time.sleep(1)
    return items


def dedupe(items):
    seen, out = set(), []
    for it in items:
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        out.append(it)
    out.sort(key=lambda x: (-x["discount"], x["newPrice"]))
    return out


def main():
    source = "steam"
    items = dedupe(from_steam())
    print("Steam: %d игр" % len(items))
    if len(items) < MIN_ITEMS:
        featured = dedupe(from_featured())
        print("Steam featured: %d игр" % len(featured))
        if len(featured) >= 5:
            source, items = "steam-featured", featured
    if len(items) < MIN_ITEMS and source != "steam-featured":
        source = "cheapshark"
        items = dedupe(from_cheapshark())
        print("CheapShark: %d игр" % len(items))
    if len(items) < 5:
        print("Слишком мало данных, старый файл не трогаю.", file=sys.stderr)
        sys.exit(1)
    os.makedirs("data", exist_ok=True)
    payload = {
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "items": items,
    }
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print("Сохранено %d игр (источник: %s)" % (len(items), source))


if __name__ == "__main__":
    main()
