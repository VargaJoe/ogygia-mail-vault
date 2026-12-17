"""Recipient ceilings and exact nested MIME retention for relay helpers."""
import unittest
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

from ogygia.relay_mime import recipient_rules, rewrite_headers, select_recipients, split_mime


class RelayMimeTests(unittest.TestCase):
    def test_exact_domain_does_not_include_subdomains_and_allow_all_is_explicit(self):
        values = ["one@EXAMPLE.test", "two@sub.example.test", "qa@other.test", "one@example.test"]
        rules = recipient_rules(["*@example.test", "qa@other.test"])
        selected, skipped = select_recipients(values, rules)
        self.assertEqual(selected, ["one@example.test", "qa@other.test"])
        self.assertEqual(skipped, ["two@sub.example.test"])
        self.assertEqual(select_recipients(values, recipient_rules(["*"]))[1], [])
        self.assertEqual(select_recipients(values, [])[0], [])

    def test_invalid_or_multiple_addresses_cannot_become_an_exact_rule(self):
        for value in ["a@example.test,b@example.test", "*@.bad", "*@example.test\r\nBcc: other@test.test", "**@test.test"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                recipient_rules([value])

    def test_header_rewrite_keeps_multipart_body_and_cid_bytes_exact(self):
        source = EmailMessage(policy=policy.SMTP)
        source["From"] = "Original Sender <original@example.test>"
        source["To"] = "visible@example.test"
        source["Bcc"] = "hidden@example.test"
        source["Subject"] = "Original subject"
        source["DKIM-Signature"] = "a=disposable; b=invalid-after-header-change"
        source.set_content("A plain body")
        source.add_alternative('<table><tr><td><img src="cid:logo"></td></tr></table>', subtype="html")
        source.get_payload()[1].add_related(b"\x00\xfffixture-logo", maintype="image", subtype="png", cid="<logo>")
        source.add_attachment(b"\x00\xffattachment", maintype="application", subtype="octet-stream", filename="fixture.bin")
        raw = source.as_bytes()
        result = rewrite_headers(raw, {"From": "Relay <relay@example.test>", "To": "qa@example.test", "Bcc": None}, remove={"dkim-signature"})
        self.assertEqual(split_mime(result)[1], split_mime(raw)[1])
        before, after = (BytesParser(policy=policy.default).parsebytes(value) for value in (raw, result))
        self.assertEqual([(part.get_content_type(), part.get_payload(decode=True)) for part in before.walk()],
                         [(part.get_content_type(), part.get_payload(decode=True)) for part in after.walk()])
        self.assertEqual(after["From"].addresses[0].addr_spec, "relay@example.test")
        self.assertEqual(str(after["Subject"]), "Original subject")
        self.assertIsNone(after["Bcc"])
        self.assertIsNone(after["DKIM-Signature"])

    def test_lf_headers_preserve_body_including_binary_line_endings(self):
        raw = b"From: a@example.test\nContent-Type: application/octet-stream\nX-Keep: one\n two\n\n\x00raw\nbody\r\n\xff"
        result = rewrite_headers(raw, {"From": "b@example.test"})
        self.assertEqual(split_mime(result)[1], split_mime(raw)[1])
        self.assertIn(b"X-Keep: one\n two\n", result)


if __name__ == "__main__":
    unittest.main()
