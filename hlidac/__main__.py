import argparse
import imaplib
import os
import shutil
import sys
import tempfile
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import mailbox, report, sites
from .db import Store
from .models import PORTAL_NAMES


def read_site(store: Store, config: dict, name: str, now: datetime) -> str | None:
    listings, error = sites.fetch(name, store.known_ids(name), config)
    for listing in listings:
        store.upsert(listing, now)
    store.add_run(name, now, len(listings), error)
    print(f"{PORTAL_NAMES[name]}: {len(listings)} nabídek{f' (chyba: {error})' if error else ''}")
    return f"{PORTAL_NAMES[name]} se nepodařilo celé načíst: {error}" if error else None


def collect(store: Store, config: dict, user: str | None, password: str | None, now: datetime) -> list[str]:
    problems = [read_site(store, config, name, now) for name in sites.sources(config)]
    problems = [problem for problem in problems if problem]

    if not (user and password):
        return problems + ["Schránka nebyla přečtena (chybí přihlašovací údaje)."]
    try:
        alerts = mailbox.read_alerts(user, password, store.is_processed)
    except (OSError, imaplib.IMAP4.error) as failure:
        print(f"Schránka: chyba {type(failure).__name__}")
        return problems + ["Schránku s upozorněními se nepodařilo přečíst."]

    for listing in alerts.listings:
        store.upsert(listing, now)
    for message_id in alerts.message_ids:
        store.mark_processed(message_id)
    for portal, count in alerts.delivered.items():
        store.add_run(portal, now, count)
    print(f"Schránka: {sum(alerts.delivered.values())} upozornění, {len(alerts.listings)} nabídek")

    for portal, count in alerts.unreadable.items():
        problems.append(f"{PORTAL_NAMES[portal]}: upozornění se nepodařilo přečíst ({count}), "
                        "podívej se do schránky.")
    if alerts.unknown_senders:
        problems.append("Ve složce hlidac jsou zprávy od neznámých odesílatelů: "
                        + ", ".join(sorted(alerts.unknown_senders)))
    for portal in config["watchdog_portals"]:
        last = store.last_delivery(portal)
        if last is None:
            problems.append(f"{PORTAL_NAMES[portal]}: zatím nepřišlo žádné upozornění.")
        elif now - last > timedelta(days=config["silent_days"]):
            problems.append(f"{PORTAL_NAMES[portal]}: upozornění nepřišlo od {last:%d. %m.}")
    return problems


def apply_age_limit(store: Store, config: dict, now: datetime, get=sites.download):
    blocked = set()
    for count, ad in enumerate(store.undated_new_ads(sites.DETAIL_DATES)):
        if ad["portal"] in blocked:
            continue
        if count:
            time.sleep(config["request_delay_seconds"])
        try:
            published = sites.DETAIL_DATES[ad["portal"]](get(ad["url"]))
        except (OSError, ValueError):
            blocked.add(ad["portal"])
            continue
        if published:
            store.set_published(ad["id"], published)
    store.drop_new_older_than((now - timedelta(days=config["max_age_days"])).date().isoformat())


def main() -> int:
    parser = argparse.ArgumentParser(prog="hlidac")
    parser.add_argument("--dry-run", action="store_true", help="nic neodesílat a neukládat")
    parser.add_argument("--only-bazos", action="store_true", help="jen uložit novinky z Bazoše, neodesílat")
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--db", default="data/hlidac.db")
    args = parser.parse_args()

    config = tomllib.loads(Path(args.config).read_text(encoding="utf-8"))
    user = os.environ.get("SEZNAM_USER")
    password = os.environ.get("SEZNAM_APP_PASSWORD")
    recipient = os.environ.get("RECIPIENT_EMAIL")
    if not (args.dry_run or args.only_bazos) and not (user and password and recipient):
        print("Chybí SEZNAM_USER, SEZNAM_APP_PASSWORD nebo RECIPIENT_EMAIL.", file=sys.stderr)
        return 2

    database = Path(args.db)
    database.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)

    if args.only_bazos:
        store = Store(database, config)
        try:
            read_site(store, config, "bazos", now)
        finally:
            store.close()
        return 0

    with tempfile.TemporaryDirectory() as scratch:
        if args.dry_run:
            working = Path(scratch) / "dry.db"
            if database.exists():
                shutil.copy(database, working)
        else:
            working = database
        store = Store(working, config)
        try:
            problems = collect(store, config, user, password, now)
            apply_age_limit(store, config, now)
            items = store.pending()
            text, html = report.build(items, problems, config)
            matches = sum(item["status"] == "match" for item in items)
            print(f"Do přehledu: {matches} vyhovujících, {len(items) - matches} k ruční kontrole")
            if args.dry_run:
                preview = database.parent / "preview.html"
                preview.write_text(f'<meta charset="utf-8">{html}', encoding="utf-8")
                print(f"Náhled: {preview}")
            else:
                report.send(user, password, recipient, text, html)
                store.mark_reported([item["id"] for item in items], now)
                print("E-mail odeslán.")
        finally:
            store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
