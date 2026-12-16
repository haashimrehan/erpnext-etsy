"""
Unit tests for the per payout fee planning in ``etsy/fees.py``.

They need no Frappe site: run them from the repository root with
``python -m unittest etsy.tests.test_fee_settlements`` (or ``python -m pytest etsy/tests``).
"""

import unittest
from datetime import date, datetime, time, timedelta, timezone
from itertools import count
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from etsy.fees import (
	CATEGORY_FEES,
	CATEGORY_MARKETING,
	SETTLEMENT_BILL_PAYMENT,
	SETTLEMENT_MONTH_END,
	SETTLEMENT_PAYOUT,
	aggregate_fees,
	classify_ledger_entry,
	count_by_ledger_type,
	fee_coverage_start,
	format_settlement_remark,
	is_bill_payment,
	ledger_request_bounds,
	local_time,
	month_end,
	plan_fee_settlements,
	return_posting_timestamp,
	summarise_window,
)

TORONTO = ZoneInfo("America/Toronto")
_ids = count(1)


def entry(at, amount, ledger_type, description=None, seq=None, entry_id=None, currency="USD"):
	"""Stand-in for an Etsy LedgerEntry (cents, negative = charge)."""
	entry_id = entry_id or next(_ids)
	return SimpleNamespace(
		entry_id=entry_id,
		sequence_number=entry_id if seq is None else seq,
		amount=amount,
		currency=currency,
		description=description or ledger_type,
		ledger_type=ledger_type,
		reference_type=None,
		created_timestamp=at,
	)


def fee(at, amount=-100, ledger_type="transaction", **kw):
	return entry(at, amount, ledger_type, **kw)


def payout(at, amount=-5000, **kw):
	return entry(at, amount, "DISBURSE2", **kw)


def bill(at, amount=1829, **kw):
	return entry(at, amount, "billing_payment", **kw)


def sale(at, amount=2500, **kw):
	return entry(at, amount, "PAYMENT_GROSS", **kw)


D = datetime
START = D(2026, 11, 30, 23, 59, 59)  # fees booked up to the end of November
NOW = D(2026, 12, 16, 12, 0, 0)


class TestPlanFeeSettlements(unittest.TestCase):
	def kinds(self, plan):
		return [s.kind for s in plan]

	def test_fees_between_two_payouts_go_to_the_second(self):
		first = payout(D(2026, 12, 3, 10))
		a, b = fee(D(2026, 12, 4, 9)), fee(D(2026, 12, 6, 9), ledger_type="listing")
		second = payout(D(2026, 12, 10, 10))
		plan = plan_fee_settlements([second, b, first, a], START, NOW)

		self.assertEqual(self.kinds(plan), [SETTLEMENT_PAYOUT, SETTLEMENT_PAYOUT])
		self.assertIs(plan[0].settlement, first)
		self.assertEqual(plan[0].fees, [])
		self.assertIs(plan[1].settlement, second)
		self.assertEqual(plan[1].fees, [a, b])
		self.assertEqual(plan[1].window_from, first.created_timestamp)
		self.assertEqual(plan[1].window_to, second.created_timestamp)

	def test_entries_up_to_covered_to_are_excluded(self):
		before = fee(D(2026, 11, 30, 23, 59, 59))
		earlier_payout = payout(D(2026, 11, 20))
		after = fee(D(2026, 12, 1, 0, 0, 0))
		p = payout(D(2026, 12, 7))
		plan = plan_fee_settlements([before, earlier_payout, after, p], START, NOW)

		self.assertEqual(len(plan), 1)
		self.assertEqual(plan[0].fees, [after])
		self.assertEqual(plan[0].window_from, START)

	def test_month_boundary_closes_the_earlier_month(self):
		nov = fee(D(2026, 11, 20))
		dec = fee(D(2026, 12, 2))
		p = payout(D(2026, 12, 5))
		plan = plan_fee_settlements([nov, dec, p], D(2026, 11, 1), NOW)

		self.assertEqual(self.kinds(plan), [SETTLEMENT_MONTH_END, SETTLEMENT_PAYOUT])
		self.assertIsNone(plan[0].settlement)
		self.assertEqual(plan[0].fees, [nov])
		self.assertEqual(plan[0].window_to, D(2026, 11, 30, 23, 59, 59))
		self.assertEqual(plan[1].fees, [dec])
		self.assertEqual(plan[1].window_from, D(2026, 11, 30, 23, 59, 59))

	def test_payout_on_the_first_takes_no_fees_of_the_previous_month(self):
		nov = fee(D(2026, 11, 28))
		p = payout(D(2026, 12, 1, 8))
		plan = plan_fee_settlements([nov, p], D(2026, 11, 1), NOW)
		self.assertEqual(self.kinds(plan), [SETTLEMENT_MONTH_END, SETTLEMENT_PAYOUT])
		self.assertEqual(plan[1].fees, [])

	def test_running_month_fees_stay_pending(self):
		p = payout(D(2026, 12, 10))
		late = fee(D(2026, 12, 12))
		plan = plan_fee_settlements([p, late], START, NOW)
		self.assertEqual(self.kinds(plan), [SETTLEMENT_PAYOUT])
		self.assertNotIn(late, plan[0].fees)

	def test_finished_month_fees_are_closed_at_the_end(self):
		p = payout(D(2026, 12, 10))
		late = fee(D(2026, 12, 12))
		plan = plan_fee_settlements([p, late], START, D(2027, 1, 2))
		self.assertEqual(self.kinds(plan), [SETTLEMENT_PAYOUT, SETTLEMENT_MONTH_END])
		self.assertEqual(plan[1].fees, [late])
		self.assertEqual(plan[1].window_to, D(2026, 12, 31, 23, 59, 59))

	def test_bill_payment_closes_a_window(self):
		a = fee(D(2026, 12, 1, 5), ledger_type="prolist")
		b = bill(D(2026, 12, 2, 9))
		c = fee(D(2026, 12, 4))
		p = payout(D(2026, 12, 7))
		plan = plan_fee_settlements([a, b, c, p], START, NOW)

		self.assertEqual(self.kinds(plan), [SETTLEMENT_BILL_PAYMENT, SETTLEMENT_PAYOUT])
		self.assertIs(plan[0].settlement, b)
		self.assertEqual(plan[0].fees, [a])
		self.assertEqual(plan[1].fees, [c])
		self.assertEqual(plan[1].window_from, b.created_timestamp)

	def test_bill_payment_without_fees_emits_nothing(self):
		b = bill(D(2026, 12, 2))
		p = payout(D(2026, 12, 7))
		plan = plan_fee_settlements([b, p], START, NOW)
		self.assertEqual(self.kinds(plan), [SETTLEMENT_PAYOUT])
		self.assertIn(b, plan[0].entries)  # still in the payout's window, as information

	def test_zero_fee_payout_is_emitted(self):
		p = payout(D(2026, 12, 7))
		plan = plan_fee_settlements([sale(D(2026, 12, 6)), p], START, NOW)
		self.assertEqual(len(plan), 1)
		self.assertEqual(plan[0].fees, [])
		self.assertEqual(plan[0].fee_total, 0)

	def test_sequence_number_orders_equal_timestamps(self):
		at = D(2026, 12, 7, 10)
		f = fee(D(2026, 12, 7, 10), seq=1)
		first = payout(at, seq=2)
		second = payout(at, seq=3)
		plan = plan_fee_settlements([second, first, f], START, NOW)
		self.assertEqual([s.settlement for s in plan], [first, second])
		self.assertEqual(plan[0].fees, [f])
		self.assertEqual(plan[1].fees, [])

	def test_same_second_entries_after_a_payout_belong_to_it(self):
		# otherwise the fee would sit at window_to (= the next covered_to) and be skipped later
		at = D(2026, 12, 7, 10)
		p = payout(at, seq=1)
		f = fee(at, seq=2)
		plan = plan_fee_settlements([p, f], START, NOW)
		self.assertEqual(plan[0].fees, [f])

	def test_marketing_bucket(self):
		ads = fee(D(2026, 12, 3), -2605, "prolist")
		offsite = fee(D(2026, 12, 4), -846, "offsite_ads_fee")
		tx = fee(D(2026, 12, 4), -723, "transaction")
		p = payout(D(2026, 12, 7))
		(settlement,) = plan_fee_settlements([ads, offsite, tx, p], START, NOW)
		buckets = {(b.classification.category, b.classification.is_tax): b.total for b in settlement.buckets}
		self.assertAlmostEqual(buckets[(CATEGORY_MARKETING, False)], -34.51)
		self.assertAlmostEqual(buckets[(CATEGORY_FEES, False)], -7.23)

	def test_duplicate_entries_are_counted_once(self):
		f = fee(D(2026, 12, 3))
		p = payout(D(2026, 12, 7))
		(settlement,) = plan_fee_settlements([f, f, p], START, NOW)
		self.assertEqual(settlement.fees, [f])

	def test_windows_are_contiguous_and_every_fee_is_booked_once(self):
		entries = [
			fee(D(2026, 10, 30)),
			payout(D(2026, 11, 2)),
			fee(D(2026, 11, 3)),
			bill(D(2026, 11, 15)),
			fee(D(2026, 11, 29)),
			fee(D(2026, 12, 2)),
			payout(D(2026, 12, 7)),
			fee(D(2026, 12, 9)),  # pending
		]
		plan = plan_fee_settlements(entries, D(2026, 10, 1), NOW)
		self.assertEqual(plan[0].window_from, D(2026, 10, 1))
		for earlier, later in zip(plan, plan[1:], strict=False):
			self.assertEqual(earlier.window_to, later.window_from)
		booked = [e for s in plan for e in s.fees]
		self.assertEqual(len(booked), len({id(e) for e in booked}))
		self.assertEqual(len(booked), 4)
		for s in plan:
			for e in s.fees:
				self.assertTrue(s.window_from < e.created_timestamp <= s.window_to)

	def test_december_catch_up(self):
		"""The owner's switch-over: November booked monthly, per payout from 2026-12-01."""
		covered_to = fee_coverage_start([], ["2026-10", "2026-11"], date(2026, 12, 1))
		entries = [
			fee(D(2026, 12, 1, 6), ledger_type="prolist"),
			bill(D(2026, 12, 2, 9)),
			fee(D(2026, 12, 3)),
			payout(D(2026, 12, 7, 10)),
			fee(D(2026, 12, 8)),
			payout(D(2026, 12, 10, 10)),
			fee(D(2026, 12, 12)),
		]
		plan = plan_fee_settlements(entries, covered_to, NOW)
		self.assertEqual(
			self.kinds(plan), [SETTLEMENT_BILL_PAYMENT, SETTLEMENT_PAYOUT, SETTLEMENT_PAYOUT]
		)
		self.assertEqual([len(s.fees) for s in plan], [1, 1, 1])


class TestTimeZones(unittest.TestCase):
	def test_evening_in_toronto_stays_in_november(self):
		# Nov 30 21:00 in Toronto is Dec 1 02:00 UTC
		utc = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
		self.assertEqual(local_time(utc, TORONTO), D(2026, 11, 30, 21, 0))
		# LedgerEntry gives a naive datetime in the process time zone (datetime.fromtimestamp)
		naive = datetime.fromtimestamp(utc.timestamp())
		self.assertEqual(local_time(naive, TORONTO), D(2026, 11, 30, 21, 0))

	def test_planner_uses_the_site_calendar(self):
		nov_evening = fee(datetime.fromtimestamp(datetime(2026, 12, 1, 2, tzinfo=timezone.utc).timestamp()))
		p = payout(datetime(2026, 12, 5, 15, tzinfo=timezone.utc))
		plan = plan_fee_settlements([nov_evening, p], D(2026, 11, 1), NOW, tz=TORONTO)
		self.assertEqual([s.kind for s in plan], [SETTLEMENT_MONTH_END, SETTLEMENT_PAYOUT])
		self.assertEqual(plan[0].fees, [nov_evening])
		self.assertEqual(plan[0].window_to, D(2026, 11, 30, 23, 59, 59))

		# the same entry is December on a UTC clock
		utc_plan = plan_fee_settlements([nov_evening, p], D(2026, 11, 1), NOW, tz=timezone.utc)
		self.assertEqual([s.kind for s in utc_plan], [SETTLEMENT_PAYOUT])

	def test_request_bounds_are_site_midnight(self):
		low, high = ledger_request_bounds(date(2026, 11, 1), date(2026, 11, 30), TORONTO)
		self.assertEqual(datetime.fromtimestamp(low, timezone.utc), datetime(2026, 11, 1, 4, tzinfo=timezone.utc))
		self.assertEqual(
			datetime.fromtimestamp(high, timezone.utc), datetime(2026, 12, 1, 4, 59, 59, tzinfo=timezone.utc)
		)


class TestFeeCoverageStart(unittest.TestCase):
	def test_booking_from_alone(self):
		self.assertEqual(fee_coverage_start([], [], date(2026, 12, 1)), D(2026, 11, 30, 23, 59, 59))
		self.assertEqual(fee_coverage_start([], [], "2026-12-01"), D(2026, 11, 30, 23, 59, 59))

	def test_monthly_fee_journal_entry_is_never_rebooked(self):
		# a monthly JE for December exists although per payout starts in November
		self.assertEqual(
			fee_coverage_start([D(2026, 11, 20, 8)], ["2026-12"], date(2026, 11, 1)),
			D(2026, 12, 31, 23, 59, 59),
		)

	def test_latest_window_end_wins(self):
		self.assertEqual(
			fee_coverage_start(["2026-12-10 10:00:00", D(2026, 12, 7)], ["2026-11"], date(2026, 12, 1)),
			D(2026, 12, 10, 10),
		)

	def test_nothing_known(self):
		self.assertIsNone(fee_coverage_start([None], [None, ""], None))

	def test_month_end(self):
		self.assertEqual(month_end(2026, 12), D(2026, 12, 31, 23, 59, 59))
		self.assertEqual(month_end(2028, 2), D(2028, 2, 29, 23, 59, 59))


class TestRemarks(unittest.TestCase):
	def test_summary_and_remark(self):
		entries = [
			sale(D(2026, 12, 3), 2500),
			sale(D(2026, 12, 4), 1000),
			entry(D(2026, 12, 4), 100, "sales_tax"),
			fee(D(2026, 12, 4), -846, "offsite_ads_fee"),
			fee(D(2026, 12, 4), -50, "vat_seller_services"),
			payout(D(2026, 12, 7), -3000),
		]
		summary = summarise_window(entries)
		self.assertAlmostEqual(summary.sales, 35.0)
		self.assertAlmostEqual(summary.fee_total, -8.96)

		(settlement,) = plan_fee_settlements(entries, START, NOW)
		remark = format_settlement_remark(settlement, "USD", "Etsy payout 2026-12-07 - Shop")
		self.assertIn("Payout: 30.00 USD", remark)
		self.assertIn("Sales in this period (information only): 35.00 USD", remark)
		self.assertIn("Marketing (Etsy Ads / Offsite Ads): -8.46 USD", remark)
		self.assertIn("Tax on Fees: -0.50 USD", remark)

	def test_count_by_ledger_type(self):
		counts = count_by_ledger_type([sale(NOW), sale(NOW), fee(NOW, ledger_type="prolist")])
		self.assertEqual(counts, {"payment_gross": 2, "prolist": 1})


class TestRecoup(unittest.TestCase):
	"""Etsy's live token for a card charge that funds a refund or a negative balance is RECOUP."""

	def test_recoup_is_not_a_fee(self):
		for ledger_type in ("RECOUP", "recoup", "recoupment"):
			self.assertIsNone(classify_ledger_entry(entry(NOW, 2571, ledger_type)), ledger_type)

	def test_recoup_is_a_bill_payment(self):
		self.assertTrue(is_bill_payment(entry(NOW, 2571, "RECOUP")))
		self.assertTrue(is_bill_payment(entry(NOW, 1162, "recoup", description="Recoup")))
		self.assertFalse(is_bill_payment(entry(NOW, -2571, "RECOUP")))  # money out is not a card charge

	def test_aggregate_excludes_recoup(self):
		buckets = aggregate_fees([entry(NOW, 2571, "RECOUP"), fee(NOW, -100)])
		self.assertEqual(len(buckets), 1)
		self.assertAlmostEqual(buckets[0].total, -1.0)

	def test_recoup_closes_a_fee_window(self):
		f = fee(D(2026, 12, 1, 5))
		r = entry(D(2026, 12, 2, 9), 1829, "RECOUP")
		(settlement,) = plan_fee_settlements([f, r], START, NOW)
		self.assertEqual(settlement.kind, SETTLEMENT_BILL_PAYMENT)
		self.assertEqual(settlement.fees, [f])


class TestReturnPostingTimestamp(unittest.TestCase):
	def test_refund_after_the_invoice_keeps_its_time(self):
		self.assertEqual(
			return_posting_timestamp(D(2026, 11, 29, 9, 15), date(2026, 11, 28), "20:32:15"),
			(date(2026, 11, 29), time(9, 15)),
		)

	def test_same_day_before_the_invoice_time(self):
		# the case that failed: "Posting timestamp must be after 2026-11-28 20:32:15"
		self.assertEqual(
			return_posting_timestamp(D(2026, 11, 28, 10, 0), date(2026, 11, 28), timedelta(hours=20, minutes=32, seconds=15)),
			(date(2026, 11, 28), time(20, 32, 16)),
		)

	def test_refund_dated_before_the_invoice(self):
		self.assertEqual(
			return_posting_timestamp(D(2026, 11, 27, 23, 0), "2026-11-28", "20:32:15.123456"),
			(date(2026, 11, 28), time(20, 32, 16)),
		)

	def test_never_passes_midnight(self):
		self.assertEqual(
			return_posting_timestamp(D(2026, 11, 28, 1), date(2026, 11, 28), time(23, 59, 59)),
			(date(2026, 11, 28), time(23, 59, 59)),
		)


if __name__ == "__main__":
	unittest.main()
