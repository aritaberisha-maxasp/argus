"""The names the database uses for kinds, statuses, reasons and outcomes (ADR 0005).

They must match the enums and checks in the migrations; a test compares them."""

from dataclasses import dataclass, field
from enum import StrEnum


class CaseKind(StrEnum):
    INCOMING_INVOICE = "incoming_invoice"
    INCOMING_CREDIT_NOTE = "incoming_credit_note"
    OUTGOING_INVOICE = "outgoing_invoice"
    OUTGOING_CREDIT_NOTE = "outgoing_credit_note"
    BANK_TRANSACTION = "bank_transaction"


class CaseStatus(StrEnum):
    """The seven statuses of NF-05, plus closed for cases that end without payment."""

    RECEIVED = "received"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    BOOKED = "booked"
    IN_PAYMENT_RUN = "in_payment_run"
    PAID = "paid"
    EXCEPTION = "exception"
    CLOSED = "closed"


class ClosedReason(StrEnum):
    REJECTED = "rejected"
    DUPLICATE = "duplicate"
    NOT_AN_INVOICE = "not_an_invoice"
    WITHDRAWN = "withdrawn"


class ExceptionReason(StrEnum):
    UNCERTAIN_CLASSIFICATION = "uncertain_classification"
    UNREADABLE_DOCUMENT = "unreadable_document"
    UNKNOWN_VENDOR = "unknown_vendor"
    UNKNOWN_CUSTOMER = "unknown_customer"
    VENDOR_WITHOUT_APPROVER = "vendor_without_approver"
    DUPLICATE = "duplicate"
    IBAN_MISMATCH = "iban_mismatch"
    INVOICE_CHECK_FAILED = "invoice_check_failed"
    BOOKING_ERROR = "booking_error"
    UNMATCHED_BANK_TRANSACTION = "unmatched_bank_transaction"
    BANK_BALANCE_DIFFERENCE = "bank_balance_difference"
    NUMBER_SEQUENCE_GAP = "number_sequence_gap"
    PAYMENT_FAILED = "payment_failed"
    CUSTOMER_QUERY = "customer_query"
    FORWARD_FAILED = "forward_failed"  # a payment reminder could not be forwarded (#27)
    # The nightly copy of the audit log, or the check against the copies, failed (#83).
    # These two belong to no case, email or bank statement.
    AUDIT_COPY_FAILED = "audit_copy_failed"
    AUDIT_CHECK_FAILED = "audit_check_failed"
    # The invoice number, gross amount or currency is missing or not confirmed, so the case
    # cannot be checked for duplicates. A person corrects the values (#112).
    VALUES_TO_CHECK = "values_to_check"
    # ARGUS cannot propose a G/L account and tax key from the vendor's booking history, and
    # does not guess. A person enters them on the queue page (#37).
    NO_ACCOUNT_PROPOSAL = "no_account_proposal"
    # The vendor's approver is marked away and the vendor has no deputy, so nobody can be asked
    # to approve. ARGUS carries on by itself once someone can (#191).
    APPROVER_ABSENT = "approver_absent"
    # The person ARGUS would ask has an email address outside Max ASP's own domain, so no
    # approval request goes out. ARGUS carries on once the approver table is fixed (#191).
    APPROVER_ADDRESS_OUTSIDE = "approver_address_outside"
    # The approver sent the invoice back with a question instead of deciding. Benjamin answers
    # it on the queue page, and the invoice goes back to the same approver (#192).
    APPROVER_QUERY = "approver_query"
    # An invoice above EUR 5,000 needs Benjamin's second approval, but no second approver is
    # set, or he is marked away (#39, AP-09). A person carries on once he can be asked.
    SECOND_APPROVER_MISSING = "second_approver_missing"
    # The second approver gave the first approval himself, as the vendor's approver. Once a
    # person lets the case carry on, he may give the second approval too, marked "same person"
    # (Arita on #39, 23 Nov).
    SECOND_APPROVER_SAME_PERSON = "second_approver_same_person"
    # A hold or a direct debit flag reached an invoice after its payment run was handed to Wise.
    # ARGUS cannot pull the transfer back (NF-04): Benjamin removes it in Wise, then ends this
    # as put back in the pool (#47).
    TRANSFER_TO_REMOVE = "transfer_to_remove"
    # A person left the tax key blank without confirming that the invoice has none. ARGUS does
    # not book a blank tax key by default: a person confirms it here, or rejects the invoice
    # (#41, compliance review of PR 190).
    TAX_KEY_UNCONFIRMED = "tax_key_unconfirmed"
    # ARGUS still has no Wise rate for an invoice in another currency one working day after its
    # first approval, so it cannot check it against EUR 5,000. ARGUS keeps trying and ends this
    # itself once the rate is stored; a person can only reject the invoice (#211).
    WISE_RATE_MISSING = "wise_rate_missing"
    # DATEV holds no IBAN for the vendor of an invoice in a payment run, or could not say right
    # now. The invoice left the run; once a person ends this, it is back in the pool (#48).
    VENDOR_IBAN_MISSING = "vendor_iban_missing"
    # The summary of a payment run did not reach Benjamin by the end of its hand over day, so
    # nothing of the run goes to Wise. It belongs to the run, not to a case (#49).
    PAYMENT_SUMMARY_NOT_SENT = "payment_summary_not_sent"
    # A payment run was not handed over to Wise on its hand over day and went back to the pool,
    # or Wise did not take it the way ARGUS handed it over. It belongs to the run (#50).
    PAYMENT_HANDOVER_FAILED = "payment_handover_failed"
    # DATEV's answer to a booking got lost, and a working day later DATEV still does not show
    # it. ARGUS sends nothing again by itself: a person checks DATEV and says it is there
    # (fixed in DATEV, ARGUS looks again) or not (retried, ARGUS sends it once more) (#228).
    BOOKING_NOT_FOUND = "booking_not_found"
    # A case or email of the lost window after a database restore, taken in again by the
    # re-sweep. Its brought back history shows a step that went outside ARGUS, it has no
    # history, or it was sorted differently before. A person checks what happened (#117).
    RESTORED_LOST_WINDOW = "restored_lost_window"


class Outcome(StrEnum):
    FIXED_IN_DATEV = "fixed_in_datev"
    DATA_CORRECTED = "data_corrected"
    RETRIED = "retried"
    CONFIRMED_DUPLICATE = "confirmed_duplicate"
    NOT_A_DUPLICATE = "not_a_duplicate"
    REJECTED = "rejected"
    ACCEPTED_WITH_COMMENT = "accepted_with_comment"
    ANSWERED = "answered"
    RULE_SAVED = "rule_saved"
    CATEGORY_CHOSEN = "category_chosen"
    PUT_BACK_IN_POOL = "put_back_in_pool"
    # A person sent an approved invoice back for approval because its G/L account was missing
    # or changed; it goes back to Received and starts again (#229).
    SENT_BACK_FOR_APPROVAL = "sent_back_for_approval"
    # Held after the hand over to Wise, but Wise sent the money anyway: the payment job ends the
    # transfer to remove and marks the case Paid (#248, migration 0042). Never a person's choice.
    PAID_ANYWAY = "paid_anyway"


@dataclass(frozen=True)
class Actor:
    """Who makes a change: a job (``system:intake``) or a person by Entra object ID
    (``user:<id>``). The database refuses any change without one (ADR 0005 rule 2).

    For a person, ``display_name`` and ``sign_in_address`` are their name and sign in address as
    the sign in gave them. The database keeps them next to the object ID with the person's
    decisions, such as resolving an exception (ADR 0008, migration 0016). They do not take part
    in comparing two actors: the object ID alone says who someone is."""

    kind: str
    name: str
    # Not in repr either, so a log line or a traceback never shows them (NF-03).
    display_name: str | None = field(default=None, compare=False, repr=False)
    sign_in_address: str | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.kind not in ("system", "user") or not self.name.strip():
            raise ValueError("an actor is 'system' or 'user' with a non empty name")

    @classmethod
    def system(cls, job: str) -> "Actor":
        return cls("system", job)

    @classmethod
    def user(
        cls,
        entra_object_id: str,
        display_name: str | None = None,
        sign_in_address: str | None = None,
    ) -> "Actor":
        return cls("user", entra_object_id, display_name, sign_in_address)

    def __str__(self) -> str:
        return f"{self.kind}:{self.name}"
