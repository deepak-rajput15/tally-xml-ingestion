"""Secure streaming expat-based parser for Tally ENVELOPE and RESPONSE XML documents."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
import xml.parsers.expat as expat

from tally_ingestor.encoding import IssueRecord
from tally_ingestor.errors import BadRequestError, UnprocessableDocumentError


@dataclass
class RateDetailRecord:
    position: int
    duty_head: Optional[str] = None
    rate: Optional[str] = None


@dataclass
class BillAllocationRecord:
    position: int
    name: Optional[str] = None
    bill_type: Optional[str] = None
    amount: Optional[str] = None


@dataclass
class BankAllocationRecord:
    position: int
    date: Optional[str] = None
    name: Optional[str] = None
    transaction_type: Optional[str] = None
    amount: Optional[str] = None


@dataclass
class LedgerEntryRecord:
    position: int
    source_tag: str
    ledger_name: Optional[str] = None
    is_deemed_positive: Optional[str] = None
    amount: Optional[str] = None
    bill_allocations: List[BillAllocationRecord] = field(default_factory=list)
    bank_allocations: List[BankAllocationRecord] = field(default_factory=list)
    rate_details: List[RateDetailRecord] = field(default_factory=list)


@dataclass
class BatchAllocationRecord:
    position: int
    godown_name: Optional[str] = None
    batch_name: Optional[str] = None
    actual_qty: Optional[str] = None
    billed_qty: Optional[str] = None
    amount: Optional[str] = None


@dataclass
class AccountingAllocationRecord:
    position: int
    ledger_name: Optional[str] = None
    is_deemed_positive: Optional[str] = None
    amount: Optional[str] = None
    rate_details: List[RateDetailRecord] = field(default_factory=list)


@dataclass
class InventoryEntryRecord:
    position: int
    source_tag: str
    stock_item_name: Optional[str] = None
    is_deemed_positive: Optional[str] = None
    actual_qty: Optional[str] = None
    billed_qty: Optional[str] = None
    rate: Optional[str] = None
    amount: Optional[str] = None
    batch_allocations: List[BatchAllocationRecord] = field(default_factory=list)
    accounting_allocations: List[AccountingAllocationRecord] = field(default_factory=list)
    rate_details: List[RateDetailRecord] = field(default_factory=list)


@dataclass
class VoucherRecord:
    voucher_index: int
    attr_vchtype: Optional[str] = None
    attr_action: Optional[str] = None
    date: Optional[str] = None
    voucher_type: Optional[str] = None
    voucher_number: Optional[str] = None
    party_ledger_name: Optional[str] = None
    narration: Optional[str] = None
    ledger_entries: List[LedgerEntryRecord] = field(default_factory=list)
    inventory_entries: List[InventoryEntryRecord] = field(default_factory=list)


@dataclass
class TallyResponseRecord:
    business_status: str
    counters: Dict[str, Optional[str]]
    line_error: Optional[str] = None


@dataclass(frozen=True)
class UnknownNodeRecord:
    node_path: str
    tag_name: str
    voucher_index: Optional[int] = None


@dataclass
class ParsedTallyDocument:
    document_type: str  # "voucherExport" | "tallyResponse"
    vouchers: List[VoucherRecord] = field(default_factory=list)
    tally_response: Optional[TallyResponseRecord] = None
    issues: List[IssueRecord] = field(default_factory=list)
    unknown_nodes: List[UnknownNodeRecord] = field(default_factory=list)


@dataclass
class _StackFrame:
    tag: str
    kind: str
    obj: Any = None
    field_name: Optional[str] = None
    text_chunks: List[str] = field(default_factory=list)
    voucher_index: Optional[int] = None
    path: str = ""


_VOUCHER_SCALARS = {
    "DATE": "date",
    "VOUCHERTYPENAME": "voucher_type",
    "VOUCHERNUMBER": "voucher_number",
    "PARTYLEDGERNAME": "party_ledger_name",
    "NARRATION": "narration",
}

_LEDGER_SCALARS = {
    "LEDGERNAME": "ledger_name",
    "ISDEEMEDPOSITIVE": "is_deemed_positive",
    "AMOUNT": "amount",
}

_BILL_SCALARS = {
    "NAME": "name",
    "BILLTYPE": "bill_type",
    "AMOUNT": "amount",
}

_BANK_SCALARS = {
    "DATE": "date",
    "NAME": "name",
    "TRANSACTIONTYPE": "transaction_type",
    "AMOUNT": "amount",
}

_INVENTORY_SCALARS = {
    "STOCKITEMNAME": "stock_item_name",
    "ISDEEMEDPOSITIVE": "is_deemed_positive",
    "ACTUALQTY": "actual_qty",
    "BILLEDQTY": "billed_qty",
    "RATE": "rate",
    "AMOUNT": "amount",
}

_BATCH_SCALARS = {
    "GODOWNNAME": "godown_name",
    "BATCHNAME": "batch_name",
    "ACTUALQTY": "actual_qty",
    "BILLEDQTY": "billed_qty",
    "AMOUNT": "amount",
}

_ACCOUNTING_SCALARS = {
    "LEDGERNAME": "ledger_name",
    "ISDEEMEDPOSITIVE": "is_deemed_positive",
    "AMOUNT": "amount",
}

_RATE_DETAIL_SCALARS = {
    "GSTRATEDUTYHEAD": "duty_head",
    "GSTRATE": "rate",
}

_RESPONSE_COUNTERS = ("CREATED", "ALTERED", "DELETED", "IGNORED", "ERRORS")


def _compute_business_status(counters: Dict[str, Optional[str]], line_error: Optional[str]) -> str:
    """Determine Tally business outcome without conflating it with HTTP acceptance."""
    if line_error is not None and line_error.strip() != "":
        return "failed"

    errors_raw = counters.get("ERRORS")
    if errors_raw is not None and errors_raw.strip() != "":
        try:
            if int(errors_raw.strip()) > 0:
                return "failed"
        except ValueError:
            # Non-numeric non-empty error indicator is treated conservatively as failure.
            return "failed"

    return "succeeded"


def parse_tally_xml(xml_text: str) -> ParsedTallyDocument:
    """Parse Tally XML securely using expat while preserving direct-parent ownership and order."""
    stack: List[_StackFrame] = []
    document_type: Optional[str] = None
    vouchers: List[VoucherRecord] = []
    response_counters: Dict[str, Optional[str]] = {}
    response_line_error: List[Optional[str]] = [None]
    issues: List[IssueRecord] = []
    unknown_nodes: List[UnknownNodeRecord] = []

    def _record_unknown(node_path: str, tag_name: str, voucher_index: Optional[int]) -> None:
        unknown_nodes.append(
            UnknownNodeRecord(
                node_path=node_path,
                tag_name=tag_name,
                voucher_index=voucher_index,
            )
        )
        issues.append(
            IssueRecord(
                severity="warning",
                code="UNNORMALIZED_CHILD_NODE",
                message=f"Retained unnormalized XML child '{tag_name}' at {node_path} in raw upload.",
                path=node_path,
                voucher_index=voucher_index,
            )
        )

    def _reject_dtd(*_args: Any) -> None:
        raise BadRequestError(
            "XML DOCTYPE declarations are rejected for security",
            code="xml_dtd_rejected",
        )

    def _reject_entity(*_args: Any) -> None:
        raise BadRequestError(
            "XML entity declarations and external references are rejected for security",
            code="xml_entity_rejected",
        )

    def _start_element(name: str, attrs: Dict[str, str]) -> None:
        nonlocal document_type

        if not stack:
            if name == "ENVELOPE":
                stack.append(_StackFrame(tag=name, kind="ROOT_ENVELOPE", path="ENVELOPE"))
                return
            if name == "RESPONSE":
                document_type = "tallyResponse"
                stack.append(_StackFrame(tag=name, kind="ROOT_RESPONSE", path="RESPONSE"))
                return
            raise UnprocessableDocumentError(
                f"Unsupported root XML element '{name}'; expected ENVELOPE or RESPONSE.",
                code="unsupported_document_root",
            )

        parent = stack[-1]
        kind = parent.kind

        if kind == "IGNORE_SUBTREE":
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=f"{parent.path}/{name}"))
            return

        if kind == "SCALAR":
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, parent.voucher_index)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "ROOT_ENVELOPE":
            if name == "HEADER":
                stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path="ENVELOPE/HEADER"))
                return
            if name == "BODY":
                stack.append(_StackFrame(tag=name, kind="ENVELOPE_BODY", path="ENVELOPE/BODY"))
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, None)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "ENVELOPE_BODY":
            if name == "DATA":
                stack.append(_StackFrame(tag=name, kind="BODY_DATA", path="ENVELOPE/BODY/DATA"))
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, None)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "BODY_DATA":
            if name == "COLLECTION":
                if document_type is None:
                    document_type = "voucherExport"
                elif document_type != "voucherExport":
                    raise UnprocessableDocumentError(
                        "Ambiguous ENVELOPE/BODY/DATA containing both IMPORTRESULT and COLLECTION.",
                        code="ambiguous_document_structure",
                    )
                stack.append(
                    _StackFrame(tag=name, kind="DATA_COLLECTION", path="ENVELOPE/BODY/DATA/COLLECTION")
                )
                return
            if name == "IMPORTRESULT":
                if document_type is None:
                    document_type = "tallyResponse"
                elif document_type != "tallyResponse":
                    raise UnprocessableDocumentError(
                        "Ambiguous ENVELOPE/BODY/DATA containing both COLLECTION and IMPORTRESULT.",
                        code="ambiguous_document_structure",
                    )
                stack.append(
                    _StackFrame(tag=name, kind="ROOT_RESPONSE", path="ENVELOPE/BODY/DATA/IMPORTRESULT")
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, None)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "DATA_COLLECTION":
            if name == "VOUCHER":
                v_idx = len(vouchers)
                voucher = VoucherRecord(
                    voucher_index=v_idx,
                    attr_vchtype=attrs.get("VCHTYPE"),
                    attr_action=attrs.get("ACTION"),
                )
                vouchers.append(voucher)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="VOUCHER",
                        obj=voucher,
                        voucher_index=v_idx,
                        path="VOUCHER",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, None)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "ROOT_RESPONSE":
            if name in _RESPONSE_COUNTERS or name == "LINEERROR":
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="SCALAR",
                        obj="RESPONSE",
                        field_name=name,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, None)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "VOUCHER":
            voucher: VoucherRecord = parent.obj
            if name in _VOUCHER_SCALARS:
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="SCALAR",
                        obj=voucher,
                        field_name=_VOUCHER_SCALARS[name],
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            if name in ("ALLLEDGERENTRIES.LIST", "LEDGERENTRIES.LIST"):
                entry = LedgerEntryRecord(
                    position=len(voucher.ledger_entries),
                    source_tag=name,
                )
                voucher.ledger_entries.append(entry)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="LEDGER_ENTRY",
                        obj=entry,
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            if name == "ALLINVENTORYENTRIES.LIST":
                inv = InventoryEntryRecord(
                    position=len(voucher.inventory_entries),
                    source_tag=name,
                )
                voucher.inventory_entries.append(inv)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="INVENTORY_ENTRY",
                        obj=inv,
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, parent.voucher_index)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "LEDGER_ENTRY":
            entry: LedgerEntryRecord = parent.obj
            if name in _LEDGER_SCALARS:
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="SCALAR",
                        obj=entry,
                        field_name=_LEDGER_SCALARS[name],
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            if name == "BILLALLOCATIONS.LIST":
                bill = BillAllocationRecord(position=len(entry.bill_allocations))
                entry.bill_allocations.append(bill)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="BILL_ALLOC",
                        obj=bill,
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            if name == "BANKALLOCATIONS.LIST":
                bank = BankAllocationRecord(position=len(entry.bank_allocations))
                entry.bank_allocations.append(bank)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="BANK_ALLOC",
                        obj=bank,
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            if name == "RATEDETAILS.LIST":
                rate = RateDetailRecord(position=len(entry.rate_details))
                entry.rate_details.append(rate)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="RATE_DETAIL",
                        obj=rate,
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, parent.voucher_index)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "BILL_ALLOC":
            if name in _BILL_SCALARS:
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="SCALAR",
                        obj=parent.obj,
                        field_name=_BILL_SCALARS[name],
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, parent.voucher_index)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "BANK_ALLOC":
            if name in _BANK_SCALARS:
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="SCALAR",
                        obj=parent.obj,
                        field_name=_BANK_SCALARS[name],
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, parent.voucher_index)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "INVENTORY_ENTRY":
            inv: InventoryEntryRecord = parent.obj
            if name in _INVENTORY_SCALARS:
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="SCALAR",
                        obj=inv,
                        field_name=_INVENTORY_SCALARS[name],
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            if name == "BATCHALLOCATIONS.LIST":
                batch = BatchAllocationRecord(position=len(inv.batch_allocations))
                inv.batch_allocations.append(batch)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="BATCH_ALLOC",
                        obj=batch,
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            if name == "ACCOUNTINGALLOCATIONS.LIST":
                acct = AccountingAllocationRecord(position=len(inv.accounting_allocations))
                inv.accounting_allocations.append(acct)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="ACCOUNTING_ALLOC",
                        obj=acct,
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            if name == "RATEDETAILS.LIST":
                rate = RateDetailRecord(position=len(inv.rate_details))
                inv.rate_details.append(rate)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="RATE_DETAIL",
                        obj=rate,
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, parent.voucher_index)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "BATCH_ALLOC":
            if name in _BATCH_SCALARS:
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="SCALAR",
                        obj=parent.obj,
                        field_name=_BATCH_SCALARS[name],
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, parent.voucher_index)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "ACCOUNTING_ALLOC":
            acct: AccountingAllocationRecord = parent.obj
            if name in _ACCOUNTING_SCALARS:
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="SCALAR",
                        obj=acct,
                        field_name=_ACCOUNTING_SCALARS[name],
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            if name == "RATEDETAILS.LIST":
                rate = RateDetailRecord(position=len(acct.rate_details))
                acct.rate_details.append(rate)
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="RATE_DETAIL",
                        obj=rate,
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, parent.voucher_index)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

        if kind == "RATE_DETAIL":
            if name in _RATE_DETAIL_SCALARS:
                stack.append(
                    _StackFrame(
                        tag=name,
                        kind="SCALAR",
                        obj=parent.obj,
                        field_name=_RATE_DETAIL_SCALARS[name],
                        voucher_index=parent.voucher_index,
                        path=f"{parent.path}/{name}",
                    )
                )
                return
            child_path = f"{parent.path}/{name}"
            _record_unknown(child_path, name, parent.voucher_index)
            stack.append(_StackFrame(tag=name, kind="IGNORE_SUBTREE", path=child_path))
            return

    def _char_data(data: str) -> None:
        if stack and stack[-1].kind == "SCALAR":
            stack[-1].text_chunks.append(data)

    def _end_element(_name: str) -> None:
        frame = stack.pop()
        if frame.kind == "SCALAR" and frame.field_name is not None:
            value = "".join(frame.text_chunks).strip()
            if frame.obj == "RESPONSE":
                if frame.field_name == "LINEERROR":
                    response_line_error[0] = value
                else:
                    response_counters[frame.field_name] = value
            else:
                setattr(frame.obj, frame.field_name, value)

    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _reject_dtd
    parser.EntityDeclHandler = _reject_entity
    parser.UnparsedEntityDeclHandler = _reject_entity
    parser.NotationDeclHandler = _reject_entity
    parser.ExternalEntityRefHandler = _reject_entity
    parser.StartElementHandler = _start_element
    parser.EndElementHandler = _end_element
    parser.CharacterDataHandler = _char_data

    try:
        parser.Parse(xml_text, True)
    except BadRequestError:
        raise
    except UnprocessableDocumentError:
        raise
    except expat.ExpatError as exc:
        raise BadRequestError(
            f"Malformed XML document at line {exc.lineno}, column {exc.offset}",
            code="malformed_xml",
        ) from exc

    if document_type is None:
        raise UnprocessableDocumentError(
            "Unsupported XML document structure: expected ENVELOPE/BODY/DATA/COLLECTION, "
            "ENVELOPE/BODY/DATA/IMPORTRESULT, or RESPONSE.",
            code="unsupported_document_structure",
        )

    if document_type == "tallyResponse":
        business_status = _compute_business_status(response_counters, response_line_error[0])
        return ParsedTallyDocument(
            document_type="tallyResponse",
            tally_response=TallyResponseRecord(
                business_status=business_status,
                counters=response_counters,
                line_error=response_line_error[0],
            ),
            issues=issues,
            unknown_nodes=unknown_nodes,
        )

    return ParsedTallyDocument(
        document_type="voucherExport",
        vouchers=vouchers,
        issues=issues,
        unknown_nodes=unknown_nodes,
    )
