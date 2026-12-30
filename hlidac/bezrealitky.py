import json
import re

from .models import Listing, SourceError

LIST_URL = "https://www.bezrealitky.cz/vypis/nabidka-pronajem/byt/praha"
DETAIL_URL = "https://www.bezrealitky.cz/nemovitosti-byty-domy/"
PAGE_SIZE = 15


def _disposition(code: str | None) -> str | None:
    if code == "GARSONIERA":
        return "garsoniéra"
    match = re.fullmatch(r"DISP_(\d)_(KK|1)", code or "")
    return f"{match.group(1)}+{match.group(2).lower()}" if match else None


def _field(data: dict, prefix: str):
    # Apollo cache keys carry their arguments, e.g. 'address({"locale":"CS"})'.
    return next((value for key, value in data.items() if key == prefix or key.startswith(prefix + "(")), None)


def parse_page(html: str, url: str) -> tuple[list[Listing], str | None]:
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.DOTALL)
    if not match:
        raise SourceError("stránka nemá očekávaná data (změna webu nebo kontrola přístupu)")
    cache = json.loads(match.group(1))["props"]["pageProps"]["apolloCache"]
    refs = []
    for key, value in cache["ROOT_QUERY"].items():
        if key.startswith("listAdverts(") and f'"limit":{PAGE_SIZE},' in key:
            refs = [item["__ref"] for item in value["list"]]

    listings = []
    for ref in refs:
        advert = cache[ref]
        image = cache.get((advert.get("mainImage") or {}).get("__ref"), {})
        tags = " ".join(_field(advert, "tags") or [])
        address = _field(advert, "address")
        disposition = _disposition(advert.get("disposition"))
        surface = advert.get("surface") or None
        price = advert.get("price") or None
        listings.append(Listing(
            portal="bezrealitky",
            portal_id=str(advert["id"]),
            url=DETAIL_URL + advert["uri"],
            price=price if advert.get("currency") == "CZK" else None,
            fees=advert.get("charges") or None,
            price_excludes_fees=True,
            area=surface,
            disposition=disposition,
            locality=address,
            title=_field(advert, "imageAltText"),
            image_url=_field(image, "url"),
            balcony=True if re.search("Balk[oó]n|Lodžie|Terasa", tags, re.IGNORECASE) else None,
            roommate=bool(advert.get("roommate")),
            reserved=bool(advert.get("reserved")),
        ))
    page = re.search(r"\?page=(\d+)", url)
    following = f"{LIST_URL}?page={int(page.group(1)) + 1 if page else 2}"
    return listings, following if listings else None
