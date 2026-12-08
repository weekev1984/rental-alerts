import datetime as dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import check_rentals as cr  # noqa: E402

SEARCH_PAGES = {
    "zoopla": '<a href="/to-rent/details/71566047/?search_identifier=x">a</a>'
              '<a href="/to-rent/details/71566047/">again</a><a href="/to-rent/details/70884370">b</a>',
    "citylets": '<a href="/property-rent/inverkeithing-king-street-ky11-579249/">x</a>'
                '<a href="https://www.citylets.co.uk/property-rent/rosyth-admiralty-road-ky11-584934">y</a>',
    "openrent": '<a href="/property-to-rent/rosyth/1-bed-flat-kinnell-road/2528162">x</a>'
                '<script>var PROPERTYIDS = [2528162, 2600001];</script>',
    "rightmove": '{"propertyUrl":"\\/properties\\/89338560#\\/?channel=RES_LET"}',
}

LISTING_OK = """<html><head><meta property="og:title" content="1 bedroom flat to rent in Heriot Street, Inverkeithing, KY11">
</head><body><h1>Heriot Street</h1><p>£795 pcm</p><p>£183 pw</p><dt>Let available date:</dt><dd>06/07/2026</dd>
<p>Deposit £795</p></body></html>"""
LISTING_DEAR = LISTING_OK.replace("£795 pcm", "£1,420 pcm")
LISTING_WEEKLY = "<title>Room in Rosyth</title><body>£150 pw Available from 1 September 2027</body>"
LISTING_ELSEWHERE = "<title>2 bed flat to rent in Dunfermline</title><body>£700 pcm</body>"


class ParsingTests(unittest.TestCase):
    def test_links_are_deduplicated_and_absolute(self):
        links = cr.extract_listing_links(SEARCH_PAGES["zoopla"], "https://www.zoopla.co.uk/to-rent/property/rosyth/", "zoopla")
        self.assertEqual(links, ["https://www.zoopla.co.uk/to-rent/details/71566047",
                                 "https://www.zoopla.co.uk/to-rent/details/70884370"])

    def test_citylets_and_openrent_and_escaped_json(self):
        self.assertEqual(len(cr.extract_listing_links(SEARCH_PAGES["citylets"], "https://www.citylets.co.uk/x", "citylets")), 2)
        orl = cr.extract_listing_links(SEARCH_PAGES["openrent"], "https://www.openrent.co.uk/x", "openrent")
        self.assertEqual({cr.listing_id(u) for u in orl}, {"openrent:2528162", "openrent:2600001"})
        rm = cr.extract_listing_links(SEARCH_PAGES["rightmove"], "https://www.rightmove.co.uk/x", "rightmove")
        self.assertEqual(rm, ["https://www.rightmove.co.uk/properties/89338560"])

    def test_parse_listing(self):
        info = cr.parse_listing(LISTING_OK)
        self.assertEqual(info["price"], 795)
        self.assertEqual(info["available"], "06/07/2026")
        self.assertIn("Inverkeithing", info["title"])
        self.assertEqual(cr.parse_listing(LISTING_DEAR)["price"], 1420)
        weekly = cr.parse_listing(LISTING_WEEKLY)
        self.assertEqual(weekly["price"], 650)
        self.assertEqual(weekly["available"], "1 September 2027")

    def test_rightmove_lookup_xml_and_json(self):
        xml = ("<TypeaheadDTO><matches><matches><id>21128</id><type>REGION</type><displayName>Rosyth, Dunfermline, Fife"
               "</displayName><highlighting>x</highlighting></matches><matches><id>7799</id><type>STATION</type>"
               "<displayName>Rosyth Station</displayName></matches></matches></TypeaheadDTO>")
        self.assertEqual(cr.rightmove_location("Rosyth", fetcher=lambda u: xml), "REGION^21128")
        js = '{"matches":[{"id":"99","type":"REGION","displayName":"South Queensferry, Edinburgh"}]}'
        self.assertEqual(cr.rightmove_location("South Queensferry", fetcher=lambda u: js), "REGION^99")

    def test_filters(self):
        self.assertFalse(cr.is_home("Kingsgate Centre, Dunfermline KY12 Parking to rent"))
        self.assertFalse(cr.is_home("Whitequarries Industrial Estate Land to rent"))
        self.assertTrue(cr.is_home("Mcgrigor Road, Rosyth, KY11 2 bed flat to rent"))
        info = cr.parse_listing("<title>Guildhall Street, Fife KY12 2 bed flat</title><p>near Rosyth</p>£800 pcm")
        self.assertFalse(cr.mentions_town(info, "https://www.onthemarket.com/details/1", ["Rosyth"]))
        self.assertTrue(cr.mentions_town(cr.parse_listing("<title>Room</title>"),
                                         "https://www.spareroom.co.uk/flatshare/fife/inverkeithing/1", ["Inverkeithing"]))
        self.assertEqual(cr.parse_listing("<title>Room</title> £650pm")["price"], 650)
        lw = cr.extract_listing_links('<a href="/property-view/fife/rosyth/ky11/nw4pnj#x">a</a>',
                                      "https://www.lettingweb.com/flats-to-rent/rosyth", "lettingweb")
        self.assertEqual(cr.listing_id(lw[0]), "lettingweb:nw4pnj")

    def test_whole_property_and_postcodes(self):
        room = cr.parse_listing("<title>Big size double room to rent in Rosyth</title>£650pm")
        self.assertFalse(cr.is_whole_property(room, "https://www.gumtree.com/p/property-to-rent/x/1"))
        flat = cr.parse_listing("<title>2 bedroom flat to rent in Leith, EH6</title>£795 pcm")
        self.assertTrue(cr.is_whole_property(flat, "https://www.rightmove.co.uk/properties/1"))
        sr_room = cr.parse_listing("<title>Double room in Rosyth</title>£500 pcm")
        sr_whole = cr.parse_listing("<title>2 bed flat in Inverkeithing</title>£700 pcm (whole property)")
        self.assertFalse(cr.is_whole_property(sr_room, "https://www.spareroom.co.uk/flatshare/fife/rosyth/1"))
        self.assertTrue(cr.is_whole_property(sr_whole, "https://www.spareroom.co.uk/flatshare/fife/inverkeithing/2"))
        self.assertTrue(cr.mentions_town(flat, "https://x/1", ["Rosyth"], ["EH", "KY11"]))
        kirkcaldy = cr.parse_listing("<title>Flat to rent in Octavia Street, Kirkcaldy, KY2</title>")
        self.assertFalse(cr.mentions_town(kirkcaldy, "https://x/1", ["Rosyth"], ["EH", "KY11", "KY12", "KY3"]))

    def test_excluded_areas(self):
        ex = cr.DEFAULT_EXCLUDE.split(",")
        for t in ["Links Road, Bo'ness EH51 1 bed flat", "Sylvan Grove, Bo`Ness, EH51 1 bed flat", "Kirkgate, Burntisland, KY3 1 bed flat"]:
            self.assertTrue(cr.excluded({"title": t}, "https://x/1", ex), t)
        self.assertFalse(cr.excluded({"title": "Mcgrigor Road, Rosyth, KY11 2 bed flat"}, "https://x/1", ex))
        self.assertFalse(cr.excluded({"title": "Flat, Leith, EH5"}, "https://x/1", ex))

    def test_digest_is_one_message_under_limit(self):
        alerts = [{"price": 500 + i, "title": f"{i} bed flat to rent in Rosyth - £{500+i} pcm", "available": "now",
                   "url": f"https://www.rightmove.co.uk/properties/{90000000 + i}", "site": "rightmove"} for i in range(60)]
        msg = cr.digest_message(alerts, ["Weekly check-in"])
        self.assertEqual(msg["title"], "60 new rentals found")
        self.assertLess(len(msg["message"]), 4096)
        self.assertTrue(msg["message"].startswith("£500 pcm · 0 bed flat to rent in Rosyth"))
        self.assertIn("more", msg["message"])
        self.assertTrue(msg["message"].endswith("Weekly check-in"))
        self.assertNotIn("click", msg)

    def test_edinburgh_urls(self):
        urls = [s["url"] for s in cr.build_searches(["Edinburgh", "Livingston"], ["citylets", "spareroom"], 800, {}, None)]
        self.assertIn("https://www.citylets.co.uk/flats-rent-edinburgh/", urls)
        self.assertIn("https://www.spareroom.co.uk/flatshare/edinburgh", urls)
        self.assertIn("https://www.citylets.co.uk/flats-rent-west-lothian/livingston", urls)

    def test_south_queensferry_region(self):
        searches = cr.build_searches(["South Queensferry"], ["citylets", "zoopla"], 800, {}, fetcher=None)
        urls = [s["url"] for s in searches]
        self.assertIn("https://www.citylets.co.uk/flats-rent-edinburgh/south-queensferry", urls)
        self.assertTrue(any("zoopla.co.uk/to-rent/property/south-queensferry/" in u and "price_max=800" in u for u in urls))


class RunTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        os.environ.update(STATE_FILE=os.path.join(self.dir, "state.json"), SITES="zoopla",
                          TOWNS="Rosyth", MAX_RENT="800", EXTRA_SEARCHES=os.path.join(self.dir, "none.txt"))
        for k in ("SEND_TEST", "SEND_SUMMARY"):
            os.environ.pop(k, None)
        self.pages = {}
        self.sent = []

    def fetch(self, url):
        for key, page in self.pages.items():
            if key in url:
                if isinstance(page, Exception):
                    raise page
                return page
        raise RuntimeError("HTTP 404")

    def go(self, day=1):
        cr.run(now=dt.datetime(2026, 12, day, 7, tzinfo=dt.timezone.utc),
               fetcher=self.fetch, poster=self.sent.append, sleep=lambda s: None)

    def test_first_run_seeds_then_alerts_only_new_affordable_local(self):
        self.pages = {"/to-rent/property/": '<a href="/to-rent/details/1111111">a</a>'}
        self.go(1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Rental alerts are set up", self.sent[0]["message"])

        self.sent.clear()
        self.pages = {
            "/to-rent/property/": ''.join(f'<a href="/to-rent/details/{n}">x</a>'
                                          for n in (1111111, 2222222, 3333333, 4444444)),
            "/details/2222222": LISTING_OK.replace("Inverkeithing", "Rosyth"),
            "/details/3333333": LISTING_DEAR,
            "/details/4444444": LISTING_ELSEWHERE,
        }
        self.go(2)
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertEqual(msg["title"], "1 new rental found")
        self.assertEqual(msg["click"], "https://www.zoopla.co.uk/to-rent/details/2222222")
        self.assertIn("£795 pcm", msg["message"])
        self.assertIn("06/07/2026", msg["message"])

        self.sent.clear()
        self.go(3)
        self.assertEqual(self.sent, [])

    def test_failing_site_warns_once_then_recovers(self):
        self.pages = {"/to-rent/property/": RuntimeError("HTTP 403")}
        for day in (1, 2, 3, 4):
            self.go(day)
        warnings = [m for m in self.sent if "has failed" in m["message"]]
        self.assertEqual(len(warnings), 1)
        self.pages = {"/to-rent/property/": '<a href="/to-rent/details/1111111">a</a>'}
        self.sent.clear()
        self.go(5)
        self.assertEqual(len(self.sent), 1)  # setup note + recovery note, one message
        self.assertIn("working again", self.sent[0]["message"])
        with open(os.environ["STATE_FILE"]) as f:
            state = json.load(f)
        self.assertEqual(state["health"]["zoopla"]["fails"], 0)


if __name__ == "__main__":
    unittest.main()
