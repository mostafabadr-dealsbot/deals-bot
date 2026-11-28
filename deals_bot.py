#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
بوت عروض — يراقب الخصومات الحقيقية (50% أو أكتر) على نون وأمازون مصر
عن طريق كان بكام (kanbkam.com) اللي بيقارن السعر بتاريخه مش بالسعر القديم المكتوب.

شغّال بحلقة مستمرة أو بـ --once (مناسب لـ cron/Task Scheduler).
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

# ---------------- الإعدادات ----------------

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deals.db")

DEFAULT_CONFIG = {
    # توكن البوت من @BotFather — اكتبه هنا بنفسك، متبعتوش في أي شات
    "telegram_bot_token": "",
    # لو سيبته فاضي، البوت هيلاقي الشات بتاعك لوحده أول ما تبعتله /start
    "telegram_chat_id": "",
    # أقل نسبة خصم حقيقي عشان يبعت تنبيه
    "min_discount": 50,
    # لو تيليجرام محجوب عندك: حط بروكسي هنا (مثال "http://127.0.0.1:8080")
    # أو في متغير البيئة DEALS_BOT_PROXY
    "proxy": "",
    # كل كام دقيقة يدوّر
    "check_interval_minutes": 30,
    # صفحات كان بكام اللي بيراقبها (نون + أمازون مصر)
    "sources": [
        "https://www.kanbkam.com/eg/ar/top-price-drops/l?price_drop=5",
        "https://www.kanbkam.com/eg/ar/live-deals/l?price_drop=5",
    ],
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en;q=0.9",
}

MERCHANT_NAMES = {"noon": "نون", "amazon": "أمازون", "jumia": "جوميا"}


def load_config():
    if not os.path.exists(CONFIG_PATH) and os.environ.get("DEALS_BOT_TOKEN"):
        # تشغيل على سيرفر: كل الإعدادات من متغيرات البيئة
        cfg = {}
    elif not os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
        print(f"اتعمل ملف إعدادات جديد: {CONFIG_PATH}")
        print("حط فيه telegram_bot_token وشغّل تاني.")
        sys.exit(0)
    else:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    # متغيرات البيئة بتغلّب على الملف — أأمن لو مش عايز التوكن مكتوب في ملف
    merged["telegram_bot_token"] = os.environ.get(
        "DEALS_BOT_TOKEN", merged["telegram_bot_token"]
    )
    merged["telegram_chat_id"] = os.environ.get(
        "DEALS_BOT_CHAT_ID", merged["telegram_chat_id"]
    )
    return merged


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ---------------- قاعدة البيانات (تاريخ الأسعار) ----------------


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS products (
            url TEXT PRIMARY KEY,
            title TEXT,
            merchant TEXT,
            first_seen TEXT,
            last_seen TEXT,
            max_price REAL,
            last_price REAL,
            last_alerted_price REAL
        )
        """
    )
    conn.commit()
    return conn


# ---------------- سحب وتحليل كان بكام ----------------


def proxy_dict(cfg):
    proxy = os.environ.get("DEALS_BOT_PROXY") or cfg.get("proxy") or ""
    return {"http": proxy, "https": proxy} if proxy else None


def fetch_html_requests(url, cfg=None, retries=3):
    """يجيب الصفحة مع إعادة محاولة. لو كان بكام رد 403 جرّب cloudscraper لو متثبت."""
    delay = 5
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(
                url, headers=HEADERS, timeout=30, proxies=proxy_dict(cfg or {})
            )
            if resp.status_code == 200:
                return resp.text
            if resp.status_code == 403:
                try:
                    import cloudscraper

                    scraper = cloudscraper.create_scraper()
                    if proxy_dict(cfg or {}):
                        scraper.proxies = proxy_dict(cfg or {})
                    resp2 = scraper.get(url, timeout=30)
                    if resp2.status_code == 200:
                        return resp2.text
                except ImportError:
                    print(
                        "تحذير: كان بكام رد 403. ثبّت cloudscraper (pip install cloudscraper) "
                        "أو شغّل البوت من شبكة تانية."
                    )
                    return None
                except Exception as exc:  # noqa: BLE001
                    print(f"cloudscraper فشل: {exc}")
            else:
                print(f"رد غير متوقع {resp.status_code} من {url}")
        except requests.RequestException as exc:
            print(f"مشكلة شبكة مع {url} (محاولة {attempt}/{retries}): {type(exc).__name__}")
        if attempt < retries:
            time.sleep(delay)
            delay = min(delay * 3, 60)
    return None


_PW = {}


def fetch_html_browser(url):
    """يجيب الصفحة بمتصفح حقيقي (Chromium) عشان يعدّي حماية Cloudflare على السيرفرات."""
    from playwright.sync_api import sync_playwright

    if "ctx" not in _PW:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(
            headless=False, args=["--disable-blink-features=AutomationControlled"]
        )
        ctx = browser.new_context(
            locale="ar-EG", viewport={"width": 1366, "height": 900}
        )
        _PW.update(pw=pw, browser=browser, ctx=ctx)
    page = _PW["ctx"].new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        for _ in range(12):
            html = page.content()
            if "data-gtmid" in html:
                return html
            page.wait_for_timeout(5000)
        print(f"مفيش منتجات ظهرت (غالبًا تحدّي Cloudflare) من {url}")
        return None
    except Exception as exc:  # noqa: BLE001
        print(f"فشل المتصفح مع {url}: {type(exc).__name__}")
        return None
    finally:
        page.close()


def fetch_html(url, cfg=None, retries=3):
    if os.environ.get("DEALS_BOT_BROWSER") == "1":
        return fetch_html_browser(url)
    return fetch_html_requests(url, cfg, retries)



def parse_price(text):
    if not text:
        return None
    digits = re.sub(r"[^\d.]", "", text.replace(",", ""))
    try:
        return float(digits) if digits else None
    except ValueError:
        return None


def parse_cards(html):
    """يطلّع المنتجات من صفحة كان بكام."""
    soup = BeautifulSoup(html, "html.parser")
    deals = []
    for card in soup.select("a[data-gtmid]"):
        parts = card.get("data-gtmid", "").split("|")
        merchant = parts[1] if len(parts) > 1 else ""
        title_tag = card.find(["h3", "h2", "h4"])
        title = title_tag.get_text(strip=True) if title_tag else ""
        price_tag = card.select_one(".caption p")
        price = parse_price(price_tag.get_text()) if price_tag else None
        old_tag = card.select_one(".old-price")
        old_price = parse_price(old_tag.get_text()) if old_tag else None
        pct_tag = card.select_one(".change-percent span")
        pct = None
        if pct_tag:
            m = re.search(r"-?\s*(\d+)\s*%", pct_tag.get_text())
            if m:
                pct = int(m.group(1))
        url = card.get("href", "")
        if title and price and url:
            deals.append(
                {
                    "url": url,
                    "title": title,
                    "merchant": merchant,
                    "price": price,
                    "old_price": old_price,
                    "discount_pct": pct,
                }
            )
    return deals


# ---------------- مصادر مباشرة: نون وأمازون مصر (من غير كان بكام) ----------------

QUERIES = [
    "mobile phone", "laptop", "headphones", "smart tv", "perfume", "sneakers",
    "watch", "refrigerator", "washing machine", "air fryer", "tablet",
    "camera", "vacuum cleaner", "bag", "toys", "skin care", "furniture",
    "kitchen appliances", "smart watch", "speaker", "monitor", "printer",
]
MAX_ALERTS_PER_RUN = 10


def _http_get(url):
    from curl_cffi import requests as creq

    for attempt in range(3):
        try:
            r = creq.get(url, impersonate="chrome", timeout=30)
            if r.status_code == 200:
                return r.text
            print(f"رد {r.status_code} من {url[:70]}")
        except Exception as exc:  # noqa: BLE001
            print(f"مشكلة شبكة ({type(exc).__name__}) مع {url[:70]}")
        time.sleep(3 * (attempt + 1))
    return None


NOON_HIT = re.compile(
    r'sku:"(?P<sku>[A-Z0-9]+)",sku_config:"[^"]*",brand:"[^"]*",name:"(?P<name>(?:[^"\\]|\\.)*)"'
    r'.*?price:(?P<price>[\d.]+),sale_price:(?P<sale>[\d.]+|null),url:"(?P<url>[^"]+)"',
    re.S,
)


def parse_noon(html):
    deals = []
    # كل منتج بيبدأ بـ offer_code
    chunks = html.split('offer_code:"')[1:]
    for ch in chunks:
        m = NOON_HIT.search(ch[:6000])
        if not m or m.group("sale") == "null":
            continue
        price, sale = float(m.group("price")), float(m.group("sale"))
        if price <= 0 or sale <= 0 or sale >= price:
            continue
        name = m.group("name")
        if "\\" in name:
            try:
                name = json.loads('"' + name + '"')
            except ValueError:
                pass
        deals.append(
            {
                "url": f"https://www.noon.com/egypt-en/{m.group('url')}/{m.group('sku')}/p/",
                "title": name,
                "merchant": "noon",
                "price": sale,
                "old_price": price,
                "discount_pct": round((1 - sale / price) * 100),
            }
        )
    return deals


def parse_amazon(html):
    soup = BeautifulSoup(html, "html.parser")
    deals = []
    for it in soup.select('div[data-component-type="s-search-result"]'):
        asin = it.get("data-asin")
        t = it.select_one("h2")
        p = it.select_one("span.a-price:not(.a-text-price) span.a-offscreen")
        o = it.select_one("span.a-price.a-text-price span.a-offscreen")
        if not (asin and t and p and o):
            continue
        price, old = parse_price(p.get_text()), parse_price(o.get_text())
        if not price or not old or price >= old:
            continue
        deals.append(
            {
                "url": f"https://www.amazon.eg/dp/{asin}",
                "title": t.get_text(strip=True),
                "merchant": "amazon",
                "price": price,
                "old_price": old,
                "discount_pct": round((1 - price / old) * 100),
            }
        )
    return deals


def iter_deal_batches(cfg):
    if os.environ.get("DEALS_BOT_MODE") != "direct":
        for source in cfg["sources"]:
            html = fetch_html(source, cfg)
            if html:
                yield parse_cards(html)
        return
    from urllib.parse import quote_plus

    for q in QUERIES:
        for site, parser, url in (
            ("noon", parse_noon, f"https://www.noon.com/egypt-en/search/?q={quote_plus(q)}&sort%5Bby%5D=popularity&sort%5Bdir%5D=desc"),
            ("amazon", parse_amazon, f"https://www.amazon.eg/s?k={quote_plus(q)}"),
        ):
            html = _http_get(url)
            if html:
                batch = parser(html)
                print(f"  {site} / {q}: {len(batch)} منتج بخصم")
                yield batch
            time.sleep(1)



# ---------------- تيليجرام ----------------


def _sanitize(cfg, text):
    """يمسح التوكن من أي رسالة خطأ قبل ما تتطبع."""
    token = cfg.get("telegram_bot_token") or ""
    return text.replace(token, "***") if token else text


def tg_api(cfg, method, retries=4, **params):
    """ينادي تيليجرام مع إعادة محاولة بتأخير متزايد. مبيرميش استثناء أبدًا."""
    token = cfg["telegram_bot_token"]
    url = f"https://api.telegram.org/bot{token}/{method}"
    delay = 5
    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(url, json=params, timeout=30, proxies=proxy_dict(cfg))
            data = resp.json()
            if not data.get("ok"):
                print(_sanitize(cfg, f"خطأ من تيليجرام ({method}): {data}"))
            return data
        except Exception as exc:  # noqa: BLE001
            if attempt == retries:
                print(
                    _sanitize(
                        cfg,
                        f"فشل الاتصال بتيليجرام ({method}) بعد {retries} محاولات: "
                        f"{type(exc).__name__}: {exc}",
                    )
                )
                return {"ok": False}
            time.sleep(delay)
            delay = min(delay * 3, 90)


def discover_chat_id(cfg):
    """يلاقي الشات بتاعك من آخر رسالة بعتها للبوت."""
    data = tg_api(cfg, "getUpdates")
    for update in reversed(data.get("result", [])):
        msg = update.get("message") or update.get("channel_post")
        if msg and msg.get("chat"):
            chat_id = str(msg["chat"]["id"])
            cfg["telegram_chat_id"] = chat_id
            save_config(cfg)
            print(f"اتسجّل الشات: {chat_id}")
            return chat_id
    return None


def send_alert(cfg, deal, effective_pct):
    merchant = MERCHANT_NAMES.get(deal["merchant"], deal["merchant"] or "غير معروف")
    lines = [
        f"🔥 خصم {effective_pct}% — {merchant}",
        "",
        deal["title"][:200],
        "",
    ]
    if deal["old_price"]:
        lines.append(f"السعر قبل: {deal['old_price']:,.0f} جنيه")
    lines.append(f"السعر دلوقتي: {deal['price']:,.2f} جنيه")
    lines.append("")
    lines.append(deal["url"])
    tg_api(
        cfg,
        "sendMessage",
        chat_id=cfg["telegram_chat_id"],
        text="\n".join(lines),
        disable_web_page_preview=False,
    )


# ---------------- المنطق الرئيسي ----------------


def check_once(cfg, conn, verbose=True):
    now = datetime.now(timezone.utc).isoformat()
    found = 0
    alerted = 0
    for deals in iter_deal_batches(cfg):
        found += len(deals)
        for deal in deals:
            row = conn.execute(
                "SELECT max_price, last_alerted_price FROM products WHERE url = ?",
                (deal["url"],),
            ).fetchone()
            if row:
                max_price = max(row[0] or 0, deal["old_price"] or 0, deal["price"])
                conn.execute(
                    "UPDATE products SET last_seen=?, max_price=?, last_price=? WHERE url=?",
                    (now, max_price, deal["price"], deal["url"]),
                )
            else:
                max_price = deal["old_price"] or deal["price"]
                conn.execute(
                    "INSERT INTO products VALUES (?,?,?,?,?,?,?,NULL)",
                    (
                        deal["url"],
                        deal["title"],
                        deal["merchant"],
                        now,
                        now,
                        max_price,
                        deal["price"],
                    ),
                )

            # الخصم الحقيقي: النسبة اللي كان بكام حسبها من تاريخ السعر،
            # أو مقارنة بأعلى سعر شفناه إحنا للمنتج
            kanbkam_pct = deal["discount_pct"] or 0
            own_pct = 0
            if max_price and deal["price"] < max_price:
                own_pct = round((1 - deal["price"] / max_price) * 100)
            effective_pct = max(kanbkam_pct, own_pct)

            already = row[1] if row else None
            should_alert = (
                effective_pct >= cfg["min_discount"]
                and alerted < MAX_ALERTS_PER_RUN
                and deal["price"] > 0
                and (already is None or deal["price"] < already * 0.95)
            )
            if should_alert:
                send_alert(cfg, deal, effective_pct)
                conn.execute(
                    "UPDATE products SET last_alerted_price=? WHERE url=?",
                    (deal["price"], deal["url"]),
                )
                alerted += 1
                if verbose:
                    print(f"  تنبيه: {deal['title'][:60]} ({effective_pct}%)")
    conn.commit()
    if verbose:
        print(f"[{now[:16]}] اتفحص {found} منتج — اتبعت {alerted} تنبيه")
    return found, alerted


def main():
    parser = argparse.ArgumentParser(description="بوت تنبيهات الخصومات الكبيرة")
    parser.add_argument("--once", action="store_true", help="فحصة واحدة بس (لـ cron)")
    args = parser.parse_args()

    cfg = load_config()
    if not cfg["telegram_bot_token"]:
        print("حط telegram_bot_token في config.json الأول (من @BotFather).")
        sys.exit(1)

    # فحص الاتصال بتيليجرام قبل أي حاجة
    me = tg_api(cfg, "getMe", retries=2)
    if not me.get("ok"):
        print(
            "\nمش قادر أوصل لـ api.telegram.org من الجهاز ده.\n"
            "المشكلة غالبًا من الشبكة أو الفايروول، مش من البوت. جرّب بالترتيب:\n"
            "  1. شغّل VPN وجرّب تاني.\n"
            "  2. أو لو عندك بروكسي: حطه في config.json تحت \"proxy\" "
            "(مثال: \"http://127.0.0.1:8080\") أو في متغير البيئة DEALS_BOT_PROXY.\n"
            "  3. غيّر الـ DNS بتاع ويندوز لـ 1.1.1.1 و 8.8.8.8.\n"
            "  4. جرّب شبكة تانية (هوت سبوت من الموبايل).\n"
            "  5. لو عندك انتي فيروس أو فايروول، وقّفه مؤقتًا وجرّب.\n"
        )
        sys.exit(1)
    print(f"التوكن سليم — البوت: @{me['result'].get('username')}")
    if not cfg["telegram_chat_id"]:
        print("بدوّر على الشات بتاعك... ابعت /start للبوت من تيليجرام لو لسه.")
        if not discover_chat_id(cfg):
            print("ملقتش رسايل. ابعت أي رسالة للبوت من تيليجرام وجرّب تاني.")
            sys.exit(1)

    conn = init_db()

    if args.once:
        if os.environ.get("DEALS_BOT_NOTIFY_START") == "1":
            tg_api(
                cfg,
                "sendMessage",
                chat_id=cfg["telegram_chat_id"],
                text="✅ بوت العروض اتنقل لسيرفر سحابي (GitHub Actions) وبيشتغل لوحده، من غير اللاب.",
            )
        found, _alerted = check_once(cfg, conn)
        if found == 0:
            print("مفيش ولا منتج اتسحب، الفحصة فشلت.")
            sys.exit(2)
        return

    # تأكيد إن كل حاجة شغالة
    tg_api(
        cfg,
        "sendMessage",
        chat_id=cfg["telegram_chat_id"],
        text=(
            "✅ بوت العروض شغال. هراقب نون وأمازون مصر وأبعتلك أي خصم حقيقي "
            f"{cfg['min_discount']}% أو أكتر."
        ),
    )
    interval = max(5, int(cfg["check_interval_minutes"])) * 60
    while True:
        try:
            check_once(cfg, conn)
        except Exception as exc:  # noqa: BLE001
            print(f"خطأ في الفحصة: {exc}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
