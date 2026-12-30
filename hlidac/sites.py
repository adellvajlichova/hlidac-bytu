"""Parsers and polite fetching for the portals that are read directly."""
import json
import re
import time
import urllib.request
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from datetime import date
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Callable
from urllib.parse import urljoin, urlsplit

from . import bezrealitky
from .models import Listing, SourceError

USER_AGENT = "hlidac-bytu/0.1 (osobni pouziti)"

Parser = Callable[[str, str], tuple[list[Listing], str | None]]


@dataclass
class Source:
    start_urls: list[str]
    parse: Parser
    # False where price changes of already known ads should be seen too.
    stop_when_known: bool = True


def _text(fragment: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _search(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.DOTALL)
    return match.group(1) if match else ""


def _amount(text: str) -> int | None:
    match = re.search(r"\d{1,3}(?:[ \u00a0.]\d{3})+|\d{4,6}", text)
    return int(re.sub(r"\D", "", match.group(0))) if match else None


def _area(text: str) -> float | None:
    match = re.search(r"(?<![\d.,])(\d{2,3}(?:[.,]\d+)?)\s?m(?:²|2\b)", text)
    return float(match.group(1).replace(",", ".")) if match else None


def _disposition(text: str) -> str | None:
    if re.search("garson", text, re.IGNORECASE):
        return "garsoniéra"
    match = re.search(r"(?<!\d)([1-9])\s?\+\s?(kk|1)(?!\d)", text, re.IGNORECASE)
    return f"{match.group(1)}+{match.group(2).lower()}" if match else None


def parse_reality(html: str, url: str) -> tuple[list[Listing], str | None]:
    listings = []
    for block in re.split(r'(?=<div class="xvypis )', html)[1:]:
        code = _search(r'<a href="([A-Z0-9]{3}-[A-Z0-9]{6})/', block)
        if not code:
            continue
        locality = _text(_search(r'<p class="vypisnaz">(.*?)</p>', block))
        facts = _text(_search(r'<p class="lokalita">(.*?)</p>', block))
        price = _text(_search(r'<p class="vypiscena">(.*?)</p>', block))
        listings.append(Listing(
            portal="reality",
            portal_id=code,
            url=f"https://www.reality.cz/pronajem/byty/Praha/{code}/",
            price=_amount(price) if "Kč/měs" in price else None,
            area=_area(facts),
            disposition=_disposition(facts),
            locality=locality or None,
            title=facts or None,
        ))
    following = _search(r'href="(\?g=[^"]+)"[^>]*>Dal', html)
    return listings, urljoin(url, following) if following else None


def parse_realitymix(html: str, url: str) -> tuple[list[Listing], str | None]:
    listings = []
    for block in html.split('<li class="w-full advert-item')[1:]:
        advert_id = _search(r'data-advert-id="(\d+)"', block)
        heading = _search(r"<h2[^>]*>(.*?)</h2>", block)
        link = _search(r'href="(https://realitymix\.cz/detail/[^"]+)"', heading)
        if not (advert_id and link):
            continue
        title = _text(heading)
        locality = _text(_search(r'<p class="text-sm sm:text-base text-slate-500">(.*?)</p>', block))
        # "Patočkova, Praha 6, Břevnov" -> the form used by the other portals.
        locality = re.sub(r"Praha(?: \d+)?, (?=\D)", "Praha - ", locality)
        price = _text(_search(r'<div class="text-xl font-extrabold[^"]*">(.*?)</div>', block))
        listings.append(Listing(
            portal="realitymix",
            portal_id=advert_id,
            url=link,
            price=_amount(price) if "Kč" in price and "m²" not in price else None,
            area=_area(title),
            disposition=_disposition(title),
            locality=locality or None,
            title=title,
            image_url=_search(r'src="(https://st\.realitymix\.cz/i/\d+/\d+/[^"]+)"', block) or None,
        ))
    following = _search(r'<link rel="next" href="([^"]+)"', html)
    return listings, urljoin(url, unescape(following)) if following else None


def _livendo_disposition(code: str) -> str | None:
    match = re.fullmatch(r"(one|two|three|four|five)Plus(Kitchenette|One)", code or "")
    if not match:
        return None
    rooms = ("one", "two", "three", "four", "five").index(match.group(1)) + 1
    return f"{rooms}+{'kk' if match.group(2) == 'Kitchenette' else '1'}"


def _value(amount) -> int | None:
    if isinstance(amount, dict):
        amount = amount.get("value")
    return int(amount) if isinstance(amount, (int, float)) and amount > 0 else None


def parse_livendo(html: str, url: str) -> tuple[list[Listing], str | None]:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', html, re.DOTALL)
    payload = "".join(json.loads(f'"{chunk}"') for chunk in chunks)
    start = payload.find('"offers":[')
    if start < 0:
        raise SourceError("stránka nemá očekávaná data (změna webu nebo kontrola přístupu)")
    offers = json.JSONDecoder().raw_decode(payload, start + len('"offers":'))[0]

    listings = []
    for offer in offers:
        village = (offer.get("village") or {}).get("title") or ""
        if offer.get("offerType") != "rent" or offer.get("propertyType") != "flat" or not village.startswith("Praha"):
            continue
        part = (offer.get("villagePart") or {}).get("title")
        street = (offer.get("street") or {}).get("title")
        locality = f"{village} - {part}" if part else village
        fees = _value(offer.get("monthlyFeesPrice"))
        photos = offer.get("photos") or []
        extras = set(offer.get("convenience") or [])
        listings.append(Listing(
            portal="livendo",
            portal_id=str(offer["id"]),
            url="https://livendo.cz" + urlsplit(offer["absoluteUrl"]).path,
            price=_value(offer.get("rentalPrice")),
            fees=fees,
            price_excludes_fees=fees is not None,
            area=offer.get("area") or None,
            disposition=_livendo_disposition(offer.get("disposition")),
            locality=f"{street}, {locality}" if street else locality,
            title=offer.get("title"),
            image_url=photos[0].get("path") if photos else None,
            balcony=True if extras & {"balcony", "terrace", "loggia"} else None,
            published=(offer.get("published") or "")[:10] or None,
        ))
    current = int(_search(r'"currentPage":(\d+)', payload) or 1)
    total = int(_search(r'"totalPages":(\d+)', payload) or 1)
    following = f"{url.split('?')[0]}?strana={current + 1}" if current < total else None
    return listings, following


def parse_bazos(feed: str, url: str, districts: list[str]) -> tuple[list[Listing], str | None]:
    # The feed is the newest ads of the whole real-estate section, so most items are dropped here.
    listings = []
    for item in ElementTree.fromstring(feed.encode("utf-8")).iter("item"):
        link = (item.findtext("link") or "").strip()
        ad_id = _search(r"^https://reality\.bazos\.cz/inzerat/(\d+)/", link)
        title, _, price = (item.findtext("title") or "").rpartition(":")
        description = item.findtext("description") or ""
        text = f"{title} {_text(description)}"
        if not ad_id or not re.search(r"pron[áa]j|podn[áa]j", text, re.IGNORECASE):
            continue
        if re.search(r"prodej|prod[áa]m|koup|popt[áa]v|hled[áa]|sháním|kancel|gará[žz]|sklad|nebytov",
                     title, re.IGNORECASE):
            continue
        if not re.search(r"\bbyt|[1-9]\s?\+\s?(kk|1)\b|garson", text, re.IGNORECASE):
            continue
        if not re.search(r"\bPra(ha|ze)\b", text):
            continue
        part = next((name for name in districts if re.search(rf"\b{name}\b", text)), None)
        added = item.findtext("pubDate")
        listings.append(Listing(
            published=parsedate_to_datetime(added).date().isoformat() if added else None,
            portal="bazos",
            portal_id=ad_id,
            url=link,
            price=_amount(price),
            area=_area(text),
            disposition=_disposition(text),
            locality=f"Praha - {part}" if part else "Praha",
            title=title.strip() or None,
            image_url=_search(r'<img src="([^"]+)"', description) or None,
        ))
    return listings, None


def _bezrealitky_date(html: str) -> str | None:
    return _search(r'"datePosted":\s*"(\d{4}-\d{2}-\d{2})', html) or None


def _reality_date(html: str) -> str | None:
    match = re.search(r"vloženo\s*(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})", _text(html))
    if not match:
        return None
    day, month, year = map(int, match.groups())
    return date(year, month, day).isoformat()


# Portals that state the date only on the ad's own page.
DETAIL_DATES = {"bezrealitky": _bezrealitky_date, "reality": _reality_date}


def sources(config: dict) -> dict[str, Source]:
    reality = "https://www.reality.cz/pronajem/byty/Praha/"
    return {
        "bezrealitky": Source([bezrealitky.LIST_URL], bezrealitky.parse_page),
        # Price bands cover everything affordable with a handful of requests.
        "reality": Source([f"{reality}cena-10000-15000-4/", f"{reality}cena-15000-20000-4/"],
                          parse_reality, stop_when_known=False),
        "realitymix": Source(["https://realitymix.cz/reality/byty/pronajem/praha"], parse_realitymix),
        "livendo": Source(["https://livendo.cz/pronajem/byty/praha"], parse_livendo),
        "bazos": Source(["https://www.bazos.cz/rss.php?rub=re"],
                        lambda feed, url: parse_bazos(feed, url, config["priority_districts"])),
    }


def download(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode(response.headers.get_content_charset() or "utf-8", "replace")


def fetch(name: str, known_ids: set[str], config: dict, get=download) -> tuple[list[Listing], str | None]:
    source = sources(config)[name]
    listings: list[Listing] = []
    requests = 0
    for start_url in source.start_urls:
        url: str | None = start_url
        for _ in range(config["max_pages"][name]):
            if requests:
                time.sleep(config["request_delay_seconds"])
            requests += 1
            try:
                body = get(url)
                found, url = source.parse(body, url)
                # An empty price band or feed is normal, an unrecognised page is not.
                if not found and requests == 1 and name not in ("bazos", "reality"):
                    raise SourceError("na stránce nejsou žádné nabídky")
                if not found and name == "reality" and 'class="razeni"' not in body:
                    raise SourceError("stránka nemá očekávanou podobu")
            except (OSError, ValueError, KeyError, SyntaxError, SourceError) as error:
                # No retries: a refusal or a challenge page ends the run for this source.
                return listings, str(error)
            listings.extend(found)
            seen = bool(known_ids) and all(item.portal_id in known_ids for item in found)
            if not found or not url or (source.stop_when_known and seen):
                break
    return listings, None
