import re

from .models import Listing


def priority_district(locality: str | None, config: dict) -> str | None:
    for name in config["priority_districts"]:
        if locality and re.search(rf"\b{re.escape(name)}\b", locality, re.IGNORECASE):
            return name
    return None


def district(locality: str | None, config: dict) -> str | None:
    if not locality:
        return None
    found = priority_district(locality, config)
    if found:
        return found
    match = re.search(r"Praha(?:\s*\d{1,2})?\s*[-–]\s*([^,|•\d]+)", locality)
    if match:
        return match.group(1).strip()
    match = re.search(r"Praha\s*\d{1,2}", locality)
    return match.group(0) if match else None


def classify(listing: Listing, config: dict) -> tuple[str, list[str]]:
    """Return 'match', 'review' or 'rejected' together with notes for the reader."""
    review: list[str] = []
    notes: list[str] = []
    disposition = listing.disposition

    if listing.roommate:
        return "rejected", ["spolubydlení"]
    if listing.locality and re.search(r"Praha\s*[-–]\s*(západ|východ)", listing.locality, re.IGNORECASE):
        return "rejected", ["mimo Prahu"]
    if disposition and (disposition in ("1+kk", "garsoniéra")):
        return "rejected", ["malá dispozice"]
    if listing.area is not None and listing.area < config["min_area"]:
        return "rejected", ["malá plocha"]

    price = listing.price
    if price is not None:
        limit = config["max_rent"] if listing.price_excludes_fees else config["max_unclear_price"]
        if price > limit:
            return "rejected", ["drahé"]
        if price > config["max_rent"]:
            review.append("zda cena zahrnuje poplatky")

    if price is None:
        review.append("cena")
    if listing.area is None:
        review.append("plocha")
    if disposition is None:
        review.append("dispozice")
    if not listing.locality:
        review.append("lokalita")
    if listing.fees is None:
        notes.append("poplatky")
    if listing.reserved:
        notes.append("rezervace")

    if review:
        return "review", review + notes
    return "match", notes
