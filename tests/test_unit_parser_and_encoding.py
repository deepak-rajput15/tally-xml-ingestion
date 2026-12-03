"""Unit tests for encoding detection, XML sanitization, multipart parsing, and parser rules."""

from __future__ import annotations

import codecs
import io
import unittest

from tally_ingestor.encoding import decode_and_sanitize_xml
from tally_ingestor.errors import BadRequestError, PayloadTooLargeError, UnprocessableDocumentError
from tally_ingestor.http_multipart import parse_multipart_file
from tally_ingestor.xml_parser import parse_tally_xml


class EncodingAndParserUnitTests(unittest.TestCase):
    def test_utf16_be_bom_and_hex_control_ref_sanitization(self) -> None:
        xml_str = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            "<ENVELOPE><BODY><DATA><COLLECTION>"
            "<VOUCHER><DATE>20260719</DATE><NARRATION>A&#x1F;B&#4;C</NARRATION></VOUCHER>"
            "</COLLECTION></DATA></BODY></ENVELOPE>"
        )
        raw = codecs.BOM_UTF16_BE + xml_str.encode("utf-16-be")
        decoded = decode_and_sanitize_xml(raw)
        self.assertEqual(decoded.detected_encoding, "UTF-16BE")
        self.assertEqual(len(decoded.issues), 1)
        self.assertEqual(decoded.issues[0].code, "XML_CONTROL_CHAR_SANITIZED")

        parsed = parse_tally_xml(decoded.text)
        self.assertEqual(len(parsed.vouchers), 1)
        self.assertEqual(parsed.vouchers[0].narration, "ABC")

    def test_multi_voucher_index_order_and_response_succeeded(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <ENVELOPE><BODY><DATA><COLLECTION>
          <VOUCHER VCHTYPE="Receipt" ACTION="Create"><VOUCHERNUMBER>V1</VOUCHERNUMBER></VOUCHER>
          <VOUCHER VCHTYPE="Payment" ACTION="Alter"><VOUCHERNUMBER>V2</VOUCHERNUMBER></VOUCHER>
        </COLLECTION></DATA></BODY></ENVELOPE>"""
        parsed = parse_tally_xml(xml)
        self.assertEqual([v.voucher_index for v in parsed.vouchers], [0, 1])
        self.assertEqual([v.voucher_number for v in parsed.vouchers], ["V1", "V2"])
        self.assertEqual(parsed.vouchers[1].attr_action, "Alter")

        resp_ok = "<RESPONSE><CREATED>1</CREATED><ERRORS>0</ERRORS></RESPONSE>"
        parsed_ok = parse_tally_xml(resp_ok)
        self.assertEqual(parsed_ok.document_type, "tallyResponse")
        self.assertIsNotNone(parsed_ok.tally_response)
        self.assertEqual(parsed_ok.tally_response.business_status, "succeeded")

    def test_billion_laughs_entity_expansion_rejected(self) -> None:
        lolz = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]>'
            "<ENVELOPE><BODY><DATA><COLLECTION><VOUCHER><NARRATION>&lol2;</NARRATION></VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>"
        )
        with self.assertRaises(BadRequestError) as ctx:
            parse_tally_xml(lolz)
        self.assertEqual(ctx.exception.code, "xml_dtd_rejected")

    def test_malformed_xml_and_unsupported_envelope_rejected(self) -> None:
        with self.assertRaises(BadRequestError) as ctx:
            parse_tally_xml("<ENVELOPE><BODY></ENVELOPE>")
        self.assertEqual(ctx.exception.code, "malformed_xml")

        with self.assertRaises(UnprocessableDocumentError) as ctx2:
            parse_tally_xml("<ENVELOPE><HEADER><VERSION>1</VERSION></HEADER></ENVELOPE>")
        self.assertEqual(ctx2.exception.code, "unsupported_document_structure")

    def test_multipart_preserves_exact_utf16_bytes_and_enforces_limit(self) -> None:
        raw_payload = codecs.BOM_UTF16_LE + "<RESPONSE><ERRORS>0</ERRORS></RESPONSE>\r\n".encode("utf-16-le")
        boundary = "----UnitBoundary123"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="u16.xml"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8") + raw_payload + f"\r\n--{boundary}--\r\n".encode("utf-8")

        uploaded = parse_multipart_file(
            io.BytesIO(body),
            content_type=f"multipart/form-data; boundary={boundary}",
            content_length_header=str(len(body)),
            transfer_encoding_header=None,
            max_upload_bytes=4096,
        )
        self.assertEqual(uploaded.data, raw_payload)
        self.assertEqual(uploaded.filename, "u16.xml")

        with self.assertRaises(PayloadTooLargeError):
            parse_multipart_file(
                io.BytesIO(body),
                content_type=f"multipart/form-data; boundary={boundary}",
                content_length_header=str(len(body)),
                transfer_encoding_header=None,
                max_upload_bytes=10,
            )


if __name__ == "__main__":
    unittest.main()
