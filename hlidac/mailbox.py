import email
import imaplib
import re
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email import policy
from email.utils import parseaddr
from html.parser import HTMLParser
from urllib.parse import unquote

from .models import Listing

IMAP_HOST = "imap.seznam.cz"
SENDERS = {
    "sreality": "sreality.cz",
    "idnes": "idnes.cz",
    "reality": "reality.cz",
    "realitymix": "realitymix.cz",
    "livendo": "livendo.cz",
    "bazos": "bazos.cz",
}
TAIL = r"[^?#&\s\"'<>]"
LINKS = {
    "sreality": rf"https?://(?:www\.)?sreality\.cz/detail/{TAIL}+",
    "idnes": rf"https?://reality\.idnes\.cz/detail/{TAIL}+",
    "reality": rf"https?://(?:www\.)?reality\.cz/(?:pronajem/{TAIL}*/)?[A-Z0-9]{{3}}-[A-Z0-9]{{6}}/?",
    "realitymix": rf"https?://(?:www\.)?realitymix\.cz/detail/{TAIL}+",
    "livendo": rf"https?://(?:www\.)?livendo\.cz/(?:pronajem|nemovitost){TAIL}*\d{TAIL}*",
    "bazos": rf"https?://reality\.bazos\.cz/inzerat/\d+/{TAIL}*",
}
AMOUNT = r"(\d{1,3}(?:[ \u00a0.]\d{3})+|\d{4,6})"


@dataclass
class Alerts:
    listings: list[Listing] = field(default_factory=list)
    message_ids: list[str] = field(default_factory=list)
    delivered: dict[str, int] = field(default_factory=dict)
    unreadable: dict[str, int] = field(default_factory=dict)
    unknown_senders: set[str] = field(default_factory=set)


def portal_for(sender: str) -> str | None:
    domain = parseaddr(sender)[1].rpartition("@")[2].lower()
    for portal, expected in SENDERS.items():
        if domain == expected or domain.endswith("." + expected):
            return portal
    return None


class _Anchors(HTMLParser):
    def __init__(self, pattern: str):
        super().__init__()
        self.pattern = pattern
        self.current: str | None = None
        self.links: dict[str, list[str]] = {}

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            found = re.search(self.pattern, unquote(dict(attrs).get("href") or ""))
            self.current = found.group(0) if found else None
            if self.current:
                self.links.setdefault(self.current, [])

    def handle_endtag(self, tag):
        if tag == "a":
            self.current = None

    def handle_data(self, data):
        if self.current and data.strip():
            self.links[self.current].append(data.strip())


def _number(text: str) -> int:
    return int(re.sub(r"\D", "", text))


def _listing(portal: str, url: str, text: str) -> Listing:
    url = re.sub(r"^http://", "https://", url)
    bazos = re.search(r"/inzerat/(\d+)/", url)
    portal_id = bazos.group(1) if bazos else url.rstrip("/").rsplit("/", 1)[-1]
    disposition = re.search(r"(?<!\d)([1-9])\s?\+\s?(kk|1)(?!\d)", f"{text} {url}", re.IGNORECASE)
    area = re.search(r"(\d{2,3}(?:,\d+)?)\s?m(?:²|2\b)", text)
    fees = re.search(rf"\+\s*{AMOUNT}\s*(?:Kč|,-)", text)
    price = re.search(rf"(?<![+\d]){AMOUNT}\s*(?:Kč|,-)", text)
    if price and fees and price.start(1) == fees.start(1):
        price = None
    locality = re.search(r"(?:[^,|•\n]{3,40},\s*)?Praha(?:\s*\d{1,2})?(?:\s*[-–]\s*[^,|•\d\n]{3,30})?", text)
    return Listing(
        portal=portal,
        portal_id=portal_id,
        url=url,
        price=_number(price.group(1)) if price else None,
        fees=_number(fees.group(1)) if fees else None,
        price_excludes_fees=bool(price and fees),
        area=float(area.group(1).replace(",", ".")) if area else None,
        disposition=f"{disposition.group(1)}+{disposition.group(2).lower()}" if disposition else None,
        locality=locality.group(0).strip() if locality else None,
        title=text[:160] or None,
    )


def parse_message(portal: str, message) -> list[Listing]:
    # Only the anchor's own text is used, so values cannot leak between neighbouring ads.
    body = message.get_body(preferencelist=("html",))
    if body is None:
        return []
    parser = _Anchors(LINKS[portal])
    parser.feed(body.get_content())
    return [_listing(portal, url, " | ".join(parts)) for url, parts in parser.links.items()]


def _folders(imap) -> list[str]:
    folders = ["INBOX"]
    for line in imap.list()[1]:
        match = re.match(rb'\(.*?\) (?:"(.)"|NIL) "?(.*?)"?$', line or b"")
        if match:
            name = match.group(2).decode("ascii", "replace")
            separator = (match.group(1) or b"/").decode()
            if name.split(separator)[-1].casefold() == "hlidac":
                folders.append(name)
    return folders


def read_alerts(user: str, password: str, is_processed, days: int = 14) -> Alerts:
    alerts = Alerts()
    since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
    context = ssl.create_default_context()
    with imaplib.IMAP4_SSL(IMAP_HOST, 993, ssl_context=context, timeout=60) as imap:
        imap.login(user, password)
        for folder in _folders(imap):
            if imap.select(f'"{folder}"', readonly=True)[0] != "OK":
                continue
            for number in imap.search(None, "SINCE", since)[1][0].split():
                header_data = imap.fetch(number, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM DATE)])")[1]
                header = email.message_from_bytes(header_data[0][1], policy=policy.default)
                portal = portal_for(str(header["From"] or ""))
                if portal is None:
                    if folder != "INBOX":
                        sender = parseaddr(str(header["From"] or ""))[1]
                        alerts.unknown_senders.add(sender.rpartition("@")[2].lower())
                    continue
                message_id = str(header["Message-ID"] or f"{header['From']}|{header['Date']}").strip()
                if message_id in alerts.message_ids or is_processed(message_id):
                    continue
                raw = imap.fetch(number, "(BODY.PEEK[])")[1][0][1]
                found = parse_message(portal, email.message_from_bytes(raw, policy=policy.default))
                alerts.delivered[portal] = alerts.delivered.get(portal, 0) + 1
                if found:
                    alerts.listings.extend(found)
                    alerts.message_ids.append(message_id)
                else:
                    # Left unprocessed so an improved parser can read it later.
                    alerts.unreadable[portal] = alerts.unreadable.get(portal, 0) + 1
    return alerts
