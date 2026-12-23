import unittest

from src.core.app_info import PATREON_URL


class CreatorSupportTests(unittest.TestCase):
    def test_support_uses_main_creator_page(self):
        self.assertEqual(PATREON_URL, "https://www.patreon.com/DeadOnTheInside")
