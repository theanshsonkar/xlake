"""Organiser logos from the organiser's own site (core.org_logo, pipeline.org_names logo read, serving rule)."""
import json
import os
import struct
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timezone
from io import BytesIO

from core import aggregators, org_logo as lg
from core import org_names as on
from core import webfetch
from pipeline import find_programmes as fp
from pipeline import org_names as pon
from pipeline import rowshape
from pipeline.polite_reader import PoliteReader

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
TODAY = NOW.date()
DAY = TODAY.isoformat()
S2 = "https://www.google.com/s2/favicons?domain=krellinst.org&sz=128"


def png(w, h):
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00"


def gif(w, h):
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00" * 6


def jpeg(w, h):
    sof = b"\xff\xc0" + struct.pack(">HBHH", 17, 8, h, w) + b"\x03" + b"\x00" * 9
    return b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9 + sof + b"\x00" * 4


def webp_vp8x(w, h):
    body = b"VP8X" + struct.pack("<I", 10) + b"\x00" * 4 + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


def ico(*sizes):
    out = b"\x00\x00\x01\x00" + struct.pack("<H", len(sizes))
    for s in sizes:
        out += bytes([s % 256, s % 256]) + b"\x00" * 14
    return out


def page(head="", body=""):
    return "<html><head><title>Krell Institute</title>%s</head><body>%s</body></html>" % (head, body)


def ld(obj):
    return '<script type="application/ld+json">%s</script>' % json.dumps(obj)


class CandidatesTest(unittest.TestCase):
    HOST = "krellinst.org"
    BASE = "https://www.krellinst.org/"

    def cands(self, html):
        return lg.candidates(html, self.BASE, self.HOST)

    def test_order_of_sources(self):
        html = page(
            '<link rel="icon" href="/favicon.ico" sizes="16x16">'
            '<link rel="icon" type="image/png" sizes="96x96" href="/icon-96.png">'
            '<link rel="apple-touch-icon" sizes="152x152" href="/a152.png">'
            '<link rel="apple-touch-icon" sizes="180x180" href="/a180.png">'
            '<link rel="icon" type="image/svg+xml" href="/icon.svg">'
            + ld({"@type": "Organization", "name": "Krell Institute", "logo": "/brand/logo.png"}),
            '<header><img src="/img/logo-header.png" alt="Krell"></header>')
        self.assertEqual(self.cands(html), [
            ("ld_logo", "https://www.krellinst.org/brand/logo.png"),
            ("svg_icon", "https://www.krellinst.org/icon.svg"),
            ("apple_touch", "https://www.krellinst.org/a180.png"),
            ("apple_touch", "https://www.krellinst.org/a152.png"),
            ("sized_icon", "https://www.krellinst.org/icon-96.png"),
            ("header_img", "https://www.krellinst.org/img/logo-header.png"),
        ])

    def test_small_icon_is_no_candidate(self):
        self.assertEqual(self.cands(page('<link rel="icon" sizes="32x32" href="/favicon-32.png">')), [])

    def test_icon_without_size_is_last(self):
        html = page('<link href="/cdn/i/favicon-128.png" rel="icon" type="image/png">',
                    '<header><img class="site-logo" src="/k.png"></header>')
        self.assertEqual(self.cands(html), [("header_img", "https://www.krellinst.org/k.png"),
                                            ("plain_icon", "https://www.krellinst.org/cdn/i/favicon-128.png")])

    def test_image_object_and_publisher(self):
        html = page(ld({"@type": "WebSite", "url": self.BASE,
                        "publisher": {"@type": "Organization", "name": "Krell Institute",
                                      "logo": {"@type": "ImageObject", "url": "https://cdn.example.net/k.png"}}}))
        self.assertEqual(self.cands(html), [("ld_logo", "https://cdn.example.net/k.png")])

    def test_sponsor_node_logo_refused(self):
        html = page(ld({"@type": "Organization", "name": "Acme Sponsor Corp", "url": "https://acme.com/",
                        "logo": "https://acme.com/logo.png"}))
        self.assertEqual(self.cands(html), [])

    def test_header_img_other_site_refused(self):
        html = page(body='<header><img src="https://partner.org/logo.png"><img class="site-logo" '
                         'src="/k.png"></header>')
        self.assertEqual(self.cands(html), [("header_img", "https://www.krellinst.org/k.png")])

    def test_header_logo_naming_host_first(self):
        html = page(body='<header><img class="logo" src="/images/csir-logo.png"><img src="/images/logo/krell-logo.png">'
                         '<img src="/cdn/trustees/acme-logo.png" alt="Acme"></header>')
        self.assertEqual([u for _, u in self.cands(html)], ["https://www.krellinst.org/images/logo/krell-logo.png",
                                                            "https://www.krellinst.org/images/csir-logo.png"])

    def test_logo_for_dark_backgrounds_refused(self):
        html = page(ld({"@type": "Organization", "name": "Krell Institute", "logo": "/logo-white.svg"}),
                    '<header><img class="logo" src="/logo_inverse.png"><img class="logo" src="/logo.png"></header>')
        self.assertEqual([u for _, u in self.cands(html)], ["https://www.krellinst.org/logo.png"])

    def test_white_app_icon_is_kept(self):
        html = page('<link rel="apple-touch-icon" href="/icons/Theme-white/180.png">')
        self.assertEqual(self.cands(html), [("apple_touch", "https://www.krellinst.org/icons/Theme-white/180.png")])

    def test_unmarked_header_logo_without_other_name(self):
        html = page(body='<header><img src="/images/nsp-logo.svg"><img src="/p/partner-logo.png" alt="Partner"></header>')
        self.assertEqual(self.cands(html), [("header_img", "https://www.krellinst.org/images/nsp-logo.svg")])

    def test_redirected_homepage_host_is_own_site(self):
        html = page('<link rel="apple-touch-icon" href="https://www.jpmorganchase.com/icon-152.png">')
        self.assertEqual(lg.candidates(html, "https://www.jpmorganchase.com/", "careers.jpmorgan.com"),
                         [("apple_touch", "https://www.jpmorganchase.com/icon-152.png")])
        self.assertEqual(lg.candidates(html, "https://careers.jpmorgan.com/", "careers.jpmorgan.com"), [])

    def test_cdn_prefixed_label_is_static(self):
        self.assertTrue(lg.is_static_host("cdnbbsr.s3waas.gov.in"))

    def test_header_img_needs_logo_word(self):
        self.assertEqual(self.cands(page(body='<header><img src="/photo.jpg" alt="campus"></header>')), [])

    def test_banner_aggregator_social_refused(self):
        html = page('<link rel="apple-touch-icon" href="/og-image.png">'
                    '<link rel="apple-touch-icon" href="https://d1abc.cloudfront.net/krell.png">'
                    '<link rel="apple-touch-icon" href="https://unstop.com/logo.png">'
                    '<link rel="apple-touch-icon" href="https://scontent.fbcdn.net/k.png">')
        self.assertEqual([u for _, u in self.cands(html)], ["https://d1abc.cloudfront.net/krell.png"])

    def test_cross_site_only_on_static_hosts(self):
        html = page('<link rel="apple-touch-icon" sizes="180x180" href="https://www.parentbody.org/doc-logo.png">'
                    '<link rel="apple-touch-icon" sizes="152x152" href="https://cdn.prod.website-files.com/x/k.png">'
                    '<link rel="apple-touch-icon" sizes="120x120" href="https://static.krell-assets.net/k.png">'
                    '<link rel="apple-touch-icon" sizes="100x100" '
                    'href="https://1.fs1.hubspotusercontent-na1.net/hubfs/1/k.png">')
        self.assertEqual([u for _, u in self.cands(html)], [
            "https://cdn.prod.website-files.com/x/k.png", "https://static.krell-assets.net/k.png",
            "https://1.fs1.hubspotusercontent-na1.net/hubfs/1/k.png"])
        self.assertFalse(lg.is_static_host("www.degreesofchange.org"))
        self.assertFalse(lg.is_static_host("filesharing-partner.org"))

    def test_default_port_is_same_url(self):
        html = page(ld({"@type": "Organization", "name": "Krell Institute", "logo": "/logo.png"}),
                    '<header><img src="https://www.krellinst.org:443/logo.png"></header>')
        self.assertEqual(len(self.cands(html)), 1)

    def test_manifest(self):
        html = page('<link rel="manifest" href="/site.webmanifest">')
        self.assertEqual(lg.manifest_link(html, self.BASE, self.HOST), "https://www.krellinst.org/site.webmanifest")
        self.assertIsNone(lg.manifest_link(page('<link rel="manifest" href="https://other.org/m.json">'),
                                           self.BASE, self.HOST))
        text = json.dumps({"icons": [{"src": "/i192.png", "sizes": "192x192"}, {"src": "/i512.png", "sizes": "512x512"},
                                     {"src": "/m512.png", "sizes": "512x512", "purpose": "maskable"},
                                     {"src": "/i48.png", "sizes": "48x48"}]})
        self.assertEqual(lg.manifest_icons(text, "https://www.krellinst.org/site.webmanifest"),
                         [("manifest", "https://www.krellinst.org/i512.png"),
                          ("manifest", "https://www.krellinst.org/i192.png")])
        self.assertEqual(lg.manifest_icons("not json", "https://k/"), [])


class ImageSizeTest(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(lg.image_size(png(360, 120)), (360, 120))
        self.assertEqual(lg.image_size(gif(16, 16)), (16, 16))
        self.assertEqual(lg.image_size(jpeg(200, 80)), (200, 80))
        self.assertEqual(lg.image_size(webp_vp8x(256, 128)), (256, 128))
        self.assertEqual(lg.image_size(ico(16, 32, 48)), (48, 48))
        self.assertEqual(lg.image_size(ico(16, 0)), (256, 256))  # 0 means 256 in an ICO directory
        self.assertIsNone(lg.image_size(b"<html>not an image</html>"))

    def test_judge_mirrors_site(self):
        self.assertEqual(lg.judge(200, "image/png", png(360, 360)), (True, 360, "ok"))
        self.assertEqual(lg.judge(200, "image/svg+xml; charset=utf-8", b"<svg/>"), (True, 0, "ok"))
        self.assertEqual(lg.judge(200, "image/x-icon", ico(16, 32)), (False, 32, "small_32"))
        self.assertEqual(lg.judge(200, "image/png", png(64, 20)), (True, 64, "ok"))  # longer side
        self.assertEqual(lg.judge(404, "image/png", png(16, 16)), (False, 0, "http_404"))
        self.assertEqual(lg.judge(200, "text/html", b"<html>"), (False, 0, "type"))
        self.assertEqual(lg.judge(200, "image/png", png(512, 512) + b"\x00" * lg.MAX_BYTES), (False, 0, "too_large"))
        self.assertEqual(lg.judge(200, "image/png", b"garbage"), (False, 0, "unreadable"))

    def test_definitive(self):
        self.assertTrue(lg.definitive(404, None))
        self.assertTrue(lg.definitive(200, None))
        self.assertTrue(lg.definitive(200, "too_large"))
        self.assertFalse(lg.definitive(200, "IncompleteRead"))
        for status in (None, 403, 429, 503):
            self.assertFalse(lg.definitive(status, None))


class LogoRecordTransitionsTest(unittest.TestCase):
    CRISP = {"state": "crisp", "url": "https://k/logo.png", "source": "ld_logo", "px": 360, "checked_at": "2026-06-01"}

    def test_found_is_crisp(self):
        rec = lg.next_logo(None, {"url": "https://k/l.svg", "source": "svg_icon", "px": 0}, {}, False, DAY)
        self.assertEqual(rec, {"state": "crisp", "url": "https://k/l.svg", "source": "svg_icon", "px": 0,
                               "checked_at": DAY})

    def test_all_definitive_none(self):
        rec = lg.next_logo(None, None, {"https://k/f.ico": "small_32"}, False, DAY)
        self.assertEqual((rec["state"], rec["rejected"]), ("none", {"https://k/f.ico": "small_32"}))

    def test_crisp_to_none_when_logo_gone(self):
        rec = lg.next_logo(self.CRISP, None, {"https://k/logo.png": "http_404"}, False, DAY)
        self.assertEqual(rec["state"], "none")

    def test_failed_read_keeps_crisp(self):
        rec = lg.next_logo(self.CRISP, None, {}, True, DAY)
        self.assertEqual((rec["state"], rec["url"], rec["last_attempt"]), ("crisp", "https://k/logo.png", DAY))

    def test_failed_without_earlier_logo(self):
        self.assertEqual(lg.next_logo(None, None, {}, True, DAY)["state"], "failed")
        self.assertEqual(lg.next_logo({"state": "none"}, None, {}, True, DAY)["state"], "failed")

    def test_rejected_capped(self):
        rej = {"https://k/%d.png" % i: "small_16" for i in range(10)}
        self.assertEqual(len(lg.next_logo(None, None, rej, False, DAY)["rejected"]), lg.MAX_REJECTED)

    def test_host_record_keeps_logo_on_failed_and_blocked_reads(self):
        ok = on.next_record(None, "ok", TODAY, "https://k/", ("Krell Institute", "title"), self.CRISP)
        self.assertEqual(ok["logo"], self.CRISP)
        for outcome in ("failed", "robots"):
            self.assertEqual(on.next_record(ok, outcome, TODAY, "https://k/")["logo"], self.CRISP)
        no_name = on.next_record(None, "ok", TODAY, "https://k/", None, self.CRISP)
        self.assertEqual(on.next_record(no_name, "failed", TODAY, "https://k/")["logo"], self.CRISP)

    def test_ok_read_without_logo_judgement_keeps_earlier_logo(self):
        ok = on.next_record(None, "ok", TODAY, "https://k/", None, self.CRISP)
        self.assertEqual(on.next_record(ok, "ok", TODAY, "https://k/")["logo"], self.CRISP)

    def test_record_before_logos_is_due(self):
        old = on.next_record(None, "ok", TODAY, "https://k/", ("Krell Institute", "title"))
        self.assertTrue(on.due(old, TODAY))
        new = on.next_record(None, "ok", TODAY, "https://k/", ("Krell Institute", "title"), self.CRISP)
        self.assertFalse(on.due(new, TODAY))
        failed = on.next_record(None, "failed", TODAY, "https://k/")
        self.assertFalse(on.due(failed, TODAY))  # a failed read keeps its backoff


class ServeTest(unittest.TestCase):
    TINY = "https://www.krellinst.org/favicon.ico"
    GOOD = "https://www.krellinst.org/logo.png"

    def view(self, state, url=None, rejected=()):
        logo = {"state": state, "checked_at": DAY}
        if url:
            logo.update(url=url, source="ld_logo", px=300)
        if rejected:
            logo["rejected"] = {u: "small_16" for u in rejected}
        return lg.row_view(logo)

    def test_unchecked_host_keeps_earlier_rule(self):
        self.assertEqual(lg.serve(self.TINY, None, S2), self.TINY)
        self.assertEqual(lg.serve(None, None, S2), S2)

    def test_host_crisp_logo_beats_tiny_stored(self):
        self.assertEqual(lg.serve(self.TINY, self.view("crisp", self.GOOD), S2), self.GOOD)

    def test_stored_known_crisp_first(self):
        self.assertEqual(lg.serve(self.GOOD, self.view("crisp", self.GOOD), S2), self.GOOD)

    def test_known_bad_stored_dropped(self):
        self.assertIsNone(lg.serve(self.TINY, self.view("none", rejected=[self.TINY]), S2))

    def test_unknown_stored_kept(self):
        other = "https://www.krellinst.org/csgf/mark.png"
        self.assertEqual(lg.serve(other, self.view("none", rejected=[self.TINY]), S2), other)

    def test_s2_not_served_for_checked_host_without_logo(self):
        self.assertIsNone(lg.serve(None, self.view("none"), S2))
        self.assertIsNone(lg.serve(S2, self.view("none"), S2))

    def test_failed_check_keeps_fallbacks_except_bad(self):
        self.assertEqual(lg.serve(None, self.view("failed"), S2), S2)
        self.assertEqual(lg.serve(self.TINY, self.view("failed", rejected=[self.TINY]), S2), S2)

    def test_stored_logo_of_another_organisation_never_served(self):
        page_host = "texas.gov"
        self.assertIsNone(lg.serve("https://ourdakotadreams.com/logo.png", None, None, page_host))
        self.assertEqual(lg.serve("https://ourdakotadreams.com/logo.png", None, S2, page_host), S2)
        self.assertIsNone(lg.serve("https://www.bcgame-online-betting.com/x.png", None, None, "uram.org"))
        kept = ["https://www.texas.gov/l.png", "https://cdn.prod.website-files.com/1/l.png",
                "https://www.gstatic.com/images/l.png", "https://i0.wp.com/texas.gov/l.png"]
        for url in kept:
            self.assertEqual(lg.serve(url, None, None, page_host), url)

    def test_row_view(self):
        self.assertIsNone(lg.row_view(None))
        self.assertIsNone(lg.row_view({"state": "bogus"}))
        self.assertEqual(self.view("crisp", self.GOOD)["url"], self.GOOD)

    def test_rowshape_serves_host_logo(self):
        row = {"record_type": "programme", "programme_name": "CSGF", "official_url": "https://www.krellinst.org/csgf/",
               "logo_url": self.TINY, "host_logo": self.view("crisp", self.GOOD)}
        self.assertEqual(rowshape.to_standard(row)["logo"], self.GOOD)
        row["host_logo"] = self.view("none", rejected=[self.TINY])
        self.assertIsNone(rowshape.to_standard(row)["logo"])
        del row["host_logo"]
        self.assertEqual(rowshape.to_standard(row)["logo"], self.TINY)
        row["logo_url"] = "https://www.janestreet.com/logo.png"  # another organisation's mark on the programme page
        self.assertEqual(rowshape.to_standard(row)["logo"], "https://www.google.com/s2/favicons?domain=www.krellinst.org&sz=128")


def fake_fetch(pages):
    calls = []

    def fetch(url):
        calls.append(url)
        if url not in pages:
            return 404, url, "", "http_404"
        return 200, url, pages[url], None
    fetch.calls = calls
    return fetch


def fake_images(images):
    calls = []

    def fetch(url):
        calls.append(url)
        value = images.get(url)
        if value is None:
            return 404, url, b"", "text/html", "http_404"
        if value == "down":
            return None, url, b"", "", "URLError: down"
        if value == "robots":
            return None, url, b"", "", "robots_disallow"
        ctype, body = value
        return 200, url, body, ctype, None
    fetch.calls = calls
    return fetch


def prow(**kw):
    return dict({"record_type": "programme", "programme_name": "DOE CSGF", "organizer": "Krell Institute",
                 "official_url": "https://www.krellinst.org/csgf/"}, **kw)


HOME = "https://krellinst.org/"


class LogoRunTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def run_(self, rows, home_html, images, **kw):
        fetch = fake_fetch({HOME: home_html} if home_html is not None else {})
        imgs = fake_images(images)
        out = pon.run(rows, "fellowships", now=NOW, fetch=fetch, fetch_image=imgs, state_dir=self.dir,
                      sleep=lambda s: None, allowed=lambda u: True, **kw)
        return out, imgs

    def saved(self):
        return pon.load_all(self.dir)["krellinst.org"]

    def test_first_crisp_candidate_kept(self):
        html = page('<link rel="icon" type="image/svg+xml" href="/i.svg">'
                    '<link rel="apple-touch-icon" href="/a.png">')
        rows = [prow(logo_url="https://www.krellinst.org/favicon.ico")]
        out, imgs = self.run_(rows, html, {"https://krellinst.org/i.svg": ("image/svg+xml", b"<svg/>")})
        self.assertEqual(imgs.calls, ["https://krellinst.org/i.svg"])
        self.assertEqual(self.saved()["logo"]["url"], "https://krellinst.org/i.svg")
        self.assertEqual(rows[0]["host_logo"]["source"], "svg_icon")
        self.assertEqual(rowshape.to_standard(rows[0])["logo"], "https://krellinst.org/i.svg")
        self.assertEqual((out["logo_crisp"], out["crisp_logo_rows"]), (1, 1))

    def test_small_first_candidate_then_second(self):
        html = page('<link rel="apple-touch-icon" href="/a.png">', '<header><img class="logo" src="/logo.png"></header>')
        self.run_([prow()], html, {"https://krellinst.org/a.png": ("image/png", png(32, 32)),
                                   "https://krellinst.org/logo.png": ("image/png", png(400, 100))})
        logo = self.saved()["logo"]
        self.assertEqual((logo["url"], logo["px"], logo["rejected"]),
                         ("https://krellinst.org/logo.png", 400, {"https://krellinst.org/a.png": "small_32"}))

    def test_at_most_two_candidates_then_stored(self):
        html = page('<link rel="apple-touch-icon" sizes="180x180" href="/a.png">'
                    '<link rel="apple-touch-icon" sizes="152x152" href="/b.png">'
                    '<link rel="apple-touch-icon" sizes="120x120" href="/c.png">')
        stored = "https://www.krellinst.org/csgf/logo.png"
        out, imgs = self.run_([prow(logo_url=stored)], html, {stored: ("image/png", png(200, 200))})
        self.assertEqual(imgs.calls, ["https://krellinst.org/a.png", "https://krellinst.org/b.png", stored])
        self.assertEqual(self.saved()["logo"]["source"], "row")

    def test_no_candidates_tries_conventional_icon(self):
        out, imgs = self.run_([prow()], page(), {"https://krellinst.org/favicon.ico": ("image/x-icon", ico(16, 0))})
        self.assertEqual(imgs.calls, ["https://krellinst.org/apple-touch-icon.png", "https://krellinst.org/favicon.ico"])
        self.assertEqual((self.saved()["logo"]["source"], self.saved()["logo"]["px"]), ("favicon_default", 256))
        self.run_([prow()], page(), {}, )  # not due again: no further reads
        d = tempfile.mkdtemp()
        pon.run([prow()], "fellowships", now=NOW, fetch=fake_fetch({HOME: page()}), fetch_image=fake_images({}),
                state_dir=d, sleep=lambda s: None, allowed=lambda u: True)
        self.assertEqual(pon.load_all(d)["krellinst.org"]["logo"]["state"], "none")
        self.assertFalse(any("google.com/s2" in u for u in imgs.calls))

    def test_manifest_read_only_without_other_candidates(self):
        html = page('<link rel="manifest" href="/m.json">')
        fetch = fake_fetch({HOME: html, "https://krellinst.org/m.json": json.dumps(
            {"icons": [{"src": "/i512.png", "sizes": "512x512"}]})})
        imgs = fake_images({"https://krellinst.org/i512.png": ("image/png", png(512, 512))})
        pon.run([prow()], "fellowships", now=NOW, fetch=fetch, fetch_image=imgs, state_dir=self.dir,
                sleep=lambda s: None, allowed=lambda u: True)
        self.assertIn("https://krellinst.org/m.json", fetch.calls)
        self.assertEqual(self.saved()["logo"]["source"], "manifest")

    def test_manifest_read_when_only_header_or_plain_icons(self):
        html = page('<link rel="manifest" href="/m.json"><link rel="icon" href="/favicon.ico">')
        fetch = fake_fetch({HOME: html, "https://krellinst.org/m.json": json.dumps(
            {"icons": [{"src": "/i512.png", "sizes": "512x512"}]})})
        imgs = fake_images({"https://krellinst.org/i512.png": ("image/png", png(512, 512))})
        pon.run([prow()], "fellowships", now=NOW, fetch=fetch, fetch_image=imgs, state_dir=self.dir,
                sleep=lambda s: None, allowed=lambda u: True)
        self.assertEqual(imgs.calls, ["https://krellinst.org/i512.png"])
        self.assertEqual(self.saved()["logo"]["source"], "manifest")

    def test_failed_image_read_keeps_earlier_logo(self):
        crisp = {"state": "crisp", "url": "https://krellinst.org/logo.png", "source": "header_img", "px": 400,
                 "checked_at": "2026-01-01"}
        old = on.next_record(None, "ok", date(2026, 1, 1), HOME, ("Krell Institute", "title"), crisp)
        pon.save("fellowships", {"krellinst.org": old}, self.dir)
        html = page(body='<header><img class="logo" src="/logo.png"></header>')
        rows = [prow()]
        self.run_(rows, html, {"https://krellinst.org/logo.png": "down"})
        logo = self.saved()["logo"]
        self.assertEqual((logo["state"], logo["url"], logo["last_attempt"]), ("crisp", crisp["url"], DAY))
        self.assertEqual(rowshape.to_standard(rows[0])["logo"], crisp["url"])

    def test_robots_blocked_image_is_failed_not_bad(self):
        html = page(body='<header><img class="logo" src="/logo.png"></header>')
        self.run_([prow()], html, {"https://krellinst.org/logo.png": "robots"})
        logo = self.saved()["logo"]
        self.assertEqual((logo["state"], logo.get("rejected")), ("failed", None))

    def test_failed_homepage_keeps_logo(self):
        crisp = {"state": "crisp", "url": "https://krellinst.org/logo.png", "source": "header_img", "px": 400,
                 "checked_at": "2026-01-01"}
        old = on.next_record(None, "ok", date(2026, 1, 1), HOME, None, crisp)
        pon.save("fellowships", {"krellinst.org": old}, self.dir)
        out, imgs = self.run_([prow()], None, {})
        self.assertEqual((self.saved()["state"], self.saved()["logo"]), ("fetch_failed", crisp))
        self.assertEqual(imgs.calls, [])

    def test_no_image_fetcher_in_tests_reads_no_images(self):
        fetch = fake_fetch({HOME: page(body='<header><img class="logo" src="/logo.png"></header>')})
        pon.run([prow()], "fellowships", now=NOW, fetch=fetch, state_dir=self.dir, sleep=lambda s: None,
                allowed=lambda u: True)
        self.assertEqual(self.saved()["logo"]["state"], "failed")

    def test_logo_host_rules(self):
        self.assertEqual(pon.logo_host(prow()), "krellinst.org")
        self.assertEqual(pon.logo_host(prow(official_url="https://devpost.com/x")), "")
        self.assertEqual(pon.logo_host(prow(official_url="https://boards.greenhouse.io/x")), "")
        self.assertEqual(pon.logo_host({"record_type": "job", "official_url": "https://krellinst.org/"}), "")
        self.assertEqual(pon.logo_host({"record_type": "hackathon", "official_url": "https://hack.mit.edu/"}),
                         "hack.mit.edu")


class PoliteReaderImageTest(unittest.TestCase):
    def test_image_reads(self):
        imgs = fake_images({"https://k.org/a.png": ("image/png", png(80, 80)), "https://k.org/r.png": "robots"})
        reader = PoliteReader(fake_fetch({}), fp.Budget(10, sleep=lambda s: None), allowed=lambda u: True,
                              fetch_image=imgs)
        self.assertEqual(reader.image("https://k.org/a.png")[:2], ("ok", 200))
        self.assertEqual(reader.image("https://k.org/r.png")[0], "robots")
        self.assertEqual(reader.image("https://k.org/missing.png")[:2], ("failed", 404))

    def test_too_large_image_is_rejected_not_failed(self):
        imgs = fake_images({})
        imgs_big = lambda u: (200, u, b"", "image/png", "too_large")  # noqa: E731
        html = page(body='<header><img class="logo" src="/logo.png"></header>')
        d = tempfile.mkdtemp()
        pon.run([prow()], "fellowships", now=NOW, fetch=fake_fetch({HOME: html}), fetch_image=imgs_big,
                state_dir=d, sleep=lambda s: None, allowed=lambda u: True)
        logo = pon.load_all(d)["krellinst.org"]["logo"]
        self.assertEqual((logo["state"], logo["rejected"]["https://krellinst.org/logo.png"]), ("none", "too_large"))
        self.assertEqual(imgs.calls, [])

    def test_without_fetcher_or_budget_skipped(self):
        reader = PoliteReader(fake_fetch({}), fp.Budget(0, sleep=lambda s: None), allowed=lambda u: True)
        self.assertEqual(reader.image("https://k.org/a.png")[0], "skipped")


class FakeResp:
    def __init__(self, code, body, headers):
        self.code, self.body, self.headers = code, body, headers

    def getcode(self):
        return self.code

    def read(self, n=-1):
        return self.body[:n] if n >= 0 else self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FetchBytesTest(unittest.TestCase):
    def opener(self, answers):
        def open_(req, timeout):
            code, body, headers = answers[req.full_url]
            if code >= 300:
                raise urllib.error.HTTPError(req.full_url, code, "x", headers, BytesIO(b""))
            return FakeResp(code, body, headers)
        return open_

    def test_redirect_and_body(self):
        op = self.opener({"https://k.org/a.png": (301, b"", {"Location": "/b.png"}),
                          "https://k.org/b.png": (200, png(90, 90), {"Content-Type": "image/png"})})
        status, final, body, ctype, err = webfetch.fetch_bytes("https://k.org/a.png", 1000, opener=op)
        self.assertEqual((status, final, ctype, err, lg.image_size(body)),
                         (200, "https://k.org/b.png", "image/png", None, (90, 90)))

    def test_too_large_and_404(self):
        op = self.opener({"https://k.org/big.png": (200, b"x" * 2000, {"Content-Type": "image/png"}),
                          "https://k.org/no.png": (404, b"", {"Content-Type": "text/html"})})
        self.assertEqual(webfetch.fetch_bytes("https://k.org/big.png", 1000, opener=op)[4], "too_large")
        self.assertEqual(webfetch.fetch_bytes("https://k.org/no.png", 1000, opener=op)[0], 404)


class AggregatorTest(unittest.TestCase):
    def test_chinese_scholarship_council_directory_is_aggregator(self):
        self.assertTrue(aggregators.is_aggregator_url("https://www.chinesescholarshipcouncil.com/"))
        self.assertFalse(aggregators.is_aggregator_host("csc.edu.cn"))
        row = {"record_type": "programme", "official_url": "https://www.chinesescholarshipcouncil.com/"}
        self.assertTrue(aggregators.aggregator_only(row))
        self.assertIsNone(rowshape.clean_logo("https://www.chinesescholarshipcouncil.com/logo.png"))


if __name__ == "__main__":
    unittest.main()
