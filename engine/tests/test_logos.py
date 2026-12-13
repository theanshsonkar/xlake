import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import logos  # noqa: E402
from pipeline import rowshape  # noqa: E402
from tests.test_rowshape import prog  # noqa: E402

BANNERS = (
    "https://www.lpi.usra.edu/lpiintern/images/social.jpg",
    "https://cscuk.fcdo.gov.uk/wp-content/uploads/2022/02/Yoast-social-logo.jpg",
    "https://vfw-org-x.azurefd.net/-/media/VFWSite/Images/VFW-Logos/VFW-Red-Logo-on-White_Open-Graph.png",
    "https://x.org/og.png", "https://x.org/img/OG-Image.png", "https://x.org/ogimage.png",
    "https://x.org/share/a.png", "https://x.org/a/hero_1.jpg", "https://x.org/Cover.jpg",
    "https://x.org/twitter-card.png", "https://x.org/featured.jpg",
    "https://x.org/thumbnail.png", "https://x.org/opengraph.png", "https://x.org/sharing.png",
)
GOOD = (
    "https://x.org/DF-Logo.svg", "https://x.org/apple-touch-icon.png",
    "https://x.org/cropped-Sq-logo-full-colour-1.jpg", "https://x.org/ksj_2015_logo_COLOR.png",
    "https://x.org/favicon.ico", "https://x.org/512x512.png",
    "https://www.google.com/s2/favicons?domain=x.org&sz=128",
    "https://x.org/discover.png", "https://x.org/recovery-logo.png", "https://x.org/cardinal.png", "https://x.org/images/header-logo.png",
    "https://x.org/photo.png?ref=banner", "https://banner.example.org/logo.png",
)


class ShareBannerTests(unittest.TestCase):
    def test_banners_rejected(self):
        for url in BANNERS:
            self.assertTrue(logos.is_share_banner(url), url)
            self.assertIsNone(rowshape.clean_logo(url), url)

    def test_logos_kept_and_token_boundaries(self):
        for url in GOOD:
            self.assertFalse(logos.is_share_banner(url), url)
            self.assertEqual(rowshape.clean_logo(url), url)

    def test_non_strings(self):
        self.assertFalse(logos.is_share_banner(None))
        self.assertFalse(logos.is_share_banner(""))


class ProgrammeLogoFallbackTests(unittest.TestCase):
    def test_banner_falls_back_to_official_host_favicon(self):
        row = prog(official_url="https://www.lpi.usra.edu/lpiintern/",
                   logo_url="https://www.lpi.usra.edu/lpiintern/images/social.jpg")
        logo = rowshape.to_standard(row)["logo"]
        self.assertEqual(logo, "https://www.google.com/s2/favicons?domain=www.lpi.usra.edu&sz=128")

    def test_good_logo_wins_and_missing_logo_uses_favicon(self):
        row = prog(logo_url="https://test.org/logo.svg")
        self.assertEqual(rowshape.to_standard(row)["logo"], "https://test.org/logo.svg")
        row = prog(logo_url=None)
        self.assertIn("favicons?domain=test.org", rowshape.to_standard(row)["logo"])

    def test_aggregator_host_stays_none(self):
        self.assertIsNone(rowshape.programme_logo({"logo_url": "https://cdn.devpost.com/x.png"},
                                                  "https://devpost.com/software/x"))
        self.assertIsNone(rowshape.programme_logo({}, None))


if __name__ == "__main__":
    unittest.main()
