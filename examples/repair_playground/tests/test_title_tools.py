import unittest

from title_tools import normalize_title


class NormalizeTitleTests(unittest.TestCase):
    def test_strips_outer_spaces(self) -> None:
        self.assertEqual(normalize_title("  DevLoop  "), "DevLoop")

    def test_rejects_empty_titles(self) -> None:
        with self.assertRaises(ValueError):
            normalize_title("   ")


if __name__ == "__main__":
    unittest.main()
