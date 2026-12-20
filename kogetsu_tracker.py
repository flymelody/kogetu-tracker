#!/usr/bin/env python3
"""
Availability tracker for 秀峰閣 湖月 on d-reserve.jp.

Setup (once):
    pip install playwright
    playwright install chromium

Run:
    python kogetsu_tracker.py              # check once (default check-in 2027-04-22)
    python kogetsu_tracker.py --date 2027-05-03   # search a different check-in date
    python kogetsu_tracker.py --every 30   # check every 30 minutes until Ctrl+C
    python kogetsu_tracker.py --debug      # also save raw page text + JSON responses

Each check appends to availability_log.csv and alerts you when a room/date
changes to ○ (available) or △ (almost full), or when a ×  becomes open again.

Optional phone alerts: install the free ntfy app, subscribe to a private topic
name, and set NTFY_TOPIC below.
"""
import argparse
import csv
import json
import platform
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

# ---------------- settings ----------------
DEFAULT_DATE = "2027-04-22"   # check-in date used when --date is not given
URL_TEMPLATE = (
    "https://d-reserve.jp/calendar?hotelCode=0000001834&ci={ci}"
    "&lt001=0_1_2_3_4_6&lnum001=2_0_0_0_0_0&sortKeyOrder=0"
)
NTFY_TOPIC = ""            # e.g. "my-kogetsu-alerts-8431" (leave empty to skip)
ALERT_ON = {"○", "△"}      # statuses that trigger an alert when newly reached
# ------------------------------------------

HERE = Path(__file__).resolve().parent
DEBUG_DIR = HERE / "debug"

STATUS_MAP = {"〇": "○", "○": "○", "◯": "○", "△": "△", "×": "×", "✕": "×", "―": "―", "－": "―", "ー": "―"}
STATUS_RE = re.compile(r"^[〇○◯△×✕―－ー]$")
DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})$|^(\d{1,2})月(\d{1,2})日$")
ROOM_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?\s*平米$")
PRICE_RE = re.compile(r"^[￥¥]\s*([\d,]+)")


def parse_date(value: str) -> str:
    """Accept YYYY-MM-DD, YYYY/MM/DD or YYYYMMDD; return YYYYMMDD."""
    try:
        return datetime.strptime(re.sub(r"[-/]", "", value), "%Y%m%d").strftime("%Y%m%d")
    except ValueError:
        sys.exit(f"Invalid date '{value}'. Use YYYY-MM-DD, e.g. 2027-04-22.")


def fetch(url: str, debug: bool, ci: str):
    """Load the page in a headless browser; return (visible text, json responses)."""
    from playwright.sync_api import sync_playwright
    json_bodies = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(locale="ja-JP")

        def on_response(resp):
            try:
                if "json" in (resp.headers.get("content-type") or ""):
                    json_bodies.append({"url": resp.url, "body": resp.json()})
            except Exception:
                pass

        page.on("response", on_response)
        page.goto(url, wait_until="networkidle", timeout=60000)
        # wait for the "searching" state to clear and the calendar to render
        page.wait_for_timeout(4000)
        text = page.inner_text("body")
        browser.close()

    if debug:
        DEBUG_DIR.mkdir(exist_ok=True)
        stamp = f"{ci}_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        (DEBUG_DIR / f"{stamp}_page.txt").write_text(text, encoding="utf-8")
        (DEBUG_DIR / f"{stamp}_json.json").write_text(
            json.dumps(json_bodies, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return text, json_bodies


def parse(text: str):
    """
    Best-effort parse of the rendered calendar text into
    {(room, date_label): (status, price)}.
    Layout assumed: a header of dates, then per room: name, 'NN 平米',
    then one cell per date (status symbol, optional price).
    Run once with --debug and check debug/*_page.txt if results look wrong.
    """
    lines = [l.strip() for l in text.splitlines() if l.strip()]

    dates = []
    for l in lines:
        m = DATE_RE.match(l)
        if m:
            mo, d = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
            label = f"{int(mo)}/{int(d)}"
            if label not in dates:
                dates.append(label)

    # A room starts at a name line followed by a smoking-policy line (禁煙/喫煙),
    # then the bed type, then one status cell per date column.
    room_idx = [i for i in range(len(lines) - 1) if lines[i + 1] in ("禁煙", "喫煙")]
    footer = next((i for i, l in enumerate(lines) if l.startswith("TEL")), len(lines))
    ends = room_idx[1:] + [max(footer - 1, room_idx[-1] + 3) if room_idx else 0]

    results = {}
    for start_i, end_i in zip(room_idx, ends):
        room = lines[start_i]
        cells = []
        j = start_i + 3  # skip name, smoking line, bed type
        while j < end_i:
            if STATUS_RE.match(lines[j]):
                status = STATUS_MAP[lines[j]]
                price = ""
                if j + 1 < end_i:
                    m = PRICE_RE.match(lines[j + 1])
                    if m:
                        price = m.group(1).replace(",", "")
                cells.append((status, price))
            j += 1
        for k, (status, price) in enumerate(cells):
            label = dates[k] if k < len(dates) else f"col{k + 1}"
            results[(room, label)] = (status, price)
    return results


def notify(title: str, message: str, url: str):
    print(f"\n*** {title}\n{message}\n")
    system = platform.system()
    try:
        if system == "Darwin":
            subprocess.run(
                ["osascript", "-e", f'display notification "{message}" with title "{title}"'],
                check=False,
            )
        elif system == "Linux":
            subprocess.run(["notify-send", title, message], check=False)
    except Exception:
        pass
    if NTFY_TOPIC:
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{NTFY_TOPIC}",
                data=message.encode("utf-8"),
                headers={"Title": title.encode("utf-8").decode("latin-1", "ignore") or "Kogetsu",
                         "Click": url},
            )
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            print("ntfy failed:", e)


def check(debug: bool, ci: str):
    url = URL_TEMPLATE.format(ci=ci)
    log_path = HERE / f"availability_log_{ci}.csv"
    state_path = HERE / f"last_state_{ci}.json"
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    text, _ = fetch(url, debug, ci)
    current = parse(text)

    if not current:
        print(f"[{now}] ({ci}) Could not parse any rooms. Re-run with --debug and check debug/*_page.txt.")
        return

    prev = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    new_log = not log_path.exists()
    alerts = []

    with log_path.open("a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new_log:
            w.writerow(["checked_at", "room", "date", "status", "price_jpy"])
        for (room, date), (status, price) in sorted(current.items()):
            w.writerow([now, room, date, status, price])
            key = f"{room}|{date}"
            old = prev.get(key, {}).get("status")
            if status in ALERT_ON and old != status:
                price_txt = f" from ¥{int(price):,}" if price else ""
                alerts.append(f"{room} – {date}: {old or 'new'} → {status}{price_txt}")

    state_path.write_text(
        json.dumps(
            {f"{r}|{d}": {"status": s, "price": p} for (r, d), (s, p) in current.items()},
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )

    open_count = sum(1 for s, _ in current.values() if s in ALERT_ON)
    print(f"[{now}] check-in {ci}: {len(current)} room/date cells checked, {open_count} open or nearly open.")
    if alerts and prev:  # skip alert flood on the very first run
        notify(f"湖月 availability change (check-in {ci})", "\n".join(alerts[:8]), url)
    elif alerts:
        print("First run baseline (no alert sent):\n  " + "\n  ".join(alerts))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--every", type=int, default=0, help="repeat every N minutes")
    ap.add_argument("--debug", action="store_true", help="save raw page text and JSON")
    ap.add_argument("--date", default=DEFAULT_DATE,
                    help="check-in date to search, YYYY-MM-DD (default: %(default)s)")
    args = ap.parse_args()
    ci = parse_date(args.date)

    while True:
        try:
            check(args.debug, ci)
        except Exception as e:
            print("Check failed:", e)
        if not args.every:
            break
        time.sleep(args.every * 60)


if __name__ == "__main__":
    main()
