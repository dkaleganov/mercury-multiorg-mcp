r"""The output pass for every completed JSON result (v0.1.9, MER-03).

:func:`harden` runs once per completed result, after joins, grouping and
projection, before the SDK builds either output (the text block and
structuredContent come from the same returned dict). It applies these rules:

- Free-text values (:data:`FREE_TEXT_KEYS`: names, memos, notes,
  descriptions, file names and other human-typed labels) keep their first
  :data:`MAX_TEXT_CHARS` code points as received, and then every disallowed
  code point becomes visible text: ``\u`` and four lowercase hex digits, or
  ``\U`` and eight above U+FFFF (``\u202e``, ``\U000e0041``). A cut never
  splits an escape, and escaping never makes a value count as cut.
- Every other string and every key is an exact value, returned unchanged
  or not at all: one that holds a disallowed code point, or exceeds
  :data:`MAX_EXACT_CHARS` code points, withholds the whole result with
  :class:`~mercury_multiorg_mcp.errors.ExactValueError`, whose fixed text
  names the field by its declared path only.
- The object that holds a cut value lists it in ``truncated_fields``
  (``key[i]`` for an item of a list of strings), appended after its
  original keys; the result gains ``truncated_field_count`` and then
  ``escaped_characters`` right after ``entity`` (first when there is no
  ``entity``), each only when above zero. Generated metadata is never
  visited. Backslashes are left as they are: escaped text is display text.

The disallowed set is a fixed table of 24 code-point ranges (2,314 code
points) built from Unicode 16.0: every Cc and Cf code point except TAB and
LF, U+2028, U+2029, the surrogates U+D800-DFFF and the whole tag block
U+E0000-E007F, unassigned members included. A member an older interpreter
calls unassigned stays in the table.
"""

from __future__ import annotations

import re
from typing import Any

from .errors import ExactValueError

MAX_TEXT_CHARS = 5000
MAX_EXACT_CHARS = 1000

# 24 ranges, inclusive. TAB (U+0009) and LF (U+000A) are outside the table.
DISALLOWED_RANGES: tuple[tuple[int, int], ...] = (
    (0x0000, 0x0008), (0x000B, 0x001F), (0x007F, 0x009F), (0x00AD, 0x00AD),
    (0x0600, 0x0605), (0x061C, 0x061C), (0x06DD, 0x06DD), (0x070F, 0x070F),
    (0x0890, 0x0891), (0x08E2, 0x08E2), (0x180E, 0x180E), (0x200B, 0x200F),
    (0x2028, 0x202E), (0x2060, 0x2064), (0x2066, 0x206F), (0xD800, 0xDFFF),
    (0xFEFF, 0xFEFF), (0xFFF9, 0xFFFB), (0x110BD, 0x110BD), (0x110CD, 0x110CD),
    (0x13430, 0x1343F), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE007F),
)

_DISALLOWED = re.compile(
    "[" + "".join(rf"\U{lo:08x}-\U{hi:08x}" for lo, hi in DISALLOWED_RANGES) + "]"
)

# Free text: a string under one of these keys, or a string item of a list under one, is cut and escaped.
FREE_TEXT_KEYS = frozenset(
    {
        # names
        "name", "nickname", "legalBusinessName", "dbaName", "companyLegalName", "securityName", "security",
        "nameOnCard", "firstName", "lastName", "counterpartyName", "counterpartyNickname", "recipientName",
        "display_name",
        # memos and notes
        "note", "externalMemo", "payerMemo", "internalNote",
        # descriptions
        "bankDescription", "description", "additionalDetails", "creditDescription", "feeDescription",
        "manualAmendmentDescription", "reasonForFailure", "reason", "hint",
        # file names
        "fileName",
        # other human-typed labels
        "email", "emails", "contactEmail", "ccEmails", "invoiceNumber", "poNumber", "checkNumber",
        # the caller's own text
        "search",
    }
)

# Exact business names, declared so an error path can print them. Every key is
# exact whatever its name; these lists only decide what a path may show.
EXACT_KEYS = frozenset(
    {
        # ids
        "id", "accountId", "cardId", "counterpartyId", "customerId", "destinationAccountId", "recipientId",
        "resourceId", "userId", "feeTransactionId", "depositCounterpartyId", "withdrawalCounterpartyId",
        "recipient_id", "counterparty_id", "possible_same_payee", "sample_transaction_ids", "account_id",
        "treasury_id", "invoice_id", "entity",
        # amounts, balances, rates
        "amount", "availableBalance", "currentBalance", "inFlightBalance", "endingBalance", "balance", "netAmount",
        "treasuryFee", "amountCents", "atmAmountCents", "remainingAmountCents", "convertedFromAmount",
        "convertedToAmount", "exchangeRate", "feeAmount", "feePercentage", "quantity", "unitPrice", "salesTaxRate",
        "resourceVersion",
        # dates and times
        "createdAt", "postedAt", "estimatedDeliveryDate", "failedAt", "dateLastPaid", "uploadedAt", "startDate",
        "endDate", "month", "canonicalDay", "periodStart", "periodEnd", "creationDate", "updatedAt", "invoiceDate",
        "dueDate", "canceledAt", "servicePeriodStartDate", "servicePeriodEndDate", "deletedAt", "occurredAt",
        "postedStart", "postedEnd", "start", "end", "since",
        # enums and codes
        "kind", "type", "status", "mercuryCategory", "category", "categoryCode", "currency", "currencyCode",
        "convertedFromCurrency", "convertedToCurrency", "defaultPaymentMethod", "formType", "subscriptionTier",
        "billingCadence", "documentType", "physicalCardStatus", "spendLimitType", "interval", "organizationRole",
        "resourceType", "operationType", "sweepDirection", "tradeAction", "categoryLocks", "changedPaths",
        "eventTypes", "filterPaths", "grouping", "confidence", "status_basis", "field", "timezone",
        "document_type", "resource_type",
        # boolean flags
        "achDebitEnabled", "canReceiveTransactions", "creditCardEnabled", "dbaIsDefault", "isAgentCard",
        "isBusiness", "useRealAccountNumber", "visibleForCardSpend", "visibleForOther", "visibleForReimbursements",
        # links, masked values, server constants
        "dashboardLink", "api_base", "accountNumberLast4", "einLast4", "lastFour", "url_fingerprint", "version",
        "transport",
        # generated counts, totals and flags
        "count", "document_count", "documents_enabled", "duplicates_dropped", "enabled", "entities_with_token",
        "entity_count", "fallback_to_createdAt_count", "flagged", "flagged_count", "flagged_for_review", "limit",
        "name_merged_total", "needs_review_count", "needs_review_total", "patchOmitted", "payment_count",
        "read_only", "recipient_count", "recipient_duplicates_dropped", "recipients_with_docs",
        "reportable_payment_count", "reportable_total", "reportable_total_upper_bound", "threshold",
        "token_configured", "total", "transactionCount", "transactions_scanned", "truncated", "unclassified_count",
        "would_flag", "would_flag_merged", "year",
        # containers from the specs
        "budgets", "categoryData", "currencyExchangeInfo", "dbas", "details", "dividends", "lineItems", "merchant",
        "merchantLock", "netReturns", "spendLimit",
        # generated containers
        "accounts", "api_filter", "attachments", "by_kind", "by_method", "card", "cards", "categories",
        "credit_accounts", "customers", "date_basis", "documents", "entities", "events", "excluded_summary",
        "filters", "invoice", "invoices", "merchants", "mergePatch", "needs_review", "organization",
        "previousValues", "recipients", "recipients_without_docs", "statements", "totals", "transactions",
        "treasury_accounts", "unclassified", "users", "webhooks",
    }
)

# Added only by this pass; no projection spec and no generated business field uses them.
RESERVED_KEYS = ("truncated_field_count", "escaped_characters", "truncated_fields")

# Maps whose keys are data-dependent labels: a path prints any key inside one as `[*]`.
KEYED_MAPS = frozenset({"by_method", "by_kind", "needs_review", "excluded_summary"})

_DECLARED = FREE_TEXT_KEYS | EXACT_KEYS | frozenset(RESERVED_KEYS)
_EXACT_RULE = "contains a disallowed code point or exceeds 1,000 code points; exact values are returned unchanged or not at all"


def disallowed(ch: str) -> bool:
    """Whether one code point is in the escape table (the production matching predicate)."""
    return _DISALLOWED.fullmatch(ch) is not None


def _escape_one(match: re.Match[str]) -> str:
    cp = ord(match.group())
    return f"\\u{cp:04x}" if cp <= 0xFFFF else f"\\U{cp:08x}"


def escape_text(text: str) -> tuple[str, int]:
    """``(text with every disallowed code point escaped, number of code points escaped)``. Escape-only, no cap."""
    return _DISALLOWED.subn(_escape_one, text)


def exact_ok(text: str) -> bool:
    """Whether an exact value or key can be returned unchanged."""
    return len(text) <= MAX_EXACT_CHARS and _DISALLOWED.search(text) is None


def exact_error(path: str) -> ExactValueError:
    """The fixed refusal for an exact value at ``path`` (declared names, indexes and ``[*]`` only)."""
    return ExactValueError(f"result withheld: {path} {_EXACT_RULE}")


def key_error(parent: str) -> ExactValueError:
    """The fixed refusal for a key, named by its parent's path."""
    return ExactValueError(f"result withheld: a key of {parent or 'the result'} {_EXACT_RULE}")


class _Counts:
    __slots__ = ("cut", "escaped")

    def __init__(self) -> None:
        self.cut = 0
        self.escaped = 0


def _child(path: str, key: str, keyed: bool) -> str:
    if keyed:
        return f"{path}[*]"
    shown = key if key in _DECLARED else "?"
    return f"{path}.{shown}" if path else shown


def _free(text: str, counts: _Counts) -> tuple[str, bool]:
    cut = len(text) > MAX_TEXT_CHARS
    if cut:
        text = text[:MAX_TEXT_CHARS]
        counts.cut += 1
    escaped, n = escape_text(text)
    counts.escaped += n
    return escaped, cut


def _walk_list(items: list[Any], key: str, path: str, free: bool, counts: _Counts, cuts: list[str]) -> None:
    for index, item in enumerate(items):
        where = f"{path}[{index}]"
        if isinstance(item, str):
            if free:
                items[index], cut = _free(item, counts)
                if cut:
                    cuts.append(f"{key}[{index}]")
            elif not exact_ok(item):
                raise exact_error(where)
        elif isinstance(item, dict):
            _walk_dict(item, where, False, counts)
        elif isinstance(item, list):
            _walk_list(item, key, where, free, counts, cuts)


def _walk_dict(obj: dict[str, Any], path: str, keyed: bool, counts: _Counts) -> None:
    cuts: list[str] = []
    for key, value in list(obj.items()):
        if not isinstance(key, str) or not exact_ok(key):
            raise key_error(path)
        where = _child(path, key, keyed)
        if isinstance(value, str):
            if key in FREE_TEXT_KEYS:
                obj[key], cut = _free(value, counts)
                if cut:
                    cuts.append(key)
            elif not exact_ok(value):
                raise exact_error(where)
        elif isinstance(value, dict):
            _walk_dict(value, where, key in KEYED_MAPS, counts)
        elif isinstance(value, list):
            _walk_list(value, key, where, key in FREE_TEXT_KEYS, counts, cuts)
    if cuts:
        obj["truncated_fields"] = cuts


def harden(result: dict[str, Any]) -> dict[str, Any]:
    """Apply the output pass to one completed result; return it, or raise :class:`ExactValueError`.

    Called positionally, once per completed result. Clean results come back
    unchanged (the same object, no counts added).
    """
    counts = _Counts()
    _walk_dict(result, "", False, counts)
    added: dict[str, int] = {}
    if counts.cut:
        added["truncated_field_count"] = counts.cut
    if counts.escaped:
        added["escaped_characters"] = counts.escaped
    if not added:
        return result
    if "entity" not in result:
        return {**added, **result}
    out: dict[str, Any] = {}
    for key, value in result.items():
        out[key] = value
        if key == "entity":
            out.update(added)
    return out
