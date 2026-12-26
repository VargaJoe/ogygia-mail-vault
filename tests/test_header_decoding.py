import unittest

from ogygia.sync import SyncEngine


class HeaderDecodingTests(unittest.TestCase):
    def parse(self, headers: bytes) -> dict:
        raw = headers + b"\r\n\r\nBody\r\n"
        message = SyncEngine._parse_message(raw, "42", "INBOX", 1)["email"]
        self.assertEqual(message["raw_mime"], raw)
        self.assertEqual(message["raw_headers"], headers.decode("utf-8"))
        return message

    def test_adjacent_encoded_words_across_charsets(self):
        for separator in (b" ", b"\r\n\t"):
            with self.subTest(separator=separator):
                message = self.parse(
                    b"Subject: =?utf-8?Q?Ogy?=" + separator + b"=?iso-8859-1?Q?gia?="
                )
                self.assertEqual(message["subject"], "Ogygia")

    def test_plain_text_and_encoded_spaces(self):
        message = self.parse(
            b"Subject: Re:  =?utf-8?Q?Gy=C5=91r_?= =?iso-8859-1?Q?ny=E1r?= (2026)\r\n"
            b"From: =?utf-8?B?TsOzcmE=?= <nora@example.test>"
        )
        self.assertEqual(message["subject"], "Re:  Győr nyár (2026)")
        self.assertEqual(message["sender"], "Nóra <nora@example.test>")

    def test_folding_at_plain_and_encoded_boundaries(self):
        message = self.parse(
            b"To: Team\r\n =?utf-8?Q?Gy=C5=91r?=\r\n <team@example.test>\r\n"
            b"Cc: Support\r\n <support@example.test>"
        )
        self.assertEqual(message["recipients"], "Team Győr <team@example.test>")
        self.assertEqual(message["cc"], "Support <support@example.test>")

    def test_raw_utf8_and_mislabeled_utf8(self):
        message = self.parse(
            "Subject: Őszi\r\n levél\r\n"
            "From: =?iso-8859-1?Q?N=C3=B3ra?= <nora@example.test>".encode("utf-8")
        )
        self.assertEqual(message["subject"], "Őszi levél")
        self.assertEqual(message["sender"], "Nóra <nora@example.test>")

    def test_raw_utf8_alongside_encoded_words(self):
        message = self.parse(
            "Subject: Ősz  =?utf-8?Q?Gy?=\r\n\t=?utf-8?Q?=C5=91r?= környékén\r\n"
            "From: =?iso-8859-1?Q?N=F3ra?= Őri <nora@example.test>".encode()
        )
        self.assertEqual(message["subject"], "Ősz  Győr környékén")
        self.assertEqual(message["sender"], "Nóra Őri <nora@example.test>")

    def test_encoded_text_that_looks_like_an_encoded_word_is_decoded_once(self):
        message = self.parse(b"Subject: =?utf-8?Q?=3D=3Futf-8=3FQ=3Fhello=3F=3D?=")
        self.assertEqual(message["subject"], "=?utf-8?Q?hello?=")
