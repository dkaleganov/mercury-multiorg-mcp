"""1099 classification of Mercury transactions. Pure functions, no I/O.

Given one calendar year of an organization's transactions, decide which
ones are payments the organization *made* to a payee that belong on a
1099 cross-check, group them per recipient, set aside what needs a human
decision, and expose everything that was left out so a reviewer can audit
the result.

Classification table (live ``TransactionKind`` enum, docs.mercury.com
``/reference/listtransactions``, fetched 2026-09-12). The live docs define
no semantics for the enum values; the table below only asserts what the
kind name itself supports. The same table is reproduced in CLAUDE.md,
README.md, and docs/tools.md, which the ``reportable_totals`` tool
docstring points to; keep the four in sync.

INCLUDE (settled, outgoing amount only; counted in ``reportable_total``):
  outgoingPayment        payment to a recipient. Method from ``details``:
                         internationalWireRoutingInfo -> internationalWire,
                         domesticWireRoutingInfo -> domesticWire,
                         electronicRoutingInfo -> ach, address / checkNumber
                         -> check, none -> unknown
  exogenousWireDrawdown  wire drawdown, presumed counterparty-initiated;
                         undocumented (method label ``wireDrawdown``)

NEEDS REVIEW (settled, outgoing; aggregated per counterparty under
``needs_review`` and counted in ``reportable_total_upper_bound`` only):
  externalTransfer       linked_account_transfers. Real-organization data
                         (2026-09) showed negative rows here were the
                         organization's own linked external bank accounts
                         and cross-organization Mercury transfers, not
                         vendor debits; a vendor-initiated ACH debit could
                         still appear here, so a human confirms.
  other                  unlabeled_debits. The same data showed genuine
                         vendor-initiated ACH debits arriving as ``other``,
                         alongside Mercury product payments (card bill,
                         treasury). No method signal; a human confirms.

EXCLUDE (category in ``excluded_summary``):
  internalTransfer, treasuryTransfer          internal_transfer: the org's own
                                              accounts (incl. treasury)
  creditCardTransaction, debitCardTransaction card: the card processor files
                                              1099-K
  creditCardCredit, debitCardCredit           card: card refunds / credits
  cardInternationalTransactionFee,
  cardInternationalTransactionFeeRebate,
  cardInternationalTransactionFeeReversal,
  cardInternationalTransactionFeeRebateReversal,
  wireFee, personalBankingSubscriptionFee,
  billingEngineSubscriptionFee                bank_fee: fees to / rebates from
                                              the bank, not a payee
  incomingDomesticWire, incomingInternationalWire,
  checkDeposit, interestPayment               incoming: money received
  currencyCloudReturn                         returned_payment: an
                                              international wire coming back;
                                              the original may already be
                                              counted, reviewer nets manually
  expenseReimbursement                        reimbursement: employee expense
                                              reimbursements are not 1099
                                              payments
  (any includable, needs-review, or unclassified kind) status != sent
                                              not_settled:<status>: pending,
                                              cancelled, failed, reversed,
                                              blocked never moved money to
                                              completion
  (any includable, needs-review, or unclassified kind) amount >= 0
                                              incoming: a credit, refund or
                                              return, not a payment made
  postedAt outside the requested year         outside_year: the API window is
                                              padded by a day each side, so
                                              this bucket normally holds the
                                              padding rows

UNCLASSIFIED (genuinely anomalous rows, listed one by one with a reason):
  <not in the enum>      unknown_kind: schema drift
  amount missing         amount_missing: cannot total what has no amount

The classifier reads ``details`` to determine the payment method and
nothing else: no value from ``details`` is ever copied into a result.
Hints on needs-review entries are fixed strings chosen by kind and by a
name prefix test; counterparty text itself remains data.

v0.1.9 (MER-07): a ``kind`` or ``status`` that is not a string counts as
missing; where a Mercury value selects a branch (the ``postedAt``
fallback, the method details, ``checkNumber``) its truth is source numeric
truth (:func:`~mercury_multiorg_mcp.exact.source_truth`); a year needs four
ASCII digits. Report money is exact: each usable amount is converted to
cents under :data:`ROW_CONTEXT` (a wire real from its exact source
decimal), every sum is computed under :data:`TOTALS_CONTEXT`, and a money
field leaves the report only when its JSON number equals the exact cents;
otherwise the whole report is withheld with a fixed error
(:class:`~mercury_multiorg_mcp.errors.ExactValueError`). Payments with no
counterparty id and no usable name are each their own group, and
same-payee siblings match on the source name before the placeholder.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import (
    ROUND_HALF_UP,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any

from .errors import ExactValueError
from .exact import ExactReal, exact_value, source_truth
from .projections import scalar, scalar_str
from .untrusted_text import MAX_EXACT_CHARS, exact_ok, key_error

SETTLED_STATUSES = frozenset({"sent"})

# Largest threshold accepted (USD). Anything above it is a caller mistake, and
# values around 1e30 cannot be quantized to cents at all (m2).
MAX_THRESHOLD = 1_000_000_000


# Federal 1099-NEC/MISC reporting threshold by tax year: 600 through 2025,
# 2000 from 2026, inflation-indexed from 2027 (pass the current figure).
def default_threshold(year: int) -> float:
    """Default flag threshold for a tax year."""
    return 600.0 if year <= 2025 else 2000.0


def validate_threshold(value: Any) -> Decimal:
    """Return ``value`` in exact cents, or raise ``ValueError`` with a fixed message.

    Rejects non-numbers, booleans, NaN and infinities, negatives, and
    anything above ``MAX_THRESHOLD``. A threshold that cannot be represented
    is an error, never silently zero.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("threshold must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("threshold must be a finite number")
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError("threshold must be a finite number")
    if value < 0:
        raise ValueError("threshold must not be negative")
    if value > MAX_THRESHOLD:
        raise ValueError(f"threshold must not exceed {MAX_THRESHOLD:,}")
    cents = to_cents(value)
    if cents is None:
        raise ValueError("threshold is not representable in cents")
    return cents


# kind -> (method label or None to read details, reason). Labels key `by_method`.
INCLUDE_KINDS: dict[str, tuple[str | None, str]] = {
    "outgoingPayment": (None, "payment to a recipient; method read from details"),
    "exogenousWireDrawdown": ("wireDrawdown", "wire drawdown, presumed counterparty-initiated; undocumented"),
}

# kind -> (needs_review bucket, reason)
NEEDS_REVIEW_KINDS: dict[str, tuple[str, str]] = {
    "externalTransfer": (
        "linked_account_transfers",
        "real-organization data showed the organization's own linked/external accounts and cross-org transfers here",
    ),
    "other": ("unlabeled_debits", "kind 'other' carries no payment-method signal"),
}

BUCKET_HINTS: dict[str, str] = {
    "linked_account_transfers": (
        "Mercury books transfers to your own linked/external accounts and cross-org transfers here; "
        "a vendor-initiated ACH debit could also appear — confirm before adding to filing"
    ),
    "unlabeled_debits": (
        "kind 'other' with no method signal: typically vendor-initiated ACH debits or Mercury product payments — confirm"
    ),
}
MERCURY_HINT = "Mercury product payment (card bill, treasury); usually not a vendor"
_MERCURY_PREFIX = "mercury "
SAMPLE_IDS = 3

# kind -> (excluded category, reason)
EXCLUDE_KINDS: dict[str, tuple[str, str]] = {
    "internalTransfer": ("internal_transfer", "transfer between the organization's own accounts"),
    "treasuryTransfer": ("internal_transfer", "transfer to/from the organization's own treasury account"),
    "creditCardTransaction": ("card", "card payment; the card processor files 1099-K"),
    "debitCardTransaction": ("card", "card payment; the card processor files 1099-K"),
    "creditCardCredit": ("card", "card refund or credit"),
    "debitCardCredit": ("card", "card refund or credit"),
    "cardInternationalTransactionFee": ("bank_fee", "fee charged by the bank, not a payee"),
    "cardInternationalTransactionFeeRebate": ("bank_fee", "fee rebate from the bank"),
    "cardInternationalTransactionFeeReversal": ("bank_fee", "fee reversal by the bank"),
    "cardInternationalTransactionFeeRebateReversal": ("bank_fee", "fee rebate reversal by the bank"),
    "wireFee": ("bank_fee", "fee charged by the bank, not a payee"),
    "personalBankingSubscriptionFee": ("bank_fee", "subscription fee charged by the bank"),
    "billingEngineSubscriptionFee": ("bank_fee", "subscription fee charged by the bank"),
    "incomingDomesticWire": ("incoming", "money received"),
    "incomingInternationalWire": ("incoming", "money received"),
    "checkDeposit": ("incoming", "money received"),
    "interestPayment": ("incoming", "interest received"),
    "currencyCloudReturn": (
        "returned_payment",
        "international wire returned to the organization; the original payment may already be counted",
    ),
    "expenseReimbursement": ("reimbursement", "employee expense reimbursement, not a 1099 payment"),
}

KNOWN_KINDS = frozenset(INCLUDE_KINDS) | frozenset(NEEDS_REVIEW_KINDS) | frozenset(EXCLUDE_KINDS)

# Method labels for outgoingPayment, in detection order (most specific first).
# DOCS: TransactionMethodData has no realTimePayment member. A real-time
# payment therefore shows up under "ach" (if electronicRoutingInfo is
# returned for it) or "unknown" (if no routing details are returned).
_DETAIL_METHODS = (
    ("internationalWireRoutingInfo", "internationalWire"),
    ("domesticWireRoutingInfo", "domesticWire"),
    ("electronicRoutingInfo", "ach"),
    ("address", "check"),
)

_CENTS = Decimal("0.01")
_ZERO = Decimal("0.00")

# Report money (D16 (e)). Every usable amount is converted to cents under the
# row context and every sum under the totals context, each fully specified,
# so a caller's precision, exponent limits, rounding or traps cannot change a
# result. Row context: precision 28 with Python's default traps, so an amount
# of 10**26 or more cannot be quantized to cents and is `amount_missing`.
ROW_CONTEXT = Context(
    prec=28, rounding=ROUND_HALF_UP, Emin=-999999, Emax=999999, traps=[InvalidOperation, DivisionByZero, Overflow]
)
# Totals context, precision 60 with Inexact trapped. Precision proof: every
# accepted amount is below 10**26; a walk stops at 200 pages of at most
# 32 MiB of wire bytes each and every row takes at least one byte, so a
# report sums at most 6,710,886,400 rows (under 10**10). A sum of absolute
# amounts is below 10**36: 36 integer digits plus 2 cents, inside 60, so this
# context never rounds on data a walk can return. Its traps also cover
# programmatic calls to `summarize()`.
TOTALS_CONTEXT = Context(
    prec=60, rounding=ROUND_HALF_UP, Emin=-999999, Emax=999999, traps=[Inexact, InvalidOperation, Overflow]
)

PLACEHOLDER = "(unknown counterparty)"
TOTAL_NOT_EXACT = "result withheld: a report total cannot be represented exactly in cents"


NOT_SETTLED_PREFIX = "not_settled:"
# A status key is checked before the prefix is joined: the complete key must fit MAX_EXACT_CHARS.
STATUS_BUDGET = MAX_EXACT_CHARS - len(NOT_SETTLED_PREFIX)
STATUS_COLLISION = "result withheld: excluded_summary would put two different transaction statuses under one key"


def unclassified_amount_not_exact(index: int) -> str:
    """Fixed error body for a copied diagnostic amount that would change on the way out."""
    return f"result withheld: unclassified[{index}].amount cannot be returned exactly"


@dataclass(frozen=True)
class Verdict:
    """Outcome for one transaction. Carries labels and a reason, never payload."""

    decision: str  # "include" | "needs_review" | "exclude" | "unclassified"
    label: str  # include: method; needs_review: bucket; exclude: category; unclassified: short code
    reason: str


def to_cents(value: Any) -> Decimal | None:
    """An API amount in exact cents under :data:`ROW_CONTEXT`, rounded half up; ``None`` if unusable.

    A list or an object is unusable before any string conversion (a deeply
    nested container would otherwise exhaust the stack in ``str()``). A
    wire real uses its exact source decimal; a quoted amount, and a plain
    float from a direct caller, use ``Decimal(str(value))``. A value that is
    not finite (NaN, sNaN, infinity) is ``None`` before quantizing, and so is
    one that cannot be quantized under the row context (10**26 or more).
    """
    if value is None or isinstance(value, (bool, list, dict)):
        return None
    try:
        with localcontext(ROW_CONTEXT):
            exact = value.exact if isinstance(value, ExactReal) else Decimal(str(value))
            if not exact.is_finite():
                return None
            return exact.quantize(_CENTS)
    except (DecimalException, ValueError):
        return None


def method_from_details(txn: dict[str, Any]) -> str:
    """Read the payment-method signal from ``details``. Returns a label only."""
    details = txn.get("details")
    if isinstance(details, dict):
        for key, label in _DETAIL_METHODS:
            if source_truth(details.get(key)):
                return label
    if source_truth(txn.get("checkNumber")):
        return "check"
    return "unknown"


def _text(value: Any) -> str | None:
    """A ``kind`` or ``status`` that is not a string counts as missing."""
    return value if isinstance(value, str) else None


def status_exclusion(txn: dict[str, Any]) -> tuple[bool, str | None]:
    """``(excluded as not settled, status)``: the excluded-kind and settlement decisions of :func:`classify`.

    One helper serves the classifier and the status-key preflight, so both
    route every row the same way. The status is ``None`` when missing or not
    a string.
    """
    if _text(txn.get("kind")) in EXCLUDE_KINDS:
        return False, None
    status = _text(txn.get("status"))
    return status not in SETTLED_STATUSES, status


def check_status_key(status: str | None, origins: dict[str, str | None]) -> None:
    """Check the ``excluded_summary`` key one status will build, before any amount is added (D5).

    The status must fit :data:`STATUS_BUDGET` code points (988, so the whole
    key fits 1,000) and hold no disallowed code point; a missing status
    renders as ``None``. The origin table is checked by membership, so a
    stored missing status differs from a key not yet seen, and a key that an
    earlier row built from a different status (a missing one against the
    text ``None``) fails. Raises :class:`ExactValueError` with fixed text.
    """
    if status is not None and (len(status) > STATUS_BUDGET or not exact_ok(status)):
        raise key_error("excluded_summary")
    key = f"{NOT_SETTLED_PREFIX}{status}"
    if key in origins:
        if origins[key] != status:
            raise ExactValueError(STATUS_COLLISION)
    else:
        origins[key] = status


def preflight_status_keys(transactions: list[dict[str, Any]], year: int) -> None:
    """One pass over the rows that will produce a status exclusion, with the accounting pass's own routing.

    Year basis (:func:`year_basis`), then the excluded kind, then
    settlement: a row outside the year or of an excluded kind goes to its
    fixed bucket and never builds a status key.
    """
    origins: dict[str, str | None] = {}
    for txn in transactions:
        basis, _ = year_basis(txn)
        if _year_of(basis) != year:
            continue
        not_settled, status = status_exclusion(txn)
        if not_settled:
            check_status_key(status, origins)


def classify(txn: dict[str, Any]) -> Verdict:
    """Apply the classification table to one raw transaction.

    Order: excluded kind, then settlement, then a usable amount and its
    sign, then the kind table. A ``kind`` or ``status`` that is not a string
    is ``None`` before any membership test.
    """
    kind = _text(txn.get("kind"))
    if kind in EXCLUDE_KINDS:
        category, reason = EXCLUDE_KINDS[kind]
        return Verdict("exclude", category, reason)

    not_settled, status = status_exclusion(txn)
    if not_settled:
        return Verdict("exclude", f"{NOT_SETTLED_PREFIX}{status}", "only status 'sent' is completed money movement")

    amount = to_cents(txn.get("amount"))
    if amount is None:
        return Verdict("unclassified", "amount_missing", "transaction has no usable amount")
    if amount >= 0:
        return Verdict("exclude", "incoming", "non-negative amount: a credit, refund, or return, not a payment made")

    if kind in INCLUDE_KINDS:
        method, reason = INCLUDE_KINDS[kind]
        return Verdict("include", method or method_from_details(txn), reason)
    if kind in NEEDS_REVIEW_KINDS:
        bucket, reason = NEEDS_REVIEW_KINDS[kind]
        return Verdict("needs_review", bucket, reason)
    return Verdict("unclassified", "unknown_kind", f"kind {kind!r} is not in the classification table")


def _year_of(timestamp: Any) -> int | None:
    """The year of a timestamp whose first four characters are ASCII digits; otherwise ``None`` (no year)."""
    if isinstance(timestamp, str) and len(timestamp) >= 4 and timestamp[:4].isascii() and timestamp[:4].isdigit():
        return int(timestamp[:4])
    return None


def year_basis(txn: dict[str, Any]) -> tuple[Any, bool]:
    """``(basis, used_fallback)``: ``postedAt``, or ``createdAt`` when ``postedAt`` is false under source numeric truth.

    A true but unusable ``postedAt`` (a nonzero number, even one whose float
    is zero) stays the basis and has no year, so the row goes to
    ``outside_year``.
    """
    basis = txn.get("postedAt")
    used_fallback = not source_truth(basis)
    if used_fallback:
        basis = txn.get("createdAt")
    return basis, used_fallback


def _money(value: Decimal) -> float:
    """A computed money value as the float the report emits, or :class:`ExactValueError`.

    The float leaves only when its JSON number (the shortest repr, which the
    locked serializer writes) read as a decimal equals the exact cents.
    """
    cents = value.quantize(_CENTS, rounding=ROUND_HALF_UP)
    out = float(cents)
    if Decimal(repr(out)) != cents:
        raise ExactValueError(TOTAL_NOT_EXACT)
    return out


def _diagnostic_amount(value: Any, index: int) -> Any:
    """The scalar ``amount`` of an unclassified row, refused when its output number would differ from its source."""
    out = scalar(value)
    source = exact_value(value)
    if source is not None and exact_value(out) != source:
        raise ExactValueError(unclassified_amount_not_exact(index))
    return out


def _normalize_name(name: Any) -> str:
    if isinstance(name, str):
        return " ".join(name.split()).casefold()
    return ""


def _group_key(txn: dict[str, Any], position: int) -> tuple[str, str | int]:
    """(grouping, key): counterpartyId first, normalised name second, the row itself last.

    The last fallback is the row's walk-wide position after deduplication,
    in its own key namespace, so each anonymous row is its own group even
    when its transaction id is missing, not a string, empty or the text
    ``None`` (D16 (a)).
    """
    counterparty_id = txn.get("counterpartyId")
    if isinstance(counterparty_id, str) and counterparty_id:
        return ("counterparty_id", counterparty_id)
    normalized = _normalize_name(txn.get("counterpartyName"))
    if normalized:
        return ("name", normalized)
    return ("transaction", position)


def _new_group(key: tuple[str, str]) -> dict[str, Any]:
    return {
        "key": key,
        "counterparty_id": key[1] if key[0] == "counterparty_id" else None,
        "names": Counter(),
        "total": _ZERO,
        "count": 0,
        "by_label": defaultdict(lambda: {"count": 0, "total": _ZERO}),
        "sample_ids": [],
    }


def _add_to_group(group: dict[str, Any], txn: dict[str, Any], label: str, amount: Decimal) -> None:
    name = txn.get("counterpartyName")
    if isinstance(name, str) and name.strip():
        group["names"][name.strip()] += 1
    group["total"] += amount
    group["count"] += 1
    group["by_label"][label]["count"] += 1
    group["by_label"][label]["total"] += amount
    if len(group["sample_ids"]) < SAMPLE_IDS and scalar_str(txn.get("id")):
        group["sample_ids"].append(txn.get("id"))


def _display_name(group: dict[str, Any]) -> str:
    return (group["names"].most_common(1) or [("", 0)])[0][0]


def _siblings(entries: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Id groups whose non-empty normalised source names match, two or more per name."""
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        normalized = _normalize_name(entry["_source_name"])
        if entry["counterparty_id"] and normalized:
            by_name[normalized].append(entry)
    return {name: group for name, group in by_name.items() if len(group) >= 2}


def _hint(bucket: str, display_name: str) -> str:
    hint = BUCKET_HINTS[bucket]
    if display_name.strip().casefold().startswith(_MERCURY_PREFIX):
        hint = f"{hint}. {MERCURY_HINT}"
    return hint


def summarize(
    transactions: list[dict[str, Any]],
    *,
    year: int,
    threshold: float | int,
    recipients_by_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Group one year of transactions per recipient for a 1099 cross-check.

    ``recipients_by_id`` (from ``GET /recipients``) upgrades a group's
    confidence to ``high`` and supplies the canonical display name when the
    transaction's ``counterpartyId`` matches a known recipient.
    ``transactions`` is a completed, deduplicated walk: a direct caller that
    repeats a usable transaction id gets separate groups for those rows.

    Raises :class:`~mercury_multiorg_mcp.errors.ExactValueError` when a
    status key cannot be returned unchanged or two statuses would share one
    key (checked first, before any amount is added), when a money field
    cannot be emitted exactly in cents, or when a copied unclassified amount
    would change; the report is then withheld as a whole.
    """
    recipients_by_id = recipients_by_id or {}
    threshold_cents = validate_threshold(threshold)
    preflight_status_keys(transactions, year)  # every status key is checked before any amount is added
    try:
        with localcontext(TOTALS_CONTEXT):
            return _summarize(transactions, year, threshold_cents, recipients_by_id)
    except DecimalException:
        raise ExactValueError(TOTAL_NOT_EXACT) from None


def _summarize(
    transactions: list[dict[str, Any]],
    year: int,
    threshold_cents: Decimal,
    recipients_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    groups: dict[tuple[str, str | int], dict[str, Any]] = {}
    review: dict[str, dict[tuple[str, str | int], dict[str, Any]]] = {bucket: {} for bucket in BUCKET_HINTS}
    excluded: dict[str, dict[str, Any]] = defaultdict(lambda: {"count": 0, "amount": _ZERO})
    unclassified: list[dict[str, Any]] = []
    fallback_included = 0

    for position, txn in enumerate(transactions):
        # Year attribution: postedAt (what the dashboard shows). createdAt is
        # only a fallback for the odd settled row that carries no postedAt;
        # the API's posted-date filter cannot return such a row, so the
        # fallback counter is normally 0.
        basis, used_fallback = year_basis(txn)
        if _year_of(basis) != year:
            bucket = excluded["outside_year"]
            bucket["count"] += 1
            bucket["amount"] += to_cents(txn.get("amount")) or _ZERO
            continue

        verdict = classify(txn)
        if verdict.decision == "exclude":
            bucket = excluded[verdict.label]
            bucket["count"] += 1
            bucket["amount"] += to_cents(txn.get("amount")) or _ZERO
            continue
        if verdict.decision == "unclassified":
            # Diagnostic row: every field is scalar-projected (B4); a value that
            # arrives as an object or array is reported as null, never copied.
            unclassified.append(
                {
                    "id": scalar(txn.get("id")),
                    "kind": scalar(txn.get("kind")),
                    "status": scalar(txn.get("status")),
                    "amount": _diagnostic_amount(txn.get("amount"), len(unclassified)),
                    "postedAt": scalar(txn.get("postedAt")),
                    "counterpartyName": scalar(txn.get("counterpartyName")),
                    "reason": verdict.reason,
                }
            )
            continue

        amount = -(to_cents(txn.get("amount")) or _ZERO)  # outgoing, stored positive
        key = _group_key(txn, position)
        if verdict.decision == "needs_review":
            table = review[verdict.label]
            group = table.get(key)
            if group is None:
                group = table[key] = _new_group(key)
            _add_to_group(group, txn, str(txn.get("kind")), amount)
            continue

        group = groups.get(key)
        if group is None:
            group = groups[key] = _new_group(key)
        _add_to_group(group, txn, verdict.label, amount)
        if used_fallback:
            fallback_included += 1

    recipients_out: list[dict[str, Any]] = []
    for group in groups.values():
        grouping, _ = group["key"]
        cid = group["counterparty_id"]
        recipient = recipients_by_id.get(cid) if cid else None
        if recipient is not None:
            confidence = "high"
            source = scalar_str(recipient.get("name")) or _display_name(group)
        elif grouping == "counterparty_id":
            confidence = "medium"
            source = _display_name(group)
        else:
            confidence = "low"
            source = _display_name(group)
        recipients_out.append(
            {
                "display_name": source or PLACEHOLDER,
                "recipient_id": cid if recipient is not None else None,
                "counterparty_id": cid,
                "grouping": grouping,
                "confidence": confidence,
                "total": _money(group["total"]),
                "payment_count": group["count"],
                "by_method": {
                    m: {"count": v["count"], "total": _money(v["total"])} for m, v in sorted(group["by_label"].items())
                },
                "flagged": group["total"] >= threshold_cents,
                "possible_same_payee": [],
                "name_merged_total": _money(group["total"]),
                "flagged_for_review": False,
                "_total": group["total"],
                "_source_name": source,
            }
        )

    # Post-pass: the same payee under several counterparty ids (a recipient
    # re-created, a name-matched external id) shows up as separate id-groups
    # with the same normalised name. Surface the merge so a reviewer sees
    # when the combined total crosses the threshold. The name compared is the
    # source before the display placeholder (D16 (b)): a genuine name spelled
    # like the placeholder matches, and a name that normalizes to empty gives
    # no evidence.
    for siblings in _siblings(recipients_out).values():
        merged = sum((e["_total"] for e in siblings), _ZERO)
        for entry in siblings:
            entry["possible_same_payee"] = [e["counterparty_id"] for e in siblings if e is not entry]
            entry["name_merged_total"] = _money(merged)
            entry["flagged_for_review"] = merged >= threshold_cents
    for entry in recipients_out:
        del entry["_total"], entry["_source_name"]
    recipients_out.sort(key=lambda r: (-r["total"], r["display_name"]))

    needs_review_out: dict[str, list[dict[str, Any]]] = {}
    needs_review_total = _ZERO
    needs_review_count = 0
    for bucket, table in review.items():
        entries = []
        for group in table.values():
            source = _display_name(group)
            display = source or PLACEHOLDER
            entries.append(
                {
                    "display_name": display,
                    "counterparty_id": group["counterparty_id"],
                    "count": group["count"],
                    "total": _money(group["total"]),
                    "by_kind": {
                        k: {"count": v["count"], "total": _money(v["total"])} for k, v in sorted(group["by_label"].items())
                    },
                    "would_flag": group["total"] >= threshold_cents,
                    "sample_transaction_ids": list(group["sample_ids"]),
                    "hint": _hint(bucket, display),
                    "possible_same_payee": [],
                    "name_merged_total": _money(group["total"]),
                    "would_flag_merged": False,
                    "_total": group["total"],
                    "_source_name": source,
                }
            )
            needs_review_total += group["total"]
            needs_review_count += group["count"]
        # Same post-pass as for recipients, inside this bucket only: the same
        # payee under several counterparty ids ("ACME LLC" / "Acme Llc") must
        # not hide below the threshold as two small rows.
        for siblings in _siblings(entries).values():
            merged = sum((e["_total"] for e in siblings), _ZERO)
            for entry in siblings:
                entry["possible_same_payee"] = [e["counterparty_id"] for e in siblings if e is not entry]
                entry["name_merged_total"] = _money(merged)
                entry["would_flag_merged"] = merged >= threshold_cents
        for entry in entries:
            del entry["_total"], entry["_source_name"]
        entries.sort(key=lambda r: (-r["total"], r["display_name"]))
        needs_review_out[bucket] = entries

    reportable_total = sum((g["total"] for g in groups.values()), _ZERO)
    return {
        "year": year,
        "threshold": _money(threshold_cents),
        "date_basis": {
            "field": "postedAt",
            "timezone": "UTC",
            "fallback_to_createdAt_count": fallback_included,
        },
        "status_basis": sorted(SETTLED_STATUSES),
        "totals": {
            "reportable_total": _money(reportable_total),
            "reportable_payment_count": sum(g["count"] for g in groups.values()),
            "recipient_count": len(recipients_out),
            "flagged_count": sum(1 for r in recipients_out if r["flagged"]),
            "needs_review_total": _money(needs_review_total),
            "needs_review_count": needs_review_count,
            "reportable_total_upper_bound": _money(reportable_total + needs_review_total),
            "unclassified_count": len(unclassified),
            "transactions_scanned": len(transactions),
        },
        "recipients": recipients_out,
        "needs_review": needs_review_out,
        "unclassified": unclassified,
        "excluded_summary": {
            category: {"count": v["count"], "amount": _money(v["amount"])} for category, v in sorted(excluded.items())
        },
    }
