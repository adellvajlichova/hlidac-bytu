import smtplib
import ssl
from email.message import EmailMessage
from html import escape
from urllib.parse import urlsplit

from .filtering import priority_district
from .models import PORTAL_NAMES

SMTP_HOST = "smtp.seznam.cz"
SUBJECT = "Nové pražské byty – denní přehled"
LINK_DOMAINS = (
    "bezrealitky.cz", "sreality.cz", "reality.idnes.cz", "reality.cz", "realitymix.cz",
    "livendo.cz", "reality.bazos.cz", "ceskereality.cz",
    # hosté fotografií
    "photo.ulovdomov.cz", "www.bazos.cz",
)


def safe_url(url: str | None) -> str | None:
    if not url:
        return None
    parts = urlsplit(url)
    host = parts.hostname or ""
    allowed = any(host == domain or host.endswith("." + domain) for domain in LINK_DOMAINS)
    return url if parts.scheme == "https" and allowed else None


def _money(value: int) -> str:
    return f"{value:,}".replace(",", "\u00a0") + "\u00a0Kč"


def _plural(count: int, one: str, few: str, many: str) -> str:
    return one if count == 1 else few if 2 <= count <= 4 else many


def _lines(item: dict) -> dict:
    heading = " – ".join(filter(None, [item["disposition"], item["locality"]])) or "Nabídka k ověření"
    price = _money(item["price"]) if item["price"] is not None else "cena neuvedena"
    facts = []
    if item["area"] is not None:
        facts.append(f"{item['area']:g} m²".replace(".", ","))
    if item["balcony"]:
        facts.append("balkon / lodžie / terasa")
    details = [f"Poplatky: {_money(item['fees']) if item['fees'] is not None else 'nutno ověřit'}"]
    details.append(f"Zdroj: {PORTAL_NAMES[item['portal']]}")
    seen = f"{item['first_seen'][8:10]}. {item['first_seen'][5:7]}."
    if item["published"]:
        details.append(f"Přidáno {item['published'][8:10]}. {item['published'][5:7]}.")
    else:
        details.append(f"Poprvé zachyceno {seen} (datum přidání neuvedeno)")
    flags = []
    if item["report"] == "relisted":
        flags.append("Znovu vystaveno")
    if item["previous_price"] is not None and item["price"] is not None:
        flags.append(f"Změna ceny: {_money(item['previous_price'])} → {_money(item['price'])}")
    if item["notes"]:
        flags.append(f"Nutno ověřit: {item['notes']}")
    return {
        "heading": heading,
        "price": price,
        "facts": " · ".join(facts),
        "details": " · ".join(details),
        "flags": flags,
    }


def _item_html(item: dict) -> str:
    lines = _lines(item)
    url = safe_url(item["url"])
    parts = [f'<h3 style="margin:0 0 4px">{escape(lines["heading"])}</h3>']
    image = safe_url(item["image_url"])
    if image:
        parts.append(f'<img src="{escape(image)}" alt="" width="240" style="max-width:100%;border-radius:8px">')
    parts.append(f'<div style="color:#0a6b2d;font-size:20px;font-weight:bold">{escape(lines["price"])}</div>')
    if lines["facts"]:
        parts.append(f"<div>{escape(lines['facts'])}</div>")
    parts.append(f'<div style="color:#666;font-size:13px">{escape(lines["details"])}</div>')
    parts.extend(f'<div style="color:#8a5a00;font-size:13px">{escape(flag)}</div>' for flag in lines["flags"])
    if url:
        parts.append(f'<a href="{escape(url)}">Otevřít inzerát ↗</a>')
    for portal, other in item["also"]:
        if safe_url(other):
            parts.append(f' · <a href="{escape(other)}">také na {escape(PORTAL_NAMES[portal])}</a>')
    return f'<div style="border-bottom:1px solid #ddd;padding:12px 0">{"".join(parts)}</div>'


def _item_text(item: dict) -> str:
    lines = _lines(item)
    rows = [lines["heading"], lines["price"], lines["facts"], lines["details"], *lines["flags"]]
    rows.append(safe_url(item["url"]) or "")
    return "\n".join(filter(None, rows))


def build(items: list[dict], problems: list[str], config: dict) -> tuple[str, str]:
    """Return the plain-text and HTML versions of the digest."""
    ordered = sorted(items, key=lambda item: not item["balcony"])
    matches = [item for item in ordered if item["status"] == "match"]
    sections = [
        ("Tvoje lokality", [i for i in matches if priority_district(i["locality"], config)]),
        ("Další lokality v Praze", [i for i in matches if not priority_district(i["locality"], config)]),
        ("K ruční kontrole", [i for i in ordered if i["status"] == "review"]),
    ]

    count = len(matches)
    if not items:
        greeting = "Ahoj! Dnes nic nového."
    else:
        greeting = (f"Ahoj! Dnes mám pro tebe {count} "
                    f"{_plural(count, 'vyhovující byt', 'vyhovující byty', 'vyhovujících bytů')}")
        review = len(items) - count
        greeting += f" a {review} k ruční kontrole." if review else "."

    text = [greeting]
    html = [f"<h2>{escape(greeting)}</h2>"]
    for title, section in sections:
        if section:
            text.append(f"\n== {title} ==\n" + "\n\n".join(map(_item_text, section)))
            html.append(f"<h2>{escape(title)}</h2>" + "".join(map(_item_html, section)))
        elif title == "Tvoje lokality":
            text.append(f"\n== {title} ==\n0 bytů")
            html.append(f"<h2>{escape(title)}</h2><p>0 bytů</p>")
    if problems:
        text.append("\nUpozornění:\n" + "\n".join(f"- {p}" for p in problems))
        html.append("<h4>Upozornění</h4><ul>" + "".join(f"<li>{escape(p)}</li>" for p in problems) + "</ul>")
    links = [url for url in config["manual_links"] if safe_url(url)]
    if links:
        text.append("\nProjít ručně: " + " ".join(links))
        html.append("<p>Projít ručně: " + " ".join(
            f'<a href="{escape(url)}">{escape(urlsplit(url).hostname)}</a>' for url in links) + "</p>")
    body = f'<div style="font-family:Segoe UI,Arial,sans-serif;max-width:640px">{"".join(html)}</div>'
    return "\n".join(text), body


def send(user: str, password: str, recipient: str, text: str, html: str):
    message = EmailMessage()
    message["Subject"] = SUBJECT
    message["From"] = user
    message["To"] = recipient
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    with smtplib.SMTP_SSL(SMTP_HOST, 465, context=ssl.create_default_context(), timeout=60) as smtp:
        smtp.login(user, password)
        smtp.send_message(message)
