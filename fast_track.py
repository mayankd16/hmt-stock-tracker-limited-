import concurrent.futures
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

# Edit these exact URLs to the 2-3 watches you want to track on www.hmtwatches.in
WATCH_URLS = [
    "https://www.hmtwatches.in/product-1039-hmt-sangam-mgss-05-maroon",
    "https://www.hmtwatches.in/product-1098-hmt-kohinoor-quartz-b1-maroon",
    "https://hmtwatches.in/product-1268-hmt-kohinoor-quartz-b1-maroon-black-strap",
    "https://hmtwatches.in/product-1271-hmt-kohinoor-quartz-b1-maroon-lbs",
    "https://www.hmtwatches.in/product-194-hmt-stellar-dasl-01-white",
]

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
USER_AGENT = "HMTStockTracker/1.0"
FAILURE_ALERT_AFTER = 3
REQUEST_TIMEOUT = 15


def now_ist():
    return datetime.now(IST).strftime("%d %b %Y %H:%M:%S IST")


def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID.")
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        timeout=REQUEST_TIMEOUT,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Telegram HTTP {resp.status_code}: {resp.text[:200]}")


def fetch_html(url):
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    host = urlsplit(url).hostname
    session.cookies.set("hmt_ok", "1", domain=host, path="/")

    resp = session.get(url, timeout=REQUEST_TIMEOUT)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")

    if "hmt_ok=" in resp.text and "location.reload()" in resp.text:
        match = re.search(r'document\.cookie\s*=\s*["\'](hmt_ok)=([^;"\']+)', resp.text)
        if match:
            session.cookies.set(match.group(1), match.group(2), domain=host, path="/")
            resp = session.get(url, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code} after cookie")

    if "/product-" not in urlsplit(resp.url).path and "/product_overview" not in urlsplit(resp.url).path:
        raise RuntimeError(f"Redirected away from product page: {resp.url}")

    return resp.text


def parse_watch(html, url):
    if "hmt_ok=" in html and "location.reload()" in html:
        raise RuntimeError("Blocked by hmt_ok JavaScript gate")

    soup = BeautifulSoup(html, "html.parser")
    pid_match = re.search(r"/product-(\d+)-", urlsplit(url).path)
    pid = pid_match.group(1) if pid_match else url

    h1 = soup.select_one("h1")
    name = h1.get_text(" ", strip=True) if h1 else (
        soup.title.get_text(" ", strip=True) if soup.title else url
    )

    for junk in soup.select('footer, .modal, [id*="quickview" i], [id*="quick-view" i]'):
        junk.decompose()

    scope = soup.select_one(
        ".product-details, .product-detail, .product-view, .product-essential, main"
    ) or soup

    price_el = scope.select_one(".price, .product-price, .regular-price, .special-price") or soup.select_one(
        ".price, .product-price"
    )
    price_text = price_el.get_text(" ", strip=True) if price_el else ""
    price_match = re.search(r"(?:₹|Rs\.?|INR)\s*([\d,]+(?:\.\d{1,2})?)", price_text, re.I)
    price = f"INR {price_match.group(1)}" if price_match else "N/A"

    buttons = scope.select(".action a, .action button")
    if not buttons and scope is not soup:
        buttons = soup.select(".action a, .action button")

    purchase = False
    for control in buttons:
        text = control.get_text(" ", strip=True).lower()
        code = control.get("onclick") or ""
        classes = control.get("class", [])
        matches_legacy = bool(
            re.search(
                rf'\b(?:add_cart|update_product_details_cart)\(\s*[\'"]?{re.escape(pid)}\b',
                code,
            )
        )
        matches_current = "update_cart_product" in classes
        if ("add to cart" in text or "buy now" in text) and (matches_legacy or matches_current):
            if (
                not control.has_attr("disabled")
                and control.get("aria-disabled") != "true"
                and "disabled" not in classes
            ):
                purchase = True

    vote_el = scope.select_one(".vote") or soup.select_one(".vote")
    vote_text = vote_el.get_text(" ", strip=True).lower() if vote_el else ""
    unavailable = any(
        phrase in vote_text for phrase in ("out of stock", "sold out", "currently unavailable")
    )
    if not unavailable and not purchase:
        stock_text = " ".join(
            el.get_text(" ", strip=True).lower()
            for el in soup.select(".availability, .stock, .out-of-stock, .product-stock")
        )
        unavailable = any(
            phrase in stock_text for phrase in ("out of stock", "sold out", "currently unavailable")
        )

    if purchase and not unavailable:
        status = "in_stock"
    elif unavailable and not purchase:
        status = "out_of_stock"
    else:
        status = "unknown"

    return {"id": pid, "url": url, "name": name, "price": price, "status": status}


def check_url(url):
    return parse_watch(fetch_html(url), url)


def load_state(path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write_summary(lines):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def main():
    mode = os.environ.get("MODE", "dry-run").strip()
    state_path = Path(os.environ.get("STATE_FILE", "fast_state.json"))

    if mode == "test-notification":
        send_telegram(f"HMT fast tracker test notification\n{now_ist()}")
        print("Sent test notification.")
        return

    started = time.monotonic()
    old_state = load_state(state_path)
    new_state = {}
    results = {}
    errors = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(WATCH_URLS))) as pool:
        future_map = {pool.submit(check_url, url): url for url in WATCH_URLS}
        for future in concurrent.futures.as_completed(future_map):
            url = future_map[future]
            try:
                results[url] = future.result()
            except Exception as exc:
                errors[url] = str(exc)

    alerts_sent = 0
    summary = [f"### HMT Fast Tracker ({mode}) — {now_ist()}", ""]

    for url in WATCH_URLS:
        prev = old_state.get(url, {})
        if url in results:
            item = results[url]
            prev_status = prev.get("status")
            status = item["status"]
            new_state[url] = {
                "status": status,
                "name": item["name"],
                "price": item["price"],
                "failures": 0,
                "failure_alerted": False,
            }
            tag = ""
            if status == "in_stock" and prev_status != "in_stock":
                msg = (
                    f"IN STOCK: {item['name']}\n"
                    f"Price: {item['price']}\n"
                    f"{now_ist()}\n"
                    f"{url}"
                )
                if mode == "scan":
                    send_telegram(msg)
                    alerts_sent += 1
                    tag = " [ALERT SENT]"
                else:
                    tag = " [WOULD ALERT]"
            summary.append(f"- **{status.upper()}** — {item['name']} ({item['price']}){tag} — {url}")
            print(f"{status.upper():12} {item['name']} ({item['price']}){tag}")
        else:
            err = errors[url]
            failures = int(prev.get("failures", 0)) + 1
            failure_alerted = bool(prev.get("failure_alerted", False))
            if mode == "scan" and failures >= FAILURE_ALERT_AFTER and not failure_alerted:
                send_telegram(
                    f"HMT fast tracker failed {failures} times for:\n{url}\nError: {err}\n{now_ist()}"
                )
                failure_alerted = True
            new_state[url] = {
                "status": prev.get("status", "unknown"),
                "name": prev.get("name", url),
                "price": prev.get("price", "N/A"),
                "failures": failures,
                "failure_alerted": failure_alerted,
            }
            summary.append(f"- **ERROR** ({failures}x) — {err} — {url}")
            print(f"ERROR        {url} -> {err}")

    elapsed = time.monotonic() - started
    summary.extend(["", f"Elapsed: **{elapsed:.2f}s** | Alerts sent: **{alerts_sent}**"])
    write_summary(summary)
    print(f"Done in {elapsed:.2f}s (alerts={alerts_sent}, errors={len(errors)})")

    if mode == "scan":
        if not state_path.exists() or json.dumps(old_state, sort_keys=True) != json.dumps(new_state, sort_keys=True):
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(new_state, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
