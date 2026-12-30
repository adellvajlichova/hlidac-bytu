from dataclasses import dataclass

PORTAL_NAMES = {
    "bezrealitky": "Bezrealitky",
    "sreality": "Sreality",
    "idnes": "Reality iDNES",
    "reality": "Reality.cz",
    "realitymix": "RealityMIX",
    "livendo": "Livendo",
    "bazos": "Bazoš",
}


class SourceError(Exception):
    pass


@dataclass
class Listing:
    portal: str
    portal_id: str
    url: str
    price: int | None = None
    fees: int | None = None
    price_excludes_fees: bool = False
    area: float | None = None
    disposition: str | None = None
    locality: str | None = None
    title: str | None = None
    image_url: str | None = None
    balcony: bool | None = None
    roommate: bool = False
    reserved: bool = False
    # datum vložení na portál, RRRR-MM-DD
    published: str | None = None
