"""
Classification and aggregation of Etsy payment account ledger entries into expense categories.

This module is intentionally free of Frappe imports so it can be unit tested without a site.
The Frappe-specific part (building the Journal Entry) lives in ``etsy_shop.py``.

Etsy's ledger (``getShopPaymentAccountLedgerEntries``) contains every movement on the
seller's payment account: sales, refunds, deposits (payouts) and all the fees Etsy charges.
Only the fee-like entries are relevant for the fee Journal Entries (one per month, or one per payout
window, see ``plan_fee_settlements``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
	from .datastruct import LedgerEntry


class LedgerLike(Protocol):
	"""The subset of ``LedgerEntry`` this module needs - handy for tests."""

	entry_id: int
	amount: int
	currency: str
	description: str
	ledger_type: str | None
	reference_type: str | None


### Categories

CATEGORY_FEES = "Fees"
CATEGORY_MARKETING = "Marketing"
CATEGORY_SHIPPING = "Shipping"
CATEGORY_OTHER = "Other"

CATEGORIES = (CATEGORY_FEES, CATEGORY_MARKETING, CATEGORY_SHIPPING, CATEGORY_OTHER)

# Sentinel for ledger entries that only move money and are never an expense.
TRANSFER = "__transfer__"

# Etsy reports ledger amounts as integers in the smallest currency unit (cents)
LEDGER_DIVISOR = 100


### Ledger type rules

# Etsy returns machine tokens rather than prose. In a real shop ledger ``description`` is identical
# to ``ledger_type`` for every entry ("prolist", "PAYMENT_GROSS", "vat_seller_services", ...), so
# ``ledger_type`` is the primary signal and the description keywords further below are only a
# fallback for shops or locales that do return prose.
#
# Matching is by substring, first match wins, so the more specific patterns come first.
LEDGER_TYPE_RULES: tuple[tuple[str, str], ...] = (
	### specific fees - these contain substrings used by the broader rules below, so they come first
	("payment_processing_fee", CATEGORY_FEES),
	("processing_fee", CATEGORY_FEES),
	("shipping_transaction", CATEGORY_FEES),  # Etsy's fee on the shipping part of an order
	("shipping_label", CATEGORY_SHIPPING),
	("shipping_purchase", CATEGORY_SHIPPING),
	("postage", CATEGORY_SHIPPING),
	### money movement - never an expense of the seller
	("payment_gross", TRANSFER),  # a buyer payment landing on the Etsy balance
	("payment_net", TRANSFER),
	("billing_payment", TRANSFER),  # the seller settling an Etsy bill by card - see is_bill_payment
	("bill_payment", TRANSFER),
	("sales_tax", TRANSFER),  # marketplace facilitator tax Etsy collects from buyers and remits
	("disburse", TRANSFER),  # DISBURSE2 / disbursement - booked separately as payouts
	("payout", TRANSFER),
	("deposit", TRANSFER),
	# Etsy charging the card on file for a negative balance or a refund: the live token is "RECOUP",
	# older shops and the docs say "recoupment" (this substring matches both)
	("recoup", TRANSFER),
	("reversal", TRANSFER),
	("payment", TRANSFER),
	("sale", TRANSFER),
	### marketing
	("prolist", CATEGORY_MARKETING),  # Etsy Ads
	("offsite_ad", CATEGORY_MARKETING),
	("etsy_ad", CATEGORY_MARKETING),
	("advertis", CATEGORY_MARKETING),
	("marketing", CATEGORY_MARKETING),
	("promoted", CATEGORY_MARKETING),
	### fees
	("regulatory", CATEGORY_FEES),
	("transaction", CATEGORY_FEES),
	("listing", CATEGORY_FEES),
	("renew", CATEGORY_FEES),
	("seller_services", CATEGORY_FEES),
	("subscription", CATEGORY_FEES),
	("etsy_plus", CATEGORY_FEES),
	("operating_fee", CATEGORY_FEES),
)

# Applied only after the description keywords, so a generic "fee" ledger type never overrides a
# description that names a more specific category.
GENERIC_FEE_LEDGER_TYPES = ("fee",)

# ledger types that mark a tax charged on top of a fee (e.g. "vat_seller_services")
TAX_PREFIXES = ("vat", "tax", "gst", "hst", "pst", "qst", "sales tax")

# ordered keyword rules on the description - first match wins
KEYWORD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
	(
		CATEGORY_MARKETING,
		(
			"etsy ads",
			"etsy ad ",
			"offsite ad",
			"off-site ad",
			"offsite_ad",
			"advertis",
			"promoted",
			"marketing",
			"ads bill",
			"ads credit",
			"ad credit",
			"ads fee",
			"ad fee",
		),
	),
	(
		CATEGORY_SHIPPING,
		(
			"postage",
			"shipping label",
			"shipping-label",
			"shipping_label",
			"delivery label",
			"label",
		),
	),
	(
		CATEGORY_FEES,
		(
			"listing fee",
			"transaction fee",
			"processing fee",
			"payment processing",
			"regulatory",
			"operating fee",
			"share & save",
			"share and save",
			"subscription",
			"etsy plus",
			"pattern",
			"set-up fee",
			"setup fee",
			"seller fee",
			"fee",
		),
	),
)

REFERENCE_TYPE_RULES: dict[str, str] = {
	"ads": CATEGORY_MARKETING,
	"ad": CATEGORY_MARKETING,
	"advertising": CATEGORY_MARKETING,
	"offsite_ads": CATEGORY_MARKETING,
	"etsy_ads": CATEGORY_MARKETING,
	"prolist": CATEGORY_MARKETING,
	"shipping_label": CATEGORY_SHIPPING,
	"label": CATEGORY_SHIPPING,
	"postage": CATEGORY_SHIPPING,
	"listing": CATEGORY_FEES,
	"transaction": CATEGORY_FEES,
	"processing_fee": CATEGORY_FEES,
	"fee": CATEGORY_FEES,
}


### Payouts

# Etsy moves money to the seller's bank with a "disbursement" (the live API returns the token
# ``DISBURSE2``). A payout the bank sends back arrives as a positive entry of the same type.
PAYOUT_PATTERNS = ("disburse", "payout")
PAYOUT_DESCRIPTION_PREFIXES = (
	"deposit",
	"payout",
	"disburse",
	"returned deposit",
	"returned disbursement",
)


def is_payout(entry: LedgerLike | LedgerEntry) -> bool:
	"""
	True for payouts from the Etsy balance to the seller's bank account, and for payouts that the
	bank returned (positive amount, same ledger type).
	"""
	if not entry.amount:
		return False

	ledger_type = (entry.ledger_type or "").strip().lower()
	if any(pattern in ledger_type for pattern in PAYOUT_PATTERNS):
		return True
	if "deposit" in ledger_type:
		# "deposit" is ambiguous across shops: only treat it as a payout when money actually left
		# the Etsy balance, so an incoming deposit is never booked as a bank transfer.
		return entry.amount < 0

	description = (entry.description or "").strip().lower()
	return description.startswith(PAYOUT_DESCRIPTION_PREFIXES)


### Bill payments

# When the Etsy balance turns negative Etsy charges the card on file to settle it. The live API
# returns the token ``billing_payment`` (a positive amount: money into the Etsy balance); older
# shops and the docs also call it a bill payment or recoupment. A card charge that funds a buyer
# refund (or covers a negative balance) arrives as ``RECOUP``.
BILL_PAYMENT_PATTERNS = ("billing_payment", "bill_payment", "recoup")
BILL_PAYMENT_DESCRIPTION_PREFIXES = ("billing payment", "bill payment", "recoup")


def is_bill_payment(entry: LedgerLike | LedgerEntry) -> bool:
	"""True for a card charge that settles a negative Etsy balance (money into the Etsy balance)."""
	if not entry.amount or entry.amount < 0:
		return False

	ledger_type = (entry.ledger_type or "").strip().lower()
	if any(pattern in ledger_type for pattern in BILL_PAYMENT_PATTERNS):
		return True

	description = (entry.description or "").strip().lower()
	if description.startswith(BILL_PAYMENT_DESCRIPTION_PREFIXES):
		return True
	return is_refund_charge(entry)


# When a seller refunds a buyer and the Etsy balance cannot cover it, Etsy charges the card on file
# right away. The monthly statement shows it as "Charge for refund Order #..." (type Payment); it is
# booked exactly like a bill payment: card -> Etsy clearing.
REFUND_CHARGE_PATTERNS = ("charge_for_refund", "refund_charge", "charge_refund", "refund_recoup")
REFUND_CHARGE_DESCRIPTION_PREFIXES = ("charge for refund",)
# positive refund-like entries that are NOT card charges: the sales tax Etsy returns to the seller
# (it reverses the tax Etsy remitted), credits of fees and the reversal of a failed refund
REFUND_CHARGE_EXCLUDE = ("sales_tax", "sales tax", "fee", "credit", "vat", "tax_", "revers")


def is_refund_charge(entry: LedgerLike | LedgerEntry) -> bool:
	"""True for a card charge Etsy made to fund a buyer refund (money into the Etsy balance)."""
	if not entry.amount or entry.amount < 0:
		return False

	ledger_type = (entry.ledger_type or "").strip().lower()
	description = (entry.description or "").strip().lower()
	if any(p in ledger_type for p in REFUND_CHARGE_PATTERNS) or description.startswith(
		REFUND_CHARGE_DESCRIPTION_PREFIXES
	):
		return True

	# Etsy's machine token for this entry is not documented: accept any positive "refund" entry that is
	# neither a fee credit nor a tax adjustment. A wrong guess is harmless because the Journal Entry is
	# only created once a card transaction with the converted amount is found.
	haystack = f"{ledger_type} {description} {(entry.reference_type or '').strip().lower()}"
	if "refund" not in haystack or any(x in haystack for x in REFUND_CHARGE_EXCLUDE):
		return False
	return classify_ledger_entry(entry) is None


### Buyer refunds -> credit notes


def refund_share(refund_amount: float, grandtotal: float, buyer_sales_tax: float) -> float:
	"""
	The seller's part of a refund to a buyer.

	Etsy refunds the buyer from the order total including the US / marketplace sales tax, then returns
	the tax part to the seller because Etsy itself remitted it. That tax was never the seller's
	revenue (it is not on the Sales Invoice), so the credit note covers the rest, in the same
	proportion. Example (order 4237975136): refund 12.72 of 48.76 incl. 2.76 tax -> 12.00.
	"""
	if not refund_amount or not grandtotal:
		return 0.0
	revenue = grandtotal - (buyer_sales_tax or 0.0)
	return round(refund_amount * revenue / grandtotal, 2)


def refund_shares(
	refund_amounts: list[float], grandtotal: float, buyer_sales_tax: float, fully_refunded: bool = False
) -> list[float]:
	"""
	The seller's share of each refund on an order. For an order Etsy reports as cancelled or fully
	refunded, the shares are topped up to the whole sale, because a cancellation does not always
	show up as a refund entry on the receipt.
	"""
	shares = [refund_share(a, grandtotal, buyer_sales_tax) for a in refund_amounts]
	if fully_refunded:
		rest = round(refund_share(grandtotal, grandtotal, buyer_sales_tax) - sum(shares), 2)
		if rest > 0.01:
			shares.append(rest)
	return shares


def missing_refund_credit(refund_shares: list[float], credited: float, tolerance: float = 0.01) -> float:
	"""
	How much credit note is still missing for an order, given the seller's share of every refund Etsy
	reports and the credit already booked (positive number, e.g. the sum of existing return invoices,
	including returns booked by hand). Returns 0 when nothing is missing.
	"""
	missing = round(sum(refund_shares) - (credited or 0.0), 2)
	return missing if missing > tolerance else 0.0


def return_posting_timestamp(
	refunded_at: datetime, invoice_date: date | str, invoice_time: time | timedelta | str | None
) -> tuple[date, time]:
	"""
	Posting date and time of a credit note for a refund at ``refunded_at`` (site clock).

	ERPNext requires a return to be posted after the invoice it returns. A refund on the invoice's
	day (or an invoice dated a little later, e.g. one dated by UTC) would otherwise fail with
	"Posting timestamp must be after ...". Such a refund is posted one second after the invoice,
	or at 23:59:59 of the invoice's day when that second would pass midnight.
	"""
	if isinstance(invoice_date, str):
		invoice_date = date.fromisoformat(invoice_date)
	if isinstance(invoice_date, datetime):
		invoice_date = invoice_date.date()
	if isinstance(invoice_time, timedelta):  # how the database returns a Time field
		seconds = int(invoice_time.total_seconds()) % 86400
		invoice_time = time(seconds // 3600, seconds % 3600 // 60, seconds % 60)
	elif isinstance(invoice_time, str):
		invoice_time = time.fromisoformat(invoice_time.split(".")[0])
	invoice_at = datetime.combine(invoice_date, (invoice_time or time.min).replace(microsecond=0))

	refunded_at = to_naive(refunded_at)
	if refunded_at > invoice_at:
		return refunded_at.date(), refunded_at.time()
	after = invoice_at + timedelta(seconds=1)
	if after.date() != invoice_date:
		return invoice_date, time(23, 59, 59)
	return after.date(), after.time()


### Bank transaction matching


@dataclass(frozen=True)
class BankLine:
	"""The subset of an ERPNext Bank Transaction needed to match it to an Etsy ledger entry."""

	name: str
	date: date
	deposit: float = 0.0
	withdrawal: float = 0.0
	description: str = ""


def match_bank_transaction(
	lines: list[BankLine],
	on_date: date,
	direction: str,
	amount: float | None = None,
	pattern: str = "",
	window_days: int = 7,
) -> tuple[str | None, str]:
	"""
	Pick the one bank transaction that belongs to an Etsy ledger entry.

	``direction`` is ``"deposit"`` (money arrived, e.g. a payout to Wise) or ``"withdrawal"`` (money
	left, e.g. Etsy charging the card). ``amount`` must match to the cent when given; pass ``None``
	when the bank account is in another currency than the Etsy ledger (a USD bill charged to a CAD
	card), then the closest date wins. ``pattern`` must appear in the description (case-insensitive).

	Returns ``(name, "")`` or ``(None, reason)``. Never guesses: two candidates on the same distance
	from ``on_date`` are reported as ambiguous instead of picking one.
	"""
	needle = (pattern or "").strip().lower()
	candidates: list[tuple[int, BankLine]] = []
	for line in lines:
		value = line.deposit if direction == "deposit" else line.withdrawal
		if not value or value <= 0:
			continue
		if amount is not None and round(value, 2) != round(abs(amount), 2):
			continue
		if needle and needle not in (line.description or "").lower():
			continue
		gap = abs((line.date - on_date).days)
		if gap > window_days:
			continue
		candidates.append((gap, line))

	if not candidates:
		return None, "no matching bank transaction"

	candidates.sort(key=lambda c: (c[0], c[1].name))
	if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
		names = ", ".join(c[1].name for c in candidates if c[0] == candidates[0][0])
		return None, f"ambiguous: {names}"
	return candidates[0][1].name, ""


### Data classes


@dataclass(frozen=True)
class FeeClassification:
	category: str
	is_tax: bool = False

	@property
	def key(self) -> tuple[str, bool]:
		return (self.category, self.is_tax)

	@property
	def label(self) -> str:
		if self.is_tax:
			return f"Tax on {self.category}"
		return self.category


@dataclass
class FeeBucket:
	"""All ledger entries of one classification, netted."""

	classification: FeeClassification
	total: float = 0.0  # in currency units; negative = charge, positive = credit / refund of a fee
	count: int = 0
	breakdown: dict[str, float] = field(default_factory=dict)  # by ledger description

	@property
	def label(self) -> str:
		return self.classification.label

	def add(self, description: str, amount: float):
		self.total = round(self.total + amount, 2)
		self.count += 1
		self.breakdown[description] = round(self.breakdown.get(description, 0.0) + amount, 2)


### Classification


def _normalise(value: str | None) -> str:
	return (value or "").strip().lower()


def _category_from_ledger_type(ledger_type: str) -> str | None:
	"""Return a category, ``TRANSFER`` for pure money movement, or ``None`` when nothing matches."""
	for pattern, category in LEDGER_TYPE_RULES:
		if pattern in ledger_type:
			return category
	return None


def _category_from_keywords(description: str) -> str | None:
	for category, keywords in KEYWORD_RULES:
		if any(keyword in description for keyword in keywords):
			return category
	return None


def _strip_tax_prefix(description: str) -> str:
	"""``"vat: etsy ads"`` -> ``"etsy ads"``, ``"tax on seller fees"`` -> ``"seller fees"``."""
	if ":" in description:
		return description.split(":", 1)[1].strip()
	for prefix in TAX_PREFIXES:
		if description.startswith(prefix):
			remainder = description[len(prefix) :].strip()
			for joiner in ("on ", "for "):
				if remainder.startswith(joiner):
					remainder = remainder[len(joiner) :]
			return remainder.strip()
	return description


def _is_tax(description: str, ledger_type: str) -> bool:
	"""
	True for a tax Etsy charges the seller on its own fees (``vat_seller_services``,
	``vat_on_processing_fees``, "VAT: Etsy Ads", ...).

	Tax the buyer paid on an order is not a seller tax; those entries carry the ``sales_tax``
	ledger type and are filtered out as transfers before this is called.
	"""
	return ledger_type.startswith(TAX_PREFIXES) or description.startswith(TAX_PREFIXES)


def classify_ledger_entry(entry: LedgerLike | LedgerEntry) -> FeeClassification | None:
	"""
	Return the expense classification of a ledger entry, or ``None`` when the entry is not an expense
	(sales, payouts, buyer refunds, buyer sales tax, zero amounts).
	"""
	if not entry.amount:
		return None

	description = _normalise(entry.description)
	ledger_type = _normalise(entry.ledger_type)
	reference_type = _normalise(entry.reference_type)

	category = _category_from_ledger_type(ledger_type)
	if category == TRANSFER:
		return None

	is_tax = _is_tax(description, ledger_type)

	if category is None:
		# fall back to the description, then to the object the entry refers to, and only then to a
		# generic "fee" ledger type - a specific description must win over a generic type
		haystack = _strip_tax_prefix(description) if is_tax else description
		category = _category_from_keywords(haystack) or REFERENCE_TYPE_RULES.get(reference_type)

	if category is None and any(t in ledger_type for t in GENERIC_FEE_LEDGER_TYPES):
		category = CATEGORY_FEES

	if category is None:
		if "refund" in ledger_type:
			# a refund to a buyer without any fee signal - not an expense of the seller
			return None
		category = CATEGORY_FEES if is_tax else CATEGORY_OTHER

	return FeeClassification(category=category, is_tax=is_tax)


### Aggregation


def ledger_amount(entry: LedgerLike | LedgerEntry) -> float:
	return round(entry.amount / LEDGER_DIVISOR, 2)


def aggregate_fees(entries: list[LedgerLike] | list[LedgerEntry]) -> list[FeeBucket]:
	"""
	Group all expense-like ledger entries into buckets by (category, is_tax).
	The result is ordered by category (Fees, Marketing, Shipping, Other), taxes after their category.
	"""
	buckets: dict[tuple[str, bool], FeeBucket] = {}

	for entry in entries:
		classification = classify_ledger_entry(entry)
		if classification is None:
			continue

		bucket = buckets.get(classification.key)
		if bucket is None:
			bucket = buckets[classification.key] = FeeBucket(classification=classification)

		bucket.add((entry.description or "").strip() or classification.label, ledger_amount(entry))

	def sort_key(bucket: FeeBucket):
		return (CATEGORIES.index(bucket.classification.category), bucket.classification.is_tax)

	return sorted((b for b in buckets.values() if b.total), key=sort_key)


def format_breakdown(bucket: FeeBucket, currency: str = "") -> str:
	"""Human readable one-liner used as remark on the Journal Entry rows."""
	parts = [
		f"{description}: {amount:.2f} {currency}".strip()
		for description, amount in sorted(bucket.breakdown.items(), key=lambda kv: kv[1])
	]
	return f"Etsy {bucket.label} ({bucket.count} entries) - " + "; ".join(parts)


### Journal Entry rows


@dataclass(frozen=True)
class LedgerRow:
	"""One line of a Journal Entry, in the currency of the Etsy ledger. Positive = debit."""

	account: str
	amount: float
	remark: str = ""


class CurrencyMismatch(ValueError):
	pass


class UnbalancedRows(ValueError):
	pass


def _round(value: float) -> float:
	return round(value + 0.0, 2)


def build_journal_rows(
	rows: list[LedgerRow],
	ledger_currency: str,
	company_currency: str,
	exchange_rate: float,
	account_currency_of: Callable[[str], str],
	rounding_account: str | None = None,
) -> list[dict]:
	"""
	Convert ``rows`` (balanced in ``ledger_currency``) into Journal Entry Account dicts.

	Every account may be held in the ledger currency or in the company currency. ERPNext computes
	the company currency amount of each row as ``amount_in_account_currency * exchange_rate`` rounded
	to the cent, so converting several rows independently can leave the entry off by a cent. That
	difference is absorbed into the largest company currency row, or booked to ``rounding_account``
	(e.g. the company's Exchange Gain / Loss account) when every row is in the ledger currency.

	Each returned dict carries an extra ``company_amount`` key (signed, positive = debit) that is
	not a Journal Entry field and must be popped by the caller.
	"""
	if _round(sum(r.amount for r in rows)):
		raise UnbalancedRows(f"Ledger rows do not balance: {rows}")

	result: list[dict] = []
	for row in rows:
		account_currency = account_currency_of(row.account) or company_currency
		if account_currency == ledger_currency:
			amount_ac, rate = _round(row.amount), exchange_rate
		elif account_currency == company_currency:
			amount_ac, rate = _round(row.amount * exchange_rate), 1.0
		else:
			raise CurrencyMismatch(
				f"Account {row.account} is held in {account_currency}, but Etsy amounts are in {ledger_currency}."
			)
		result.append(
			{
				"account": row.account,
				"account_currency": account_currency,
				"exchange_rate": rate,
				"debit_in_account_currency": amount_ac if amount_ac > 0 else 0,
				"credit_in_account_currency": -amount_ac if amount_ac < 0 else 0,
				"user_remark": row.remark,
				"company_amount": _round(amount_ac * rate),
			}
		)

	difference = _round(sum(r["company_amount"] for r in result))
	if difference:
		company_rows = [r for r in result if r["account_currency"] == company_currency]
		if company_rows:
			target = max(company_rows, key=lambda r: abs(r["company_amount"]))
			signed = target["debit_in_account_currency"] - target["credit_in_account_currency"] - difference
			target["debit_in_account_currency"] = signed if signed > 0 else 0
			target["credit_in_account_currency"] = -signed if signed < 0 else 0
			target["company_amount"] = _round(signed)
		elif rounding_account:
			result.append(
				{
					"account": rounding_account,
					"account_currency": company_currency,
					"exchange_rate": 1.0,
					"debit_in_account_currency": -difference if difference < 0 else 0,
					"credit_in_account_currency": difference if difference > 0 else 0,
					"user_remark": "Exchange rate rounding difference",
					"company_amount": _round(-difference),
				}
			)
		else:
			raise UnbalancedRows(
				f"Rounding difference of {difference} {company_currency} cannot be absorbed - "
				"set an Exchange Gain / Loss account on the company."
			)

	return result


### Fees booked per payout

# How the fees reach the books when a shop books them per payout (Etsy Shop > Fee Booking):
# every payout, card bill payment and month end closes a "window" of the ledger, and the fees
# inside that window are booked together. See plan_fee_settlements.
SETTLEMENT_PAYOUT = "payout"
SETTLEMENT_BILL_PAYMENT = "bill_payment"
SETTLEMENT_MONTH_END = "month_end"

# ledger types of buyer payments landing on the Etsy balance; used for the remark only
SALES_LEDGER_TYPES = ("payment_gross", "payment", "sale", "sales")

# shown in remarks so the reader knows what the marketing bucket holds
CATEGORY_DISPLAY_LABELS = {CATEGORY_MARKETING: "Marketing (Etsy Ads / Offsite Ads)"}


class TimedLedgerLike(LedgerLike, Protocol):
	"""A ledger entry with the time fields the settlement planner needs."""

	created_timestamp: datetime
	sequence_number: int


def to_naive(value: datetime | date | str) -> datetime:
	"""
	A naive datetime without microseconds, for values already on the site clock (Frappe stores
	Datetime fields naive in the System Settings time zone). For ledger timestamps use ``local_time``.
	An aware value is converted to the process local time.
	"""
	if isinstance(value, str):
		value = datetime.fromisoformat(value)
	if not isinstance(value, datetime):
		value = datetime.combine(value, time.min)
	if value.tzinfo is not None:
		value = value.astimezone().replace(tzinfo=None)
	return value.replace(microsecond=0)


def local_time(value: datetime | date | str, tz: tzinfo | None = None) -> datetime:
	"""
	A ledger timestamp as a naive datetime on the clock of ``tz`` (the site's System Settings time
	zone), so dates and month boundaries match the books.

	``LedgerEntry`` builds ``created_timestamp`` with ``datetime.fromtimestamp``, i.e. naive in the
	time zone of the server process, which in the Frappe container is UTC and not the site time zone.
	A naive value is therefore read as process local time, an aware value is converted as is. Without
	``tz`` the value is only made naive (see ``to_naive``).
	"""
	if tz is None:
		return to_naive(value)
	if isinstance(value, str):
		value = datetime.fromisoformat(value)
	if not isinstance(value, datetime):
		value = datetime.combine(value, time.min)
	if value.tzinfo is None:
		value = value.astimezone()  # naive = process local time
	return value.astimezone(tz).replace(tzinfo=None, microsecond=0)


def month_end(year: int, month: int) -> datetime:
	"""The last second of a month (ledger timestamps are whole seconds)."""
	first_of_next = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
	return datetime.combine(first_of_next, time.min) - timedelta(seconds=1)


def ledger_request_bounds(from_date: date, to_date: date, tz: tzinfo) -> tuple[int, int]:
	"""
	Epoch seconds of 00:00:00 on ``from_date`` and 23:59:59 on ``to_date`` on the clock of ``tz``
	(the site time zone), for ``min_created`` / ``max_created`` of a ledger request. ``tz`` must be a
	``zoneinfo.ZoneInfo`` (or any tzinfo that works with ``replace``, which pytz zones do not).
	"""
	start = datetime.combine(from_date, time.min).replace(tzinfo=tz)
	end = datetime.combine(to_date, time(23, 59, 59)).replace(tzinfo=tz)
	return int(start.timestamp()), int(end.timestamp())


def fee_coverage_start(
	fee_window_ends: list[datetime | str | None],
	monthly_fee_periods: list[str | None],
	booking_from: date | str | None,
) -> datetime | None:
	"""
	The end of the part of the ledger whose fees are already booked (inclusive): the per payout path
	books only entries created strictly after it. It is the latest of

	- the end of every fee window already booked per payout (Journal Entry ``etsy_fee_to``),
	- the last second of every month that has a monthly fee Journal Entry (``etsy_fee_period``), so
	  a month booked monthly is never booked again per payout,
	- one second before the first day of per payout booking (``fee_booking_from``).

	Returns ``None`` when none of them is known.
	"""
	candidates = [to_naive(value) for value in fee_window_ends if value]
	for period in monthly_fee_periods:
		if period:
			year, month = (int(part) for part in str(period).split("-")[:2])
			candidates.append(month_end(year, month))
	if booking_from:
		start = date.fromisoformat(booking_from) if isinstance(booking_from, str) else booking_from
		if isinstance(start, datetime):
			start = start.date()
		candidates.append(datetime.combine(start, time.min) - timedelta(seconds=1))
	return max(candidates) if candidates else None


@dataclass
class FeeSettlement:
	"""
	One booking of the per payout path: the fees of the ledger window ``(window_from, window_to]``.

	``kind`` is ``"payout"`` (``settlement`` is the payout entry), ``"bill_payment"`` (the card charge
	that settled a negative balance) or ``"month_end"`` (no settlement entry: the fees of a month
	that ended before the next payout).
	"""

	kind: str
	settlement: TimedLedgerLike | None
	fees: list[TimedLedgerLike]
	window_from: datetime  # exclusive
	window_to: datetime  # inclusive
	entries: list[TimedLedgerLike] = field(default_factory=list)  # every entry in the window

	@property
	def buckets(self) -> list[FeeBucket]:
		return aggregate_fees(self.fees)

	@property
	def fee_total(self) -> float:
		"""Net fees in ledger currency units (negative = charges)."""
		return round(sum(bucket.total for bucket in self.buckets), 2)


def is_sale(entry: LedgerLike | LedgerEntry) -> bool:
	"""A buyer payment landing on the Etsy balance (``PAYMENT_GROSS``); for remarks only."""
	ledger_type = _normalise(entry.ledger_type)
	return bool(entry.amount) and entry.amount > 0 and ledger_type in SALES_LEDGER_TYPES


def plan_fee_settlements(
	entries: list[TimedLedgerLike], covered_to: datetime, now: datetime, tz: tzinfo | None = None
) -> list[FeeSettlement]:
	"""
	Split the ledger after ``covered_to`` into the fee bookings of the per payout path, oldest first.

	Entries are walked in ledger order (time, then ``sequence_number``). Fee entries are collected
	until a settlement closes the window:

	- a payout: always emitted, even without fees, because the payout itself must be booked;
	- a card bill payment: emitted only when fees were collected;
	- a month end: fees are never booked into a later month than they happened in, so the fees of a
	  month are emitted on their own before the first entry of a later month, and at the end of the
	  walk once their month is over (month end before ``now``). Fees of the running month stay
	  pending and are not emitted.

	A settlement closes its window at the end of its own second: entries with the same timestamp
	as the settlement but a higher sequence number belong to it. Otherwise such an entry would sit
	at ``window_to`` (= the next ``covered_to``) and be skipped on the next run.

	``covered_to`` and ``now`` are naive datetimes in the site time zone (as Frappe stores them); the
	entries' timestamps are converted to ``tz`` with ``local_time`` before any comparison, so the
	month end cut-off follows the site's calendar.

	Invariant: the windows are contiguous, start at ``covered_to`` and each fee entry after
	``covered_to`` is in exactly one emitted window or still pending (after the last window_to).
	"""
	covered_to, now = to_naive(covered_to), to_naive(now)

	seen: set = set()
	todo = []
	for entry in entries:
		if entry.entry_id in seen or local_time(entry.created_timestamp, tz) <= covered_to:
			continue
		seen.add(entry.entry_id)
		todo.append(entry)
	todo.sort(
		key=lambda e: (local_time(e.created_timestamp, tz), getattr(e, "sequence_number", 0) or 0, e.entry_id)
	)

	plan: list[FeeSettlement] = []
	window_from = covered_to
	fees: list = []
	window: list = []
	fee_month: tuple[int, int] | None = None
	pending: tuple[str, TimedLedgerLike, datetime] | None = None  # settlement waiting for its second to end

	def close(kind: str, settlement, window_to: datetime):
		nonlocal window_from, fees, window, fee_month
		plan.append(FeeSettlement(kind, settlement, fees, window_from, window_to, window))
		window_from, fees, window, fee_month = window_to, [], [], None

	def close_pending():
		nonlocal pending
		kind, settlement, at = pending
		pending = None
		if kind == SETTLEMENT_PAYOUT or fees:
			close(kind, settlement, at)
		# a bill payment without fees closes nothing: its entry stays in the window as information

	for entry in todo:
		at = local_time(entry.created_timestamp, tz)
		if pending and at > pending[2]:
			close_pending()
		if fees and (at.year, at.month) > fee_month:
			close(SETTLEMENT_MONTH_END, None, month_end(*fee_month))

		window.append(entry)
		kind = (
			SETTLEMENT_PAYOUT
			if is_payout(entry)
			else SETTLEMENT_BILL_PAYMENT
			if is_bill_payment(entry)
			else None
		)
		if kind:
			if pending:  # two settlements in the same second: the earlier one takes what came before
				close_pending()
			pending = (kind, entry, at)
		elif classify_ledger_entry(entry) is not None:
			fees.append(entry)
			fee_month = fee_month or (at.year, at.month)

	if pending:
		close_pending()
	if fees and month_end(*fee_month) < now:
		close(SETTLEMENT_MONTH_END, None, month_end(*fee_month))

	return plan


def bucket_display_label(bucket: FeeBucket) -> str:
	category = CATEGORY_DISPLAY_LABELS.get(bucket.classification.category, bucket.classification.category)
	return f"Tax on {category}" if bucket.classification.is_tax else category


@dataclass(frozen=True)
class WindowSummary:
	sales: float  # buyer payments in the window, information only (booked by the Sales Invoices)
	buckets: list[FeeBucket]
	fee_total: float  # negative = charges


def summarise_window(entries: list[LedgerLike] | list[LedgerEntry]) -> WindowSummary:
	"""Fees by bucket and the sales total of a ledger window, for the Journal Entry remark."""
	buckets = aggregate_fees(entries)
	return WindowSummary(
		sales=round(sum(ledger_amount(e) for e in entries if is_sale(e)), 2),
		buckets=buckets,
		fee_total=round(sum(bucket.total for bucket in buckets), 2),
	)


def count_by_ledger_type(entries: list[LedgerLike] | list[LedgerEntry]) -> dict[str, int]:
	"""How many ledger entries of each type, for diagnostics (no amounts)."""
	counts: dict[str, int] = {}
	for entry in entries:
		key = _normalise(entry.ledger_type) or "(none)"
		counts[key] = counts.get(key, 0) + 1
	return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def format_settlement_remark(settlement: FeeSettlement, currency: str, heading: str) -> str:
	"""User remark of a per payout Journal Entry: payout, sales (info), each fee bucket, the window."""
	summary = summarise_window(settlement.entries)
	lines = [heading]
	if settlement.kind == SETTLEMENT_PAYOUT and settlement.settlement is not None:
		lines.append(f"Payout: {abs(ledger_amount(settlement.settlement)):.2f} {currency}")
	elif settlement.kind == SETTLEMENT_BILL_PAYMENT and settlement.settlement is not None:
		lines.append(f"Billed to card: {abs(ledger_amount(settlement.settlement)):.2f} {currency}")
	lines.append(f"Sales in this period (information only): {summary.sales:.2f} {currency}")
	lines.extend(
		f"{bucket_display_label(bucket)}: {bucket.total:.2f} {currency}" for bucket in summary.buckets
	)
	lines.append(f"Total fees: {summary.fee_total:.2f} {currency}")
	lines.append(f"Ledger entries after {settlement.window_from} up to {settlement.window_to}")
	return "\n".join(lines)
