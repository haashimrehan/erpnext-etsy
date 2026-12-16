import frappe

from etsy.etsy.doctype.etsy_settings.etsy_settings import fee_job_cron


def execute():
	"""Move the existing monthly fee job to FEES_JOB_HOUR (05:00), away from the 03:00 deploys.

	The cron string is only written when Etsy Settings is saved, so existing sites keep the old hour
	until this runs.
	"""
	job = frappe.db.get_single_value("Etsy Settings", "fee_scheduler_link")
	if not (job and frappe.db.exists("Scheduled Job Type", job)):
		return
	fee_day = frappe.db.get_single_value("Etsy Settings", "fee_journal_day") or 0
	frappe.db.set_value(
		"Scheduled Job Type", job, "cron_format", fee_job_cron(min(max(0, fee_day), 28)), update_modified=False
	)
