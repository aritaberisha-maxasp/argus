"""Which stored original a voucher link names, and its e-invoice XML (#42, BK-03, NF-02).

A voucher link (:func:`argus.booking.datev.voucher_link`) names the stored original by its
SHA-256. These functions find the cases whose voucher it is and read it from the locked
document store (#20). They only read: the original is never written, renamed or moved.
"""

import logging
from dataclasses import dataclass

from sqlalchemy import Connection, text

from argus.booking.datev import is_einvoice, voucher_sha256
from argus.documents.store import DocumentStore, fingerprint
from argus.einvoice.embedded import embedded_xml
from argus.einvoice.parser import READER as EINVOICE_READER

log = logging.getLogger(__name__)

EMBEDDED = ", embedded XML"


@dataclass(frozen=True)
class StoredOriginal:
    """A stored original as the document store keeps it."""

    document_id: int
    sha256: str
    content_type: str
    kind: str  # "attachment" or "email"


class VoucherUnreadable(Exception):
    """The original or its XML could not be read from the store right now, or no longer has
    the fingerprint it was stored with."""


def cases_with_voucher(connection: Connection, sha256: str) -> list[int]:
    """The cases whose voucher is the stored original with this SHA-256, in case ID order. The
    same file can be the voucher of more than one case, for example when one PDF holds two
    invoices (#30). Empty when no case has it as its voucher."""
    candidates: list[int] = list(
        connection.execute(
            text(
                """
            select r.case_id from invoice_reading r
            join stored_document d on d.id = r.document_id
            where d.sha256 = :sha and r.role = 'invoice'
            union
            select l.case_id from case_document l
            join stored_document d on d.id = l.document_id
            where d.sha256 = :sha
            union
            select c.id from invoice_case c
            join stored_document d on d.email_id = c.source_email_id and d.kind = 'email'
            where d.sha256 = :sha
            order by 1
            """
            ),
            {"sha": sha256},
        ).scalars()
    )
    return [case_id for case_id in candidates if voucher_sha256(connection, case_id) == sha256]


def stored_original(connection: Connection, sha256: str) -> StoredOriginal | None:
    """The stored document with this SHA-256, or None."""
    row = connection.execute(
        text(
            "select id, sha256, content_type, kind::text as kind from stored_document"
            " where sha256 = :sha order by id limit 1"
        ),
        {"sha": sha256},
    ).one_or_none()
    if row is None:
        return None
    return StoredOriginal(row.id, row.sha256, row.content_type, row.kind)


def einvoice_cases(connection: Connection, case_ids: list[int]) -> list[int]:
    """The cases among these that were read from an e-invoice XML."""
    return [case_id for case_id in case_ids if is_einvoice(connection, case_id)]


def _embedded(connection: Connection, case_id: int) -> bool:
    """Whether the case's XML sits inside its PDF (ZUGFeRD, Factur-X), not in a file of its own
    (XRechnung)."""
    document: str = connection.execute(
        text(
            "select document from invoice_reading where case_id = :id and role = 'invoice'"
            " and reading ->> 'reader' = :reader"
        ),
        {"id": case_id, "reader": EINVOICE_READER},
    ).scalar_one()
    return document.endswith(EMBEDDED)


def read_original(store: DocumentStore, sha256: str) -> bytes:
    """The original exactly as stored. Raises :class:`VoucherUnreadable` when the store cannot
    give it or it no longer has its fingerprint."""
    try:
        data = store.get(sha256)
    except Exception as problem:
        # The fingerprint only, never content (NF-03).
        log.error("voucher %s could not be read (%s)", sha256, type(problem).__name__)
        raise VoucherUnreadable(sha256) from None
    if fingerprint(data) != sha256:
        log.error("voucher %s no longer has its fingerprint", sha256)
        raise VoucherUnreadable(sha256)
    return data


def xml_of(connection: Connection, case_id: int, original: bytes) -> bytes:
    """The e-invoice XML of the case's voucher: the original itself for an XRechnung, the XML
    embedded in it for a ZUGFeRD or Factur-X PDF. Raises :class:`VoucherUnreadable` when the
    PDF no longer gives its XML."""
    if not _embedded(connection, case_id):
        return original
    xml = embedded_xml(original)
    if xml is None:
        log.error("case %s: the XML embedded in the voucher could not be read", case_id)
        raise VoucherUnreadable(str(case_id))
    return xml
