"""Behavioral unit, HTTP integration, security, and concurrency tests."""

from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import uuid

from tally_ingestor.config import Config
from tally_ingestor.server import create_server


FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def _encode_multipart(field_name: str, filename: str, payload: bytes) -> tuple[str, bytes]:
    boundary = f"----TallyTestBoundary{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
        f"Content-Type: application/xml\r\n\r\n"
    ).encode("utf-8") + payload + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return f"multipart/form-data; boundary={boundary}", body


class TallyIngestorIntegrationTests(unittest.TestCase):
    """End-to-end tests against a live local HTTP server backed by SQLite."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmpdir.name) / "test_tally.db")
        self.config = Config(
            host="127.0.0.1",
            port=0,
            db_path=self.db_path,
            migrations_dir=MIGRATIONS_DIR,
            max_upload_bytes=64 * 1024,  # 64 KiB for deterministic limit testing
            log_level="WARNING",
        )
        self.server = create_server(self.config)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
        self._tmpdir.cleanup()

    def _request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8"))
        finally:
            conn.close()

    def _upload(self, payload: bytes, filename: str = "upload.xml", field_name: str = "file") -> tuple[int, dict]:
        content_type, body = _encode_multipart(field_name, filename, payload)
        return self._request(
            "POST",
            "/api/tally/imports",
            body=body,
            headers={
                "Content-Type": content_type,
                "Content-Length": str(len(body)),
            },
        )

    def test_health_endpoint(self) -> None:
        status, body = self._request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_01_receipt_with_allocations_and_repeated_ledger_order(self) -> None:
        raw = (FIXTURES_DIR / "01_receipt_with_allocations.xml").read_bytes()
        expected_hash = hashlib.sha256(raw).hexdigest().lower()

        status, upload = self._upload(raw, filename="01_receipt.xml")
        self.assertEqual(status, 201)
        self.assertEqual(upload["documentType"], "voucherExport")
        self.assertEqual(upload["status"], "completed")
        self.assertFalse(upload["duplicate"])
        self.assertEqual(
            upload["summary"],
            {
                "vouchers": 1,
                "ledgerEntries": 2,
                "inventoryEntries": 0,
                "warnings": 0,
                "errors": 0,
            },
        )

        import_id = upload["importId"]
        d_status, details = self._request("GET", f"/api/tally/imports/{import_id}")
        self.assertEqual(d_status, 200)
        self.assertEqual(details["contentHash"], expected_hash)
        self.assertEqual(details["detectedEncoding"], "UTF-8")
        self.assertEqual(details["warnings"], [])
        self.assertEqual(details["errors"], [])

        v_status, vouchers_resp = self._request("GET", f"/api/tally/imports/{import_id}/vouchers")
        self.assertEqual(v_status, 200)
        self.assertEqual(vouchers_resp["count"], 1)
        v = vouchers_resp["items"][0]
        self.assertEqual(v["source"], {"importId": import_id, "contentHash": expected_hash, "voucherIndex": 0})
        self.assertEqual(v["attributes"], {"VCHTYPE": "Receipt", "ACTION": "Create"})
        self.assertEqual(v["date"], "20260715")
        self.assertEqual(v["voucherType"], "Receipt")
        self.assertEqual(v["voucherNumber"], "RCP-DEMO-001")
        self.assertEqual(v["partyLedgerName"], "Demo Customer")
        self.assertEqual(v["narration"], "Sanitized receipt fixture")

        # Repeated ledger entries remain separate and ordered
        self.assertEqual(len(v["ledgerEntries"]), 2)
        le0, le1 = v["ledgerEntries"]
        self.assertEqual(le0["sourceTag"], "ALLLEDGERENTRIES.LIST")
        self.assertEqual(le0["ledgerName"], "Demo Bank")
        self.assertEqual(le0["isDeemedPositive"], "No")
        self.assertEqual(le0["amount"], "1250.00")
        self.assertEqual(len(le0["bankAllocations"]), 1)
        self.assertEqual(le0["bankAllocations"][0]["name"], "UTR-DEMO-001")
        self.assertEqual(le0["bankAllocations"][0]["amount"], "1250.00")
        self.assertEqual(le0["billAllocations"], [])
        self.assertEqual(le0["rateDetails"], [])

        self.assertEqual(le1["ledgerName"], "Demo Customer")
        self.assertEqual(le1["isDeemedPositive"], "Yes")
        self.assertEqual(le1["amount"], "-1250.00")
        self.assertEqual(len(le1["billAllocations"]), 1)
        self.assertEqual(le1["billAllocations"][0], {"name": "INV-DEMO-001", "billType": "Agst Ref", "amount": "-1250.00"})
        self.assertEqual(le1["bankAllocations"], [])

    def test_02_sales_invoice_nested_ownership_and_unknown_node_warning(self) -> None:
        raw = (FIXTURES_DIR / "02_sales_invoice_nested.xml").read_bytes()
        status, upload = self._upload(raw, filename="02_sales.xml")
        self.assertEqual(status, 201)
        self.assertEqual(
            upload["summary"],
            {
                "vouchers": 1,
                "ledgerEntries": 3,
                "inventoryEntries": 1,
                "warnings": 1,  # PERSISTEDVIEW retained in raw XML but not normalized
                "errors": 0,
            },
        )

        import_id = upload["importId"]
        v_status, vouchers_resp = self._request("GET", f"/api/tally/imports/{import_id}/vouchers")
        self.assertEqual(v_status, 200)
        v = vouchers_resp["items"][0]

        # LEDGERENTRIES.LIST sourceTag and distinct RATEDETAILS.LIST per parent
        self.assertEqual([le["sourceTag"] for le in v["ledgerEntries"]], ["LEDGERENTRIES.LIST"] * 3)
        self.assertEqual(v["ledgerEntries"][0]["amount"], "-118.00")
        self.assertEqual(v["ledgerEntries"][0]["billAllocations"][0]["amount"], "-118.00")
        self.assertEqual(v["ledgerEntries"][1]["rateDetails"], [{"dutyHead": "CGST", "rate": "9"}])
        self.assertEqual(v["ledgerEntries"][2]["rateDetails"], [{"dutyHead": "SGST/UTGST", "rate": "9"}])

        # Inventory entry + batch + accounting allocations + nested rate details
        inv = v["inventoryEntries"][0]
        self.assertEqual(inv["sourceTag"], "ALLINVENTORYENTRIES.LIST")
        self.assertEqual(inv["stockItemName"], "Demo Item")
        self.assertEqual(inv["actualQty"], "2 PCS")
        self.assertEqual(inv["billedQty"], "2 PCS")
        self.assertEqual(inv["rate"], "50.00/PCS")
        self.assertEqual(inv["amount"], "100.00")
        self.assertEqual(inv["batchAllocations"], [{
            "godownName": "Main Location",
            "batchName": "Primary Batch",
            "actualQty": "2 PCS",
            "billedQty": "2 PCS",
            "amount": "100.00",
        }])
        self.assertEqual(len(inv["accountingAllocations"]), 1)
        acct = inv["accountingAllocations"][0]
        self.assertEqual(acct["ledgerName"], "Demo Sales")
        self.assertEqual(acct["amount"], "100.00")
        self.assertEqual(acct["rateDetails"], [
            {"dutyHead": "CGST", "rate": "9"},
            {"dutyHead": "SGST/UTGST", "rate": "9"},
        ])
        self.assertEqual(inv["rateDetails"], [])

        # Unknown node PERSISTEDVIEW warning is attached to voucher and persisted in unknown_nodes
        self.assertEqual(len(v["warnings"]), 1)
        self.assertEqual(v["warnings"][0]["code"], "UNNORMALIZED_CHILD_NODE")
        self.assertEqual(v["warnings"][0]["path"], "VOUCHER/PERSISTEDVIEW")

        conn = sqlite3.connect(self.db_path)
        try:
            unknowns = conn.execute(
                "SELECT node_path, tag_name, voucher_index FROM unknown_nodes WHERE import_id = ?",
                (import_id,),
            ).fetchall()
            self.assertEqual(unknowns, [("VOUCHER/PERSISTEDVIEW", "PERSISTEDVIEW", 0)])
        finally:
            conn.close()

    def test_distinct_amounts_not_overwritten_and_duplicates_not_merged(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <ENVELOPE><BODY><DATA><COLLECTION>
          <VOUCHER VCHTYPE="Sales" ACTION="Create">
            <DATE>20260720</DATE>
            <VOUCHERTYPENAME>Sales</VOUCHERTYPENAME>
            <VOUCHERNUMBER>SAL-DISTINCT-1</VOUCHERNUMBER>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Same Ledger</LEDGERNAME>
              <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
              <AMOUNT>-500.00</AMOUNT>
              <CUSTOMSUBTREE><AMOUNT>999999.00</AMOUNT><DATE>19990101</DATE></CUSTOMSUBTREE>
              <BILLALLOCATIONS.LIST>
                <NAME>B1</NAME><BILLTYPE>Agst Ref</BILLTYPE><AMOUNT>-250.00</AMOUNT>
              </BILLALLOCATIONS.LIST>
              <BILLALLOCATIONS.LIST>
                <NAME>B1</NAME><BILLTYPE>Agst Ref</BILLTYPE><AMOUNT>-250.00</AMOUNT>
              </BILLALLOCATIONS.LIST>
            </ALLLEDGERENTRIES.LIST>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>Same Ledger</LEDGERNAME>
              <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
              <AMOUNT>-500.00</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
            <ALLINVENTORYENTRIES.LIST>
              <STOCKITEMNAME>Widget</STOCKITEMNAME>
              <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
              <ACTUALQTY>5 PCS</ACTUALQTY>
              <BILLEDQTY>5 PCS</BILLEDQTY>
              <RATE>20.00/PCS</RATE>
              <AMOUNT>100.00</AMOUNT>
              <RATEDETAILS.LIST><GSTRATEDUTYHEAD>CGST</GSTRATEDUTYHEAD><GSTRATE>6</GSTRATE></RATEDETAILS.LIST>
              <BATCHALLOCATIONS.LIST>
                <GODOWNNAME>G1</GODOWNNAME><BATCHNAME>B1</BATCHNAME>
                <ACTUALQTY>5 PCS</ACTUALQTY><BILLEDQTY>5 PCS</BILLEDQTY><AMOUNT>100.01</AMOUNT>
              </BATCHALLOCATIONS.LIST>
              <ACCOUNTINGALLOCATIONS.LIST>
                <LEDGERNAME>Sales A</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><AMOUNT>100.02</AMOUNT>
                <RATEDETAILS.LIST><GSTRATEDUTYHEAD>IGST</GSTRATEDUTYHEAD><GSTRATE>12</GSTRATE></RATEDETAILS.LIST>
              </ACCOUNTINGALLOCATIONS.LIST>
            </ALLINVENTORYENTRIES.LIST>
          </VOUCHER>
        </COLLECTION></DATA></BODY></ENVELOPE>""".encode("utf-8")

        status, upload = self._upload(xml, "distinct.xml")
        self.assertEqual(status, 201)
        _, vouchers_resp = self._request("GET", f"/api/tally/imports/{upload['importId']}/vouchers")
        v = vouchers_resp["items"][0]

        # Identical sibling rows are NOT deduplicated
        self.assertEqual(len(v["ledgerEntries"]), 2)
        self.assertEqual(len(v["ledgerEntries"][0]["billAllocations"]), 2)

        # Parent-child amounts stay completely isolated (and unknown subtree AMOUNT does not leak)
        self.assertEqual(v["date"], "20260720")
        self.assertEqual(v["ledgerEntries"][0]["amount"], "-500.00")
        self.assertEqual(v["ledgerEntries"][0]["billAllocations"][0]["amount"], "-250.00")
        self.assertEqual(v["inventoryEntries"][0]["amount"], "100.00")
        self.assertEqual(v["inventoryEntries"][0]["rateDetails"], [{"dutyHead": "CGST", "rate": "6"}])
        self.assertEqual(v["inventoryEntries"][0]["batchAllocations"][0]["amount"], "100.01")
        self.assertEqual(v["inventoryEntries"][0]["accountingAllocations"][0]["amount"], "100.02")
        self.assertEqual(
            v["inventoryEntries"][0]["accountingAllocations"][0]["rateDetails"],
            [{"dutyHead": "IGST", "rate": "12"}],
        )

    def test_06_duplicate_bytes_different_filename_idempotent(self) -> None:
        raw1 = (FIXTURES_DIR / "01_receipt_with_allocations.xml").read_bytes()
        raw2 = (FIXTURES_DIR / "06_duplicate_receipt.xml").read_bytes()
        self.assertEqual(raw1, raw2)

        s1, res1 = self._upload(raw1, filename="original_name.xml")
        self.assertEqual(s1, 201)
        self.assertFalse(res1["duplicate"])

        s2, res2 = self._upload(raw2, filename="completely_different_name.xml")
        self.assertEqual(s2, 200)
        self.assertTrue(res2["duplicate"])
        self.assertEqual(res2["importId"], res1["importId"])
        self.assertEqual(res2["summary"], res1["summary"])

        # Whitespace change alters exact-byte SHA-256 and produces a distinct import
        s3, res3 = self._upload(raw1 + b"\n", filename="original_name.xml")
        self.assertEqual(s3, 201)
        self.assertFalse(res3["duplicate"])
        self.assertNotEqual(res3["importId"], res1["importId"])

    def test_04_utf16_and_illegal_control_ref_and_07_utf8_bom(self) -> None:
        raw_utf16 = (FIXTURES_DIR / "04_utf16_invalid_control_ref.xml").read_bytes()
        s16, up16 = self._upload(raw_utf16, filename="utf16.xml")
        self.assertEqual(s16, 201)
        self.assertEqual(up16["summary"]["vouchers"], 1)
        self.assertGreaterEqual(up16["summary"]["warnings"], 1)

        _, det16 = self._request("GET", f"/api/tally/imports/{up16['importId']}")
        self.assertEqual(det16["detectedEncoding"], "UTF-16LE")
        self.assertTrue(any(w["code"] == "XML_CONTROL_CHAR_SANITIZED" for w in det16["warnings"]))

        _, vou16 = self._request("GET", f"/api/tally/imports/{up16['importId']}/vouchers")
        self.assertEqual(vou16["items"][0]["voucherNumber"], "JRN-DEMO-UTF16")
        self.assertIn("Recoverable control reference", vou16["items"][0]["narration"])
        self.assertNotIn("\x04", vou16["items"][0]["narration"])

        # Verify exact original raw bytes retained in DB
        conn = sqlite3.connect(self.db_path)
        try:
            stored = conn.execute(
                "SELECT raw_bytes FROM raw_uploads WHERE import_id = ?",
                (up16["importId"],),
            ).fetchone()[0]
            self.assertEqual(bytes(stored), raw_utf16)
        finally:
            conn.close()

        # UTF-8 BOM fixture
        raw_bom = (FIXTURES_DIR / "07_utf8_bom_payment.xml").read_bytes()
        sb, upb = self._upload(raw_bom, filename="bom.xml")
        self.assertEqual(sb, 201)
        _, detb = self._request("GET", f"/api/tally/imports/{upb['importId']}")
        self.assertEqual(detb["detectedEncoding"], "UTF-8-BOM")
        _, voub = self._request("GET", f"/api/tally/imports/{upb['importId']}/vouchers")
        self.assertEqual(voub["items"][0]["voucherNumber"], "PAY-DEMO-UTF8-BOM")
        self.assertEqual(voub["items"][0]["ledgerEntries"][0]["amount"], "-42.10")

    def test_03_tally_error_response_and_alternate_importresult_envelope(self) -> None:
        raw = (FIXTURES_DIR / "03_tally_error_response.xml").read_bytes()
        status, up = self._upload(raw, filename="resp.xml")
        self.assertEqual(status, 201)
        self.assertEqual(up["documentType"], "tallyResponse")
        self.assertEqual(up["status"], "completed")
        self.assertEqual(up["summary"]["vouchers"], 0)

        _, det = self._request("GET", f"/api/tally/imports/{up['importId']}")
        self.assertEqual(
            det["tallyResponse"],
            {
                "businessStatus": "failed",
                "counters": {
                    "CREATED": "0",
                    "ALTERED": "0",
                    "DELETED": "0",
                    "IGNORED": "1",
                    "ERRORS": "1",
                },
                "lineError": "Demo ledger does not exist",
            },
        )
        _, vouchers = self._request("GET", f"/api/tally/imports/{up['importId']}/vouchers")
        self.assertEqual(vouchers, {"items": [], "count": 0})

        # Extension 5: ENVELOPE/BODY/DATA/IMPORTRESULT success case
        alt_ok = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b"<ENVELOPE><BODY><DATA><IMPORTRESULT>"
            b"<CREATED>2</CREATED><ALTERED>0</ALTERED><DELETED>0</DELETED><IGNORED>0</IGNORED><ERRORS>0</ERRORS>"
            b"</IMPORTRESULT></DATA></BODY></ENVELOPE>"
        )
        s_ok, up_ok = self._upload(alt_ok, filename="importresult.xml")
        self.assertEqual(s_ok, 201)
        self.assertEqual(up_ok["documentType"], "tallyResponse")
        _, det_ok = self._request("GET", f"/api/tally/imports/{up_ok['importId']}")
        self.assertEqual(det_ok["tallyResponse"]["businessStatus"], "succeeded")
        self.assertEqual(det_ok["tallyResponse"]["counters"]["CREATED"], "2")

    def test_05_empty_collection_and_unknown_collection_child(self) -> None:
        raw = (FIXTURES_DIR / "05_empty_collection.xml").read_bytes()
        status, up = self._upload(raw, filename="empty.xml")
        self.assertEqual(status, 201)
        self.assertEqual(up["status"], "completed")
        self.assertEqual(up["summary"]["vouchers"], 0)

        _, vouchers = self._request("GET", f"/api/tally/imports/{up['importId']}/vouchers")
        self.assertEqual(vouchers, {"items": [], "count": 0})

        # Unknown child directly inside COLLECTION must warn without crashing or inventing vouchers
        weird_empty = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b"<ENVELOPE><BODY><DATA><COLLECTION><CUSTOMMETA>abc</CUSTOMMETA></COLLECTION></DATA></BODY></ENVELOPE>"
        )
        s2, up2 = self._upload(weird_empty, filename="unknown_col.xml")
        self.assertEqual(s2, 201)
        self.assertEqual(up2["summary"]["vouchers"], 0)
        self.assertEqual(up2["summary"]["warnings"], 1)

    def test_security_dtd_entity_rejection_size_limit_and_safe_errors(self) -> None:
        xxe = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b"<ENVELOPE><BODY><DATA><COLLECTION><VOUCHER><NARRATION>&xxe;</NARRATION></VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>"
        )
        s_xxe, body_xxe = self._upload(xxe, "xxe.xml")
        self.assertEqual(s_xxe, 400)
        self.assertEqual(body_xxe["error"]["code"], "xml_dtd_rejected")
        self.assertNotIn("/etc/passwd", json.dumps(body_xxe))

        # Upload size limit (64 KiB configured in setUp)
        oversized = b"<ENVELOPE>" + (b"A" * (70 * 1024)) + b"</ENVELOPE>"
        s_big, body_big = self._upload(oversized, "big.xml")
        self.assertEqual(s_big, 413)
        self.assertEqual(body_big["error"]["code"], "payload_too_large")

        # Missing field name 'file'
        s_bad, body_bad = self._upload(b"<RESPONSE><ERRORS>0</ERRORS></RESPONSE>", field_name="wrong")
        self.assertEqual(s_bad, 400)
        self.assertEqual(body_bad["error"]["code"], "missing_file_field")

        # Unsupported root
        s_unsup, body_unsup = self._upload(b"<UNKNOWNROOT><X>1</X></UNKNOWNROOT>")
        self.assertEqual(s_unsup, 422)
        self.assertEqual(body_unsup["error"]["code"], "unsupported_document_root")

    def test_concurrent_identical_uploads_produce_single_import(self) -> None:
        raw = (FIXTURES_DIR / "01_receipt_with_allocations.xml").read_bytes()
        n_threads = 8
        barrier = threading.Barrier(n_threads)
        results: list[tuple[int, dict]] = []
        lock = threading.Lock()

        def _worker(idx: int) -> None:
            barrier.wait()
            res = self._upload(raw, filename=f"concurrent_{idx}.xml")
            with lock:
                results.append(res)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(len(results), n_threads)
        statuses = [s for s, _ in results]
        self.assertEqual(statuses.count(201), 1)
        self.assertEqual(statuses.count(200), n_threads - 1)
        import_ids = {body["importId"] for _, body in results}
        self.assertEqual(len(import_ids), 1)

        conn = sqlite3.connect(self.db_path)
        try:
            imp_count = conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0]
            v_count = conn.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0]
            self.assertEqual(imp_count, 1)
            self.assertEqual(v_count, 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
