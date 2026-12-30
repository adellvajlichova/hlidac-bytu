import json
import tomllib
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

from hlidac import bezrealitky, mailbox, report, sites
from hlidac.__main__ import apply_age_limit
from hlidac.db import Store
from hlidac.filtering import classify, priority_district
from hlidac.models import Listing

CONFIG = tomllib.loads((Path(__file__).parent.parent / "config.toml").read_text(encoding="utf-8"))
CONFIG["request_delay_seconds"] = 0
NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)
FLAT = Listing(
    portal="bezrealitky", portal_id="1", url="https://www.bezrealitky.cz/nemovitosti-byty-domy/1",
    price=17000, fees=3000, price_excludes_fees=True, area=48, disposition="2+kk",
    locality="Boleslavova, Praha - Nusle",
)


class FilterTests(unittest.TestCase):
    def status(self, **changes):
        return classify(replace(FLAT, **changes), CONFIG)[0]

    def test_boundaries(self):
        self.assertEqual(self.status(area=38, price=18000), "match")
        self.assertEqual(self.status(area=37.9), "rejected")
        self.assertEqual(self.status(price=18001), "rejected")

    def test_dispositions(self):
        for allowed in ("1+1", "2+kk", "2+1", "3+kk"):
            self.assertEqual(self.status(disposition=allowed), "match")
        self.assertEqual(self.status(disposition="1+kk"), "rejected")

    def test_unclear_price(self):
        self.assertEqual(self.status(price=19500, price_excludes_fees=False), "review")
        self.assertEqual(self.status(price=20001, price_excludes_fees=False), "rejected")

    def test_unknown_values_need_review(self):
        for name in ("price", "area", "disposition", "locality"):
            self.assertEqual(self.status(**{name: None}), "review", name)

    def test_districts(self):
        self.assertEqual(priority_district(FLAT.locality, CONFIG), "Nusle")
        self.assertIsNone(priority_district("Vršovická, Praha - Libeň", CONFIG))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:", CONFIG)
        self.addCleanup(self.store.close)

    def report_all(self, when=NOW):
        items = self.store.pending()
        self.store.mark_reported([item["id"] for item in items], when)
        return items

    def test_same_ad_is_reported_once(self):
        self.store.upsert(FLAT, NOW)
        self.assertEqual(len(self.report_all()), 1)
        self.store.upsert(FLAT, NOW + timedelta(days=1))
        self.assertEqual(self.store.pending(), [])

    def test_price_change(self):
        self.store.upsert(FLAT, NOW)
        self.report_all()
        self.store.upsert(replace(FLAT, price=16000), NOW + timedelta(days=1))
        item = self.store.pending()[0]
        self.assertEqual((item["report"], item["previous_price"], item["price"]), ("price", 17000, 16000))

    def test_price_drop_brings_back_rejected_flat(self):
        self.store.upsert(replace(FLAT, price=21000), NOW)
        self.assertEqual(self.store.pending(), [])
        self.store.upsert(FLAT, NOW + timedelta(days=1))
        self.assertEqual(len(self.store.pending()), 1)

    def test_duplicate_on_other_portal(self):
        self.store.upsert(FLAT, NOW)
        self.report_all()
        self.store.upsert(replace(FLAT, portal="sreality", portal_id="9"), NOW)
        self.assertEqual(self.store.pending(), [])

    def test_two_units_in_one_house_are_both_reported(self):
        self.store.upsert(FLAT, NOW)
        self.store.upsert(replace(FLAT, portal_id="2"), NOW)
        self.assertEqual(len(self.store.pending()), 2)

    def test_relisted(self):
        self.store.upsert(FLAT, NOW)
        self.report_all()
        self.store.upsert(replace(FLAT, portal_id="2"), NOW + timedelta(days=30))
        self.assertEqual(self.store.pending()[0]["report"], "relisted")

    def test_only_recent_new_ads_are_reported(self):
        self.store.upsert(replace(FLAT, published="2026-12-01"), NOW)
        self.store.upsert(replace(FLAT, portal_id="2", area=60, published="2026-12-29"), NOW)
        self.store.upsert(replace(FLAT, portal_id="3", area=70), NOW)
        apply_age_limit(self.store, CONFIG, NOW, lambda url: '"datePosted":"2026-11-01"')
        self.assertEqual([item["portal_id"] for item in self.store.pending()], ["2"])

    def test_unknown_date_is_kept(self):
        self.store.upsert(FLAT, NOW)
        apply_age_limit(self.store, CONFIG, NOW, lambda url: "<html></html>")
        self.assertEqual(len(self.store.pending()), 1)

    def test_missing_value_does_not_erase_known_one(self):
        self.store.upsert(FLAT, NOW)
        self.report_all()
        self.store.upsert(replace(FLAT, price=None, area=None), NOW)
        self.assertEqual(self.store.pending(), [])


def page(adverts):
    cache = {f"Advert:{a['id']}": a for a in adverts}
    key = 'listAdverts({"limit":15,"offset":0})'
    cache["ROOT_QUERY"] = {key: {"list": [{"__ref": f"Advert:{a['id']}"} for a in adverts]}}
    data = {"props": {"pageProps": {"apolloCache": cache}}}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'


class SourceTests(unittest.TestCase):
    ADVERT = {
        "id": "5", "uri": "5-byt", "disposition": "DISP_2_KK", "surface": 50, "price": 17000,
        "charges": 0, "currency": "CZK", 'address({"locale":"CS"})': "Boleslavova, Praha - Nusle",
        'tags({"locale":"CS"})': ["Balkón 3 m²"],
    }

    def test_bezrealitky_page(self):
        listing = bezrealitky.parse_page(page([self.ADVERT]), bezrealitky.LIST_URL)[0][0]
        self.assertEqual((listing.disposition, listing.price, listing.fees, listing.balcony),
                         ("2+kk", 17000, None, True))

    def test_bezrealitky_stops_at_known_and_reports_challenge(self):
        calls = []

        def download(url):
            calls.append(url)
            return page([self.ADVERT])

        sites.fetch("bezrealitky", {"5"}, CONFIG, download)
        self.assertEqual(len(calls), 1)
        for name in ("bezrealitky", "reality", "realitymix", "livendo", "bazos"):
            self.assertIsNotNone(sites.fetch(name, set(), CONFIG, lambda url: "<html>captcha")[1], name)

    def test_reality(self):
        html = ('<div class="xvypis vypisnm"><a href="675-TK4YHU/?c=1">x</a>'
                '<p class="vypisnaz"><a>Viklefova, Praha 3 - Žižkov</a></p>'
                '<p class="lokalita">byt 1+1, 40 m², cihla</p>'
                '<p class="vypiscena"><strong>17.000 Kč/měs.</strong></p></div>'
                '<a href="?g=1-0-66" class="button">Dalších 25</a>')
        (listing,), following = sites.parse_reality(html, "https://www.reality.cz/pronajem/byty/Praha/")
        self.assertEqual((listing.price, listing.area, listing.disposition), (17000, 40, "1+1"))
        self.assertEqual(following, "https://www.reality.cz/pronajem/byty/Praha/?g=1-0-66")

    def test_realitymix(self):
        html = ('<li class="w-full advert-item" data-advert-id="7"><h2 class="x">'
                '<a href="https://realitymix.cz/detail/praha/a-7.html"><span>Pronájem bytu, 2+1, 53 m²</span></a></h2>'
                '<p class="text-sm sm:text-base text-slate-500">Patočkova, Praha 6, Břevnov</p>'
                '<div class="text-xl font-extrabold mb-2.5"><span>19\xa0000 Kč</span></div></li>')
        listing = sites.parse_realitymix(html, "https://realitymix.cz/x")[0][0]
        self.assertEqual((listing.price, listing.area, listing.locality),
                         (19000, 53, "Patočkova, Praha - Břevnov"))

    def test_livendo(self):
        offer = {
            "id": 9, "offerType": "rent", "propertyType": "flat", "disposition": "twoPlusKitchenette",
            "area": 45, "rentalPrice": {"value": 17000}, "monthlyFeesPrice": None,
            "village": {"title": "Praha"}, "villagePart": {"title": "Nusle"}, "street": {"title": "Kořenského"},
            "absoluteUrl": "https://www.ulovdomov.cz/i/9/byt",
        }
        chunk = json.dumps(json.dumps({"offers": [offer]}, separators=(",", ":")))[1:-1]
        html = f'<script>self.__next_f.push([1,"{chunk}"])</script>'
        listing = sites.parse_livendo(html, "https://livendo.cz/x")[0][0]
        self.assertEqual((listing.url, listing.disposition, listing.price_excludes_fees),
                         ("https://livendo.cz/i/9/byt", "2+kk", False))

    def test_bazos_keeps_only_prague_rentals(self):
        def item(number, title):
            return (f"<item><title>{title}</title>"
                    f"<link>https://reality.bazos.cz/inzerat/{number}/x.php</link></item>")

        feed = ("<rss><channel>" + item(1, "Pronájem bytu 2+kk 45 m2, Praha - Nusle: 17 000")
                + item(2, "Prodej bytu 2+kk Praha: 5 000 000") + item(3, "Pronájem bytu 2+1 Brno: 12 000")
                + item(4, "Pronájem garáže Praha: 2 000") + "</channel></rss>")
        listings = sites.parse_bazos(feed, "", CONFIG["priority_districts"])[0]
        self.assertEqual([(i.portal_id, i.price, i.locality) for i in listings], [("1", 17000, "Praha - Nusle")])

    def test_alert_values_stay_with_their_link(self):
        message = EmailMessage()
        message.set_content(
            '<a href="https://www.sreality.cz/detail/pronajem/byt/2+kk/praha-nusle/123?utm=x">'
            "Pronájem bytu 2+kk 48 m², Praha 4 - Nusle, 17 500 Kč + 3 000 Kč</a>"
            '<a href="https://click.example/?u=https%3A%2F%2Fwww.sreality.cz%2Fdetail%2Fpronajem%2Fbyt%2F456">'
            "Zobrazit</a><p>9 000 Kč</p>",
            subtype="html",
        )
        first, second = mailbox.parse_message("sreality", message)
        self.assertEqual((first.portal_id, first.price, first.fees, first.area), ("123", 17500, 3000, 48))
        self.assertEqual((second.portal_id, second.price), ("456", None))

    def test_sender_domain(self):
        self.assertEqual(mailbox.portal_for("Hlídač <noreply@sreality.cz>"), "sreality")
        self.assertIsNone(mailbox.portal_for("x@evilsreality.cz"))


class ReportTests(unittest.TestCase):
    def test_escaping_and_link_allowlist(self):
        store = Store(":memory:", CONFIG)
        self.addCleanup(store.close)
        store.upsert(replace(FLAT, locality="<script>, Praha - Nusle", url="https://evil.example/x"), NOW)
        text, html = report.build(store.pending(), [], CONFIG)
        self.assertNotIn("<script>", html)
        self.assertNotIn("evil.example", html + text)

    def test_empty_day(self):
        text = report.build([], [], CONFIG)[0]
        self.assertIn("Dnes nic nového", text)
        self.assertIn("== Tvoje lokality ==\n0 bytů", text)


if __name__ == "__main__":
    unittest.main()
