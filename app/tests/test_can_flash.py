from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from can_flash import load_hex_image


def hex_record(kind, offset, payload=b""):
    record = bytes((len(payload),)) + offset.to_bytes(2, "big") + bytes((kind,)) + payload
    return ":" + (record + bytes((-sum(record) & 0xFF,))).hex()


class HexImageTests(unittest.TestCase):
    def load_payload(self, entry, code):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "app.hex"
            path.write_text("\n".join((
                hex_record(4, 0, b"\x00\x12"),
                hex_record(0, 0, entry),
                hex_record(0, 0x10, code),
                hex_record(1, 0),
            )), encoding="ascii")
            return load_hex_image(path)

    def test_ti_16_bit_words_are_sent_low_byte_first(self):
        image = self.load_payload(bytes.fromhex("00 49 00 08"), bytes.fromhex("56 1F"))
        self.assertEqual(image[:4], bytes.fromhex("49 00 08 00"))
        self.assertEqual(image[4:16], b"\xff" * 12)
        self.assertEqual(image[16:18], bytes.fromhex("1F 56"))

    def test_low_byte_first_image_is_preserved(self):
        image = self.load_payload(bytes.fromhex("49 00 08 00"), bytes.fromhex("1F 56"))
        self.assertEqual(image[:4], bytes.fromhex("49 00 08 00"))
        self.assertEqual(image[16:18], bytes.fromhex("1F 56"))

    def test_branch_to_missing_code_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "codestart"):
            self.load_payload(bytes.fromhex("00 49 00 07"), bytes.fromhex("56 1F"))

    def test_partial_ti_word_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "16 位字"):
            self.load_payload(bytes.fromhex("00 49 00 08"), bytes.fromhex("56 1F 76"))
