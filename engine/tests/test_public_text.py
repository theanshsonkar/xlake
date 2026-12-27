import json
import unittest

from core.public_text import without_emails


class WithoutEmails(unittest.TestCase):
    def test_addresses_go_and_the_rest_stays(self):
        self.assertEqual(without_emails("Write to jane.doe@uni.edu. By 1 May\n"), "Write to [removed]. By 1 May\n")
        self.assertEqual(without_emails('<a href="mailto:a@b.ac.in">'), '<a href="mailto:[removed]">')

    def test_json_stays_valid_after_an_escape(self):
        text = json.dumps({"q": "Contact:\norg@x.org\tb@y.org \u00e9 \\"})
        self.assertEqual(json.loads(without_emails(text)), {"q": "Contact:\n[removed]\t[removed] \u00e9 \\"})

    def test_links_and_image_names_are_kept(self):
        for text in ("https://x.org/list/users@lists.x.org/1", "logo@2x.png", "cropped-WHITE@1X.PNG", "@handle", "a @ b"):
            self.assertEqual(without_emails(text), text)


if __name__ == "__main__":
    unittest.main()
