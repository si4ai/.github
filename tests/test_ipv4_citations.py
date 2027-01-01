"""four-part dotted numbers that cite a spec section, a version, or an OID
are not IPv4 addresses; bare and network-context IPv4 addresses still fail.

Both scanners are checked: check_hygiene (range report) and check_pack
(which check_pr_text uses for PR titles and bodies).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import check_hygiene  # noqa: E402
import check_pack  # noqa: E402

# built at run time so this file holds no literal address-shaped token.
A = ".".join(["4", "2", "1", "6"])
B = ".".join(["4", "2", "1", "7"])
C = ".".join(["8", "8", "8", "8"])
D = ".".join(["192", "168", "1", "5"])

CITATIONS = [
    "RFC 5280 " + A + "/" + B,
    "- fixed parsing per RFC 5280 " + A + "/" + B + " (upstream changelog)",
    "SECTION " + A + ", " + B,
    "see clause " + A,
    "ISO 8601 " + A,
    "IEEE 754 " + A,
    "FIPS 140-3 " + A,
    "NIST SP 800-53 " + A,
    "rfc 5280 " + A,
    "v" + A,
    "version " + A,
    "ver " + A,
    "release " + A,
    "build " + A,
    "dep==" + A,
    "dep>=" + A,
    "dep<=" + A,
    "dep~=" + A,
    "dep!=" + A,
    "OID " + A,
    "oid " + ".".join(["2", "5", "29", "17"]),
    ".".join(["1", "3", "6", "1", "4", "1"]),
    ".".join(["1", "2", "840", "113549", "1", "1", "11"]),
    "first line\nRFC 5280 " + A,
]

ADDRESSES = [
    A,
    C,
    D,
    "connect to " + A + " now.",
    "http://" + A,
    "https://" + A + "/path",
    A + ":443",
    "ssh " + A,
    "host=" + A,
    A + "/24",
    A + "/8",
    "RFC 5280 http://" + A,
    "RFC 5280 " + A + ":443",
    "section ssh " + A,
    "OID host=" + A,
    "RFC 5280 " + A + "/24",
    "v" + A + ":443",
    "version " + A + "/24",
    "first line " + C + "\nRFC 5280 " + A,
]


class CitationTests(unittest.TestCase):
    def scanners(self):
        return (check_hygiene, check_pack)

    def test_citations_are_not_addresses(self) -> None:
        for mod in self.scanners():
            for text in CITATIONS:
                with self.subTest(mod=mod.__name__, text=text):
                    self.assertFalse(mod.text_has_forbidden_address(text))

    def test_addresses_still_fail(self) -> None:
        for mod in self.scanners():
            for text in ADDRESSES:
                with self.subTest(mod=mod.__name__, text=text):
                    self.assertTrue(mod.text_has_forbidden_address(text))

    def test_documentation_ranges_still_pass(self) -> None:
        for mod in self.scanners():
            self.assertFalse(mod.text_has_forbidden_address(".".join(["192", "0", "2", "1"])))


if __name__ == "__main__":
    unittest.main()
