import sqlite3
from dataclasses import fields, replace
from datetime import datetime, timedelta

from .filtering import classify, district
from .models import Listing

SCHEMA = """
CREATE TABLE IF NOT EXISTS flats (
    id INTEGER PRIMARY KEY,
    street TEXT, district TEXT, disposition TEXT, area REAL
);
CREATE TABLE IF NOT EXISTS ads (
    id INTEGER PRIMARY KEY,
    flat_id INTEGER NOT NULL REFERENCES flats(id),
    portal TEXT NOT NULL, portal_id TEXT NOT NULL, url TEXT NOT NULL,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    price INTEGER, fees INTEGER, price_excludes_fees INTEGER NOT NULL,
    area REAL, disposition TEXT, locality TEXT, title TEXT, image_url TEXT,
    balcony INTEGER, roommate INTEGER NOT NULL, reserved INTEGER NOT NULL, published TEXT,
    status TEXT NOT NULL, notes TEXT NOT NULL,
    report TEXT, previous_price INTEGER, reported_at TEXT,
    UNIQUE (portal, portal_id)
);
CREATE TABLE IF NOT EXISTS price_history (
    ad_id INTEGER NOT NULL REFERENCES ads(id), seen_at TEXT NOT NULL, price INTEGER, fees INTEGER
);
CREATE TABLE IF NOT EXISTS processed_messages (message_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS source_runs (
    source TEXT NOT NULL, run_at TEXT NOT NULL, count INTEGER NOT NULL, error TEXT
);
"""

LISTING_COLUMNS = [f.name for f in fields(Listing)]


def _street(locality: str | None) -> str | None:
    if not locality or "," not in locality:
        return None
    first = locality.split(",")[0].strip().casefold()
    return None if first.startswith("praha") else first


class Store:
    def __init__(self, path, config: dict):
        self.config = config
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.commit()
        self.db.close()

    def known_ids(self, portal: str) -> set[str]:
        rows = self.db.execute("SELECT portal_id FROM ads WHERE portal = ?", (portal,))
        return {row[0] for row in rows}

    def upsert(self, listing: Listing, now: datetime):
        old = self.db.execute(
            "SELECT * FROM ads WHERE portal = ? AND portal_id = ?", (listing.portal, listing.portal_id)
        ).fetchone()
        if old:
            self._update(old, listing, now)
        else:
            self._insert(listing, now)

    def _is_stale(self, last_seen: str, now: datetime) -> bool:
        return now - datetime.fromisoformat(last_seen) >= timedelta(days=self.config["relist_days"])

    def _history(self, ad_id: int, listing: Listing, now: datetime):
        self.db.execute(
            "INSERT INTO price_history VALUES (?, ?, ?, ?)",
            (ad_id, now.isoformat(), listing.price, listing.fees),
        )

    def _update(self, old, listing: Listing, now: datetime):
        # A source may omit a value it delivered earlier; keep the known one.
        missing = {
            name: old[name]
            for name in ("price", "fees", "area", "disposition", "locality", "title", "image_url", "balcony",
                         "published")
            if getattr(listing, name) is None
        }
        if listing.price is None:
            missing["price_excludes_fees"] = bool(old["price_excludes_fees"])
        listing = replace(listing, **missing)
        status, notes = classify(listing, self.config)
        changed = old["price"] is not None and listing.price != old["price"]

        report = old["report"]
        if status == "rejected":
            report = None
        elif self._is_stale(old["last_seen"], now):
            report = "relisted"
        elif changed:
            report = report or "price"
        elif old["status"] == "rejected":
            report = "new"

        values = {name: getattr(listing, name) for name in LISTING_COLUMNS}
        values.update(
            status=status,
            notes="; ".join(notes),
            report=report,
            previous_price=old["price"] if changed else old["previous_price"],
            last_seen=now.isoformat(),
        )
        assignments = ", ".join(f"{name} = :{name}" for name in values)
        self.db.execute(f"UPDATE ads SET {assignments} WHERE id = :id", {**values, "id": old["id"]})
        if changed:
            self._history(old["id"], listing, now)

    def _find_flat(self, listing: Listing, now: datetime) -> tuple[int | None, str | None]:
        """Return (certain flat id, URL of a merely similar ad)."""
        area_district = district(listing.locality, self.config)
        if not (listing.disposition and listing.area and area_district):
            return None, None
        rows = self.db.execute(
            "SELECT a.*, f.street AS street FROM ads a JOIN flats f ON f.id = a.flat_id "
            "WHERE f.disposition = ? AND f.district = ? AND ABS(f.area - ?) <= 1",
            (listing.disposition, area_district, listing.area),
        ).fetchall()
        street = _street(listing.locality)
        similar = None
        for row in rows:
            if listing.price and row["price"] and abs(listing.price - row["price"]) > 0.1 * row["price"]:
                continue
            if street and row["street"]:
                if street != row["street"]:
                    continue
                # Two live ads on one portal are usually two units in the same house.
                if row["portal"] != listing.portal or self._is_stale(row["last_seen"], now):
                    return row["flat_id"], None
            similar = row["url"]
        return None, similar

    def _insert(self, listing: Listing, now: datetime):
        status, notes = classify(listing, self.config)
        flat_id, similar = self._find_flat(listing, now)
        report, previous_price = "new", None
        if flat_id is None:
            flat_id = self.db.execute(
                "INSERT INTO flats (street, district, disposition, area) VALUES (?, ?, ?, ?)",
                (_street(listing.locality), district(listing.locality, self.config),
                 listing.disposition, listing.area),
            ).lastrowid
            if similar:
                notes.append(f"možná stejný byt: {similar}")
        else:
            others = self.db.execute(
                "SELECT * FROM ads WHERE flat_id = ? ORDER BY last_seen DESC", (flat_id,)
            ).fetchall()
            if all(self._is_stale(row["last_seen"], now) for row in others):
                report = "relisted"
                if others[0]["price"] != listing.price:
                    previous_price = others[0]["price"]
            elif any(row["status"] != "rejected" for row in others):
                report = None
        if status == "rejected":
            report = None

        values = {name: getattr(listing, name) for name in LISTING_COLUMNS}
        values.update(
            flat_id=flat_id, status=status, notes="; ".join(notes), report=report,
            previous_price=previous_price, first_seen=now.isoformat(), last_seen=now.isoformat(),
        )
        columns = ", ".join(values)
        placeholders = ", ".join(f":{name}" for name in values)
        ad_id = self.db.execute(f"INSERT INTO ads ({columns}) VALUES ({placeholders})", values).lastrowid
        self._history(ad_id, listing, now)

    def undated_new_ads(self, portals) -> list[sqlite3.Row]:
        rows = self.db.execute("SELECT id, portal, url FROM ads WHERE report = 'new' AND published IS NULL")
        return [row for row in rows if row["portal"] in portals]

    def set_published(self, ad_id: int, published: str):
        self.db.execute("UPDATE ads SET published = ? WHERE id = ?", (published, ad_id))

    def drop_new_older_than(self, cutoff: str):
        # Unknown dates stay; price changes of older ads are still worth reporting.
        self.db.execute("UPDATE ads SET report = NULL WHERE report = 'new' AND published < ?", (cutoff,))

    def pending(self) -> list[dict]:
        result = []
        for row in self.db.execute("SELECT * FROM ads WHERE report IS NOT NULL ORDER BY first_seen, id"):
            item = dict(row)
            item["also"] = [
                (other["portal"], other["url"])
                for other in self.db.execute(
                    "SELECT portal, url FROM ads WHERE flat_id = ? AND id != ?", (row["flat_id"], row["id"])
                )
            ]
            result.append(item)
        return result

    def mark_reported(self, ad_ids: list[int], now: datetime):
        self.db.executemany(
            "UPDATE ads SET report = NULL, previous_price = NULL, reported_at = ? WHERE id = ?",
            [(now.isoformat(), ad_id) for ad_id in ad_ids],
        )

    def is_processed(self, message_id: str) -> bool:
        query = "SELECT 1 FROM processed_messages WHERE message_id = ?"
        return self.db.execute(query, (message_id,)).fetchone() is not None

    def mark_processed(self, message_id: str):
        self.db.execute("INSERT OR IGNORE INTO processed_messages VALUES (?)", (message_id,))

    def add_run(self, source: str, now: datetime, count: int, error: str | None = None):
        self.db.execute("INSERT INTO source_runs VALUES (?, ?, ?, ?)", (source, now.isoformat(), count, error))

    def last_delivery(self, source: str) -> datetime | None:
        row = self.db.execute(
            "SELECT MAX(run_at) FROM source_runs WHERE source = ? AND count > 0", (source,)
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row[0] else None
