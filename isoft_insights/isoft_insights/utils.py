# Copyright (c) 2026, Isoft and contributors
# For license information, please see license.txt
#
# Backend for the Isoft Insights sales analytics app.
# All UI-facing endpoints are whitelisted and guarded by _assert_access().

import ast
import html
import re

import frappe
from frappe import _
from frappe.utils import (
	add_days,
	add_months,
	cint,
	flt,
	get_first_day,
	get_last_day,
	getdate,
	today,
)


SETTINGS_DOCTYPE = "Isoft Insights Settings"
ANGOLA_PL_DOCTYPE = "Isoft Angola Income Statement Settings"
ANGOLA_PL_TITLE = "Demonstração de Resultados"

# Used when "Allowed Roles" is left empty.
DEFAULT_ACCESS_ROLE = "Isoft Insights User"

# Newline, comma, semicolon, pipe, <br> in any spelling, or a block-level tag
# boundary (<p>, </div>, <li> ...) -- one or more of them in a row.
_ACCESS_SEPARATORS = re.compile(
	r"(?:<\s*/?\s*(?:br|p|div|li|ul|ol|tr|td|span)\s*/?\s*>|[\r\n,;|])+",
	re.IGNORECASE,
)
_HTML_TAG = re.compile(r"<[^>]*>")


def normalize_access_list(value):
	"""Split a stored access list into clean entries.

	The access fields are Small Text but are edited both from the desk form and
	from the Insights settings tab, so the stored value can end up holding HTML
	line breaks instead of real newlines. A literal ``<br>`` used to be read as
	part of the role name, which made the role check match nobody.

	Accepts a list/tuple or a string separated by newlines, ``<br>`` in any
	form, commas, semicolons or pipes. Returns de-duplicated, non-empty entries
	in the order they were written.
	"""
	if isinstance(value, (list, tuple)):
		text = "\n".join(str(v) for v in value)
	else:
		text = str(value or "")

	# Entities first, so "&lt;br&gt;" and "&nbsp;" are seen as markup / space.
	text = html.unescape(text)

	out = []
	seen = set()
	for item in _ACCESS_SEPARATORS.split(text):
		item = _HTML_TAG.sub(" ", item).replace("\xa0", " ").strip()
		if not item or item in seen:
			continue
		seen.add(item)
		out.append(item)
	return out


# --------------------------------------------------------------------------- #
# Settings & access control
# --------------------------------------------------------------------------- #
@frappe.whitelist()
def get_insights_settings():
	"""Return the Isoft Insights settings as a plain dict for the front-end."""
	s = frappe.get_single(SETTINGS_DOCTYPE)

	default_company = s.default_company or frappe.defaults.get_user_default("Company")
	currency = s.default_currency or _company_currency(default_company)

	return {
		"default_company": default_company,
		"default_currency": currency,
		"default_period": s.default_period or "This Year",
		"top_n": cint(s.top_n) or 10,
		"hide_price_currency": cint(getattr(s, "hide_price_currency", 0)),
		"access_mode": s.access_mode or "By Role",
		"allowed_roles": normalize_access_list(s.allowed_roles) or [DEFAULT_ACCESS_ROLE],
		"allowed_users": normalize_access_list(s.allowed_users),
		"can_access": 1 if _has_access() else 0,
		"can_manage": 1 if ("System Manager" in frappe.get_roles()) else 0,
	}


def _has_access():
	"""True if the current user may use Isoft Insights (mirrors the settings)."""
	user = frappe.session.user
	# Administrator is always allowed as a safety hatch; every other user
	# (including System Manager) must be granted access explicitly.
	if user == "Administrator":
		return True

	roles = set(frappe.get_roles(user))

	s = frappe.get_single(SETTINGS_DOCTYPE)
	mode = (s.access_mode or "By Role").strip().lower()

	if mode == "by user":
		return user in normalize_access_list(s.allowed_users)

	allowed_roles = normalize_access_list(s.allowed_roles) or [DEFAULT_ACCESS_ROLE]
	return bool(roles.intersection(allowed_roles))


@frappe.whitelist()
def can_access_insights():
	"""Lightweight check used by the navbar icon and page guard."""
	return 1 if _has_access() else 0


def _assert_access():
	if not _has_access():
		frappe.throw(_("You are not permitted to access Isoft Insights."), frappe.PermissionError)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _company_currency(company):
	if company:
		cur = frappe.db.get_value("Company", company, "default_currency")
		if cur:
			return cur
	return frappe.db.get_default("currency") or "USD"


def _variation(cur, prev, polarity="good_up"):
	"""Year-over-year change: (amount, pct, status).

	status is 'good' | 'bad' | 'flat' from the viewer's perspective. For revenue /
	result / asset lines (good_up) an increase is good; for cost / tax / liability
	lines (good_down) a decrease is good.
	"""
	if cur is None or prev is None:
		return None, None, None
	diff = flt(cur) - flt(prev)
	pct = (diff / abs(flt(prev)) * 100.0) if flt(prev) else None
	if abs(diff) < 0.005:
		status = "flat"
	elif polarity == "good_down":
		status = "good" if diff < 0 else "bad"
	else:
		status = "good" if diff > 0 else "bad"
	return diff, pct, status


def _resolve_period(period=None, from_date=None, to_date=None):
	"""Return (from_date, to_date) as date objects.

	If explicit from_date/to_date are given they win; otherwise derive the range
	from a named period. 'All Time' returns (None, today).
	"""
	if from_date and to_date:
		return getdate(from_date), getdate(to_date)

	period = period or "This Year"
	t = getdate(today())

	if period == "This Month":
		return get_first_day(t), get_last_day(t)
	if period == "This Quarter":
		quarter = (t.month - 1) // 3
		start_month = quarter * 3 + 1
		start = t.replace(month=start_month, day=1)
		return start, get_last_day(add_months(start, 2))
	if period == "This Year":
		return t.replace(month=1, day=1), t.replace(month=12, day=31)
	if period == "Last 12 Months":
		start = add_months(get_first_day(t), -11)
		return start, get_last_day(t)
	if period == "All Time":
		return None, t

	# Fallback: this year
	return t.replace(month=1, day=1), t.replace(month=12, day=31)


def _date_conditions(from_date, to_date, alias="si"):
	"""Build a parameterised posting_date condition + params dict."""
	conditions = ["{0}.docstatus = 1".format(alias)]
	params = {}
	if from_date:
		conditions.append("{0}.posting_date >= %(from_date)s".format(alias))
		params["from_date"] = getdate(from_date)
	if to_date:
		conditions.append("{0}.posting_date <= %(to_date)s".format(alias))
		params["to_date"] = getdate(to_date)
	return conditions, params


def _maybe_company(conditions, params, company, alias="si"):
	if company:
		conditions.append("{0}.company = %(company)s".format(alias))
		params["company"] = company
	return conditions, params


# --------------------------------------------------------------------------- #
# Analytics endpoints
# --------------------------------------------------------------------------- #
@frappe.whitelist()
def get_sales_overview(period=None, from_date=None, to_date=None, company=None):
	"""KPI cards + a sales-over-time trend series."""
	_assert_access()
	from_date, to_date = _resolve_period(period, from_date, to_date)
	currency = _company_currency(company)

	conditions, params = _date_conditions(from_date, to_date)
	conditions, params = _maybe_company(conditions, params, company)
	where = " AND ".join(conditions)

	totals = frappe.db.sql(
		"""
		SELECT
			COALESCE(SUM(si.base_grand_total), 0) AS total_sales,
			COUNT(si.name)                        AS invoice_count,
			COUNT(DISTINCT si.customer)           AS customer_count
		FROM `tabSales Invoice` si
		WHERE {where}
		""".format(where=where),
		params,
		as_dict=True,
	)[0]

	total_sales = flt(totals.total_sales)
	invoice_count = cint(totals.invoice_count)
	avg_order_value = (total_sales / invoice_count) if invoice_count else 0

	# Previous comparable period for growth %
	growth_pct = None
	if from_date and to_date:
		span = (getdate(to_date) - getdate(from_date)).days
		prev_to = add_days(getdate(from_date), -1)
		prev_from = add_days(prev_to, -span)
		p_cond, p_params = _date_conditions(prev_from, prev_to)
		p_cond, p_params = _maybe_company(p_cond, p_params, company)
		prev_total = flt(
			frappe.db.sql(
				"""
				SELECT COALESCE(SUM(si.base_grand_total), 0)
				FROM `tabSales Invoice` si
				WHERE {where}
				""".format(where=" AND ".join(p_cond)),
				p_params,
			)[0][0]
		)
		if prev_total:
			growth_pct = (total_sales - prev_total) / prev_total * 100.0

	# Trend: daily for short spans, monthly otherwise
	trend = _sales_trend(from_date, to_date, company)

	return {
		"currency": currency,
		"from_date": str(from_date) if from_date else None,
		"to_date": str(to_date) if to_date else None,
		"kpis": {
			"total_sales": total_sales,
			"invoice_count": invoice_count,
			"avg_order_value": avg_order_value,
			"customer_count": cint(totals.customer_count),
			"growth_pct": growth_pct,
		},
		"trend": trend,
	}


def _sales_trend(from_date, to_date, company):
	conditions, params = _date_conditions(from_date, to_date)
	conditions, params = _maybe_company(conditions, params, company)
	where = " AND ".join(conditions)

	# Decide granularity
	daily = False
	if from_date and to_date:
		daily = (getdate(to_date) - getdate(from_date)).days <= 62

	if daily:
		fmt = "%%Y-%%m-%%d"
		label_expr = "DATE_FORMAT(si.posting_date, '{0}')".format(fmt)
	else:
		label_expr = "DATE_FORMAT(si.posting_date, '%%Y-%%m')"

	rows = frappe.db.sql(
		"""
		SELECT {label} AS bucket,
			COALESCE(SUM(si.base_grand_total), 0) AS amount
		FROM `tabSales Invoice` si
		WHERE {where}
		GROUP BY bucket
		ORDER BY bucket
		""".format(label=label_expr, where=where),
		params,
		as_dict=True,
	)

	return {
		"labels": [r.bucket for r in rows],
		"values": [flt(r.amount) for r in rows],
		"granularity": "day" if daily else "month",
	}


@frappe.whitelist()
def get_sales_by_customer(period=None, from_date=None, to_date=None, company=None, limit=None):
	"""Top customers by revenue."""
	_assert_access()
	from_date, to_date = _resolve_period(period, from_date, to_date)
	currency = _company_currency(company)
	limit = cint(limit) or 10

	conditions, params = _date_conditions(from_date, to_date)
	conditions, params = _maybe_company(conditions, params, company)
	params["limit"] = limit
	where = " AND ".join(conditions)

	rows = frappe.db.sql(
		"""
		SELECT
			si.customer AS customer,
			COALESCE(si.customer_name, si.customer) AS customer_name,
			si.territory AS territory,
			COALESCE(SUM(si.base_grand_total), 0) AS total_sales,
			COUNT(si.name) AS invoice_count
		FROM `tabSales Invoice` si
		WHERE {where}
		GROUP BY si.customer, si.customer_name, si.territory
		ORDER BY total_sales DESC
		LIMIT %(limit)s
		""".format(where=where),
		params,
		as_dict=True,
	)

	return {"currency": currency, "rows": rows}


@frappe.whitelist()
def get_sales_by_item(
	period=None, from_date=None, to_date=None, company=None, limit=None, item_group=None, metric=None
):
	"""Top items by net revenue and quantity, with optional item-group filter."""
	_assert_access()
	from_date, to_date = _resolve_period(period, from_date, to_date)
	currency = _company_currency(company)
	limit = cint(limit) or 10
	metric = (metric or "revenue").lower()

	conditions, params = _date_conditions(from_date, to_date)
	conditions, params = _maybe_company(conditions, params, company)
	if item_group:
		conditions.append("sii.item_group = %(item_group)s")
		params["item_group"] = item_group
	params["limit"] = limit
	where = " AND ".join(conditions)
	order_by = "total_qty DESC" if metric == "qty" else "total_sales DESC"

	rows = frappe.db.sql(
		"""
		SELECT
			sii.item_code AS item_code,
			COALESCE(sii.item_name, sii.item_code) AS item_name,
			sii.item_group AS item_group,
			COALESCE(SUM(sii.base_net_amount), 0) AS total_sales,
			COALESCE(SUM(sii.qty), 0) AS total_qty
		FROM `tabSales Invoice Item` sii
		INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
		WHERE {where}
		GROUP BY sii.item_code, sii.item_name, sii.item_group
		ORDER BY {order_by}
		LIMIT %(limit)s
		""".format(where=where, order_by=order_by),
		params,
		as_dict=True,
	)

	return {"currency": currency, "rows": rows, "metric": metric}


@frappe.whitelist()
def get_item_groups():
	"""Leaf item groups for the matrix / item filters."""
	_assert_access()
	return frappe.get_all(
		"Item Group", filters={"is_group": 0}, order_by="name", pluck="name"
	)


@frappe.whitelist()
def get_customer_balance(as_on_date=None, company=None, only_overdue=0):
	"""Customer receivables with an aging breakdown (current / 1-30 / 31-60 / 61-90 / 90+).

	Derived from submitted Sales Invoices with an outstanding balance. Amounts are
	converted to company currency via the invoice conversion rate.
	"""
	_assert_access()
	as_on = getdate(as_on_date) if as_on_date else getdate(today())
	currency = _company_currency(company)

	conds = ["si.docstatus = 1", "si.outstanding_amount > 0"]
	params = {"as_on": as_on}
	if company:
		conds.append("si.company = %(company)s")
		params["company"] = company
	if cint(only_overdue):
		conds.append("COALESCE(si.due_date, si.posting_date) < %(as_on)s")
	where = " AND ".join(conds)

	rows = frappe.db.sql(
		"""
		SELECT
			customer,
			MAX(customer_name) AS customer_name,
			COALESCE(SUM(out_base), 0) AS total_outstanding,
			COALESCE(SUM(CASE WHEN days <= 0 THEN out_base ELSE 0 END), 0) AS current_amt,
			COALESCE(SUM(CASE WHEN days BETWEEN 1 AND 30 THEN out_base ELSE 0 END), 0) AS b1_30,
			COALESCE(SUM(CASE WHEN days BETWEEN 31 AND 60 THEN out_base ELSE 0 END), 0) AS b31_60,
			COALESCE(SUM(CASE WHEN days BETWEEN 61 AND 90 THEN out_base ELSE 0 END), 0) AS b61_90,
			COALESCE(SUM(CASE WHEN days > 90 THEN out_base ELSE 0 END), 0) AS b90_plus,
			COUNT(*) AS invoice_count
		FROM (
			SELECT
				si.customer AS customer,
				COALESCE(si.customer_name, si.customer) AS customer_name,
				si.outstanding_amount * COALESCE(si.conversion_rate, 1) AS out_base,
				DATEDIFF(%(as_on)s, COALESCE(si.due_date, si.posting_date)) AS days
			FROM `tabSales Invoice` si
			WHERE {where}
		) t
		GROUP BY customer
		ORDER BY total_outstanding DESC
		""".format(where=where),
		params,
		as_dict=True,
	)

	# Real customer balance from the GL (includes unlinked payments, journal
	# entries, credit notes, advances) - can differ from the sum of outstanding
	# invoices when receipts are not allocated against specific invoices.
	customers = [r.customer for r in rows if r.customer]
	balances = {}
	if customers:
		gl_conds = [
			"gle.party_type = 'Customer'",
			"gle.is_cancelled = 0",
			"gle.posting_date <= %(as_on)s",
			"gle.party IN %(customers)s",
		]
		gl_params = {"as_on": as_on, "customers": tuple(customers)}
		if company:
			gl_conds.append("gle.company = %(company)s")
			gl_params["company"] = company
		gl_rows = frappe.db.sql(
			"""
			SELECT gle.party AS customer, COALESCE(SUM(gle.debit - gle.credit), 0) AS balance
			FROM `tabGL Entry` gle
			WHERE {gl_where}
			GROUP BY gle.party
			""".format(gl_where=" AND ".join(gl_conds)),
			gl_params,
			as_dict=True,
		)
		balances = {b.customer: flt(b.balance) for b in gl_rows}

	for r in rows:
		r["balance"] = balances.get(r.customer, 0.0)

	totals = {
		"total_outstanding": sum(flt(r.total_outstanding) for r in rows),
		"balance": sum(flt(r.balance) for r in rows),
		"current_amt": sum(flt(r.current_amt) for r in rows),
		"b1_30": sum(flt(r.b1_30) for r in rows),
		"b31_60": sum(flt(r.b31_60) for r in rows),
		"b61_90": sum(flt(r.b61_90) for r in rows),
		"b90_plus": sum(flt(r.b90_plus) for r in rows),
	}

	return {"currency": currency, "as_on": str(as_on), "rows": rows, "totals": totals}


@frappe.whitelist()
def get_customer_open_invoices(customer, as_on_date=None, company=None):
	"""Open (outstanding) invoices for one customer - used for the receivables drill-down."""
	_assert_access()
	as_on = getdate(as_on_date) if as_on_date else getdate(today())
	currency = _company_currency(company)

	conds = ["si.docstatus = 1", "si.outstanding_amount > 0", "si.customer = %(customer)s"]
	params = {"customer": customer, "as_on": as_on}
	if company:
		conds.append("si.company = %(company)s")
		params["company"] = company
	where = " AND ".join(conds)

	rows = frappe.db.sql(
		"""
		SELECT
			si.name AS invoice,
			si.posting_date AS posting_date,
			si.due_date AS due_date,
			si.status AS status,
			si.grand_total * COALESCE(si.conversion_rate, 1) AS grand_total,
			si.outstanding_amount * COALESCE(si.conversion_rate, 1) AS outstanding,
			DATEDIFF(%(as_on)s, COALESCE(si.due_date, si.posting_date)) AS days_overdue
		FROM `tabSales Invoice` si
		WHERE {where}
		ORDER BY si.posting_date
		""".format(where=where),
		params,
		as_dict=True,
	)

	return {"currency": currency, "rows": rows}


# dimension key -> SQL expressions for the matrix row grouping.
MATRIX_DIMENSIONS = {
	"product": {
		"key": "sii.item_code",
		"name": "MAX(COALESCE(sii.item_name, sii.item_code))",
		"label": "Product",
		"has_code": True,
	},
	"item_group": {
		"key": "COALESCE(NULLIF(sii.item_group, ''), 'Not Set')",
		"name": "COALESCE(NULLIF(sii.item_group, ''), 'Not Set')",
		"label": "Item Group",
		"has_code": False,
	},
	"brand": {
		"key": "COALESCE(NULLIF(sii.brand, ''), 'Not Set')",
		"name": "COALESCE(NULLIF(sii.brand, ''), 'Not Set')",
		"label": "Brand",
		"has_code": False,
	},
	"customer": {
		"key": "si.customer",
		"name": "MAX(COALESCE(si.customer_name, si.customer))",
		"label": "Customer",
		"has_code": True,
	},
	"customer_group": {
		"key": "COALESCE(NULLIF(si.customer_group, ''), 'Not Set')",
		"name": "COALESCE(NULLIF(si.customer_group, ''), 'Not Set')",
		"label": "Customer Group",
		"has_code": False,
	},
	"territory": {
		"key": "COALESCE(NULLIF(si.territory, ''), 'Not Set')",
		"name": "COALESCE(NULLIF(si.territory, ''), 'Not Set')",
		"label": "Territory",
		"has_code": False,
	},
	"owner": {
		"key": "si.owner",
		"name": "COALESCE((SELECT u.full_name FROM `tabUser` u WHERE u.name = si.owner), si.owner)",
		"label": "Created By (Owner)",
		"has_code": True,
	},
	"sales_person": {
		"key": "st.sales_person",
		"name": "st.sales_person",
		"label": "Sales Person",
		"has_code": False,
		# Join the Sales Team child table and allocate revenue by the sales person's share.
		"join": "INNER JOIN `tabSales Team` st ON st.parent = si.name AND st.parenttype = 'Sales Invoice'",
		"mult": " * COALESCE(st.allocated_percentage, 0) / 100.0",
	},
}


@frappe.whitelist()
def get_matrix(
	dimension=None, metric=None, granularity=None, periods=None, end_date=None,
	item_group=None, company=None, limit=None
):
	"""Dynamic pivot: <dimension> (rows) x time-period (columns).

	dimension: product | item_group | brand | customer | customer_group | territory.
	metric: 'revenue' (net amount) or 'qty'. granularity: 'day' | 'week' | 'month'.
	periods: number of trailing time buckets ending at end_date.
	"""
	_assert_access()
	from datetime import timedelta

	dimension = (dimension or "product").lower()
	dim = MATRIX_DIMENSIONS.get(dimension) or MATRIX_DIMENSIONS["product"]
	metric = (metric or "revenue").lower()
	granularity = (granularity or "month").lower()
	periods = max(1, min(cint(periods) or 6, 36))
	limit = max(1, min(cint(limit) or 20, 100))
	end = getdate(end_date) if end_date else getdate(today())
	currency = _company_currency(company)

	cols = []
	if granularity == "day":
		for i in range(periods - 1, -1, -1):
			d = end - timedelta(days=i)
			cols.append({"key": d.strftime("%Y-%m-%d"), "label": d.strftime("%d %b")})
		start = end - timedelta(days=periods - 1)
		bucket = "DATE_FORMAT(si.posting_date, '%%Y-%%m-%%d')"
	elif granularity == "week":
		monday = end - timedelta(days=end.weekday())
		for i in range(periods - 1, -1, -1):
			d = monday - timedelta(weeks=i)
			cols.append({"key": d.strftime("%Y-%m-%d"), "label": d.strftime("%d %b")})
		start = monday - timedelta(weeks=periods - 1)
		bucket = "DATE_FORMAT(DATE_SUB(si.posting_date, INTERVAL WEEKDAY(si.posting_date) DAY), '%%Y-%%m-%%d')"
	else:
		granularity = "month"
		first = get_first_day(end)
		for i in range(periods - 1, -1, -1):
			d = add_months(first, -i)
			cols.append({"key": d.strftime("%Y-%m"), "label": d.strftime("%b %y")})
		start = add_months(first, -(periods - 1))
		bucket = "DATE_FORMAT(si.posting_date, '%%Y-%%m')"

	value_base = "sii.qty" if metric == "qty" else "sii.base_net_amount"
	value_expr = value_base + dim.get("mult", "")

	conds = ["si.docstatus = 1", "si.posting_date >= %(start)s", "si.posting_date <= %(end)s"]
	params = {"start": start, "end": end}
	if company:
		conds.append("si.company = %(company)s")
		params["company"] = company
	if item_group:
		conds.append("sii.item_group = %(item_group)s")
		params["item_group"] = item_group
	where = " AND ".join(conds)

	data = frappe.db.sql(
		"""
		SELECT
			{key} AS dkey,
			{name} AS dname,
			{bucket} AS pkey,
			COALESCE(SUM({value}), 0) AS val
		FROM `tabSales Invoice Item` sii
		INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
		{join}
		WHERE {where}
		GROUP BY {key}, pkey
		""".format(
			key=dim["key"], name=dim["name"], bucket=bucket, value=value_expr,
			join=dim.get("join", ""), where=where
		),
		params,
		as_dict=True,
	)

	groups = {}
	for r in data:
		g = groups.setdefault(
			r.dkey,
			{"key": r.dkey, "name": r.dname, "cells": {}, "total": 0},
		)
		g["cells"][r.pkey] = flt(r.val)
		g["total"] += flt(r.val)

	ordered = sorted(groups.values(), key=lambda x: x["total"], reverse=True)[:limit]
	col_keys = [c["key"] for c in cols]
	rows = []
	for g in ordered:
		values = [flt(g["cells"].get(k, 0)) for k in col_keys]
		rows.append(
			{
				"key": g["key"],
				"name": g["name"],
				"show_code": dim["has_code"],
				"values": values,
				"total": g["total"],
			}
		)

	col_totals = [sum(r["values"][i] for r in rows) for i in range(len(col_keys))]
	grand_total = sum(r["total"] for r in rows)

	return {
		"currency": currency,
		"dimension": dimension,
		"dimension_label": dim["label"],
		"metric": metric,
		"granularity": granularity,
		"columns": cols,
		"rows": rows,
		"col_totals": col_totals,
		"grand_total": grand_total,
	}


@frappe.whitelist()
def get_sales_by_territory(period=None, from_date=None, to_date=None, company=None):
	"""Revenue grouped by territory."""
	_assert_access()
	from_date, to_date = _resolve_period(period, from_date, to_date)
	currency = _company_currency(company)

	conditions, params = _date_conditions(from_date, to_date)
	conditions, params = _maybe_company(conditions, params, company)
	where = " AND ".join(conditions)

	rows = frappe.db.sql(
		"""
		SELECT
			COALESCE(NULLIF(si.territory, ''), 'Not Set') AS territory,
			COALESCE(SUM(si.base_grand_total), 0) AS total_sales,
			COUNT(si.name) AS invoice_count
		FROM `tabSales Invoice` si
		WHERE {where}
		GROUP BY si.territory
		ORDER BY total_sales DESC
		""".format(where=where),
		params,
		as_dict=True,
	)

	return {"currency": currency, "rows": rows}


@frappe.whitelist()
def get_sales_by_salesperson(period=None, from_date=None, to_date=None, company=None):
	"""Revenue grouped by sales person (via the Sales Team child table).

	Revenue is allocated to each sales person by their allocated_percentage on
	the invoice. Invoices without a sales team are reported under 'Unassigned'.
	"""
	_assert_access()
	from_date, to_date = _resolve_period(period, from_date, to_date)
	currency = _company_currency(company)

	conditions, params = _date_conditions(from_date, to_date)
	conditions, params = _maybe_company(conditions, params, company)
	where = " AND ".join(conditions)

	# Allocated revenue per sales person
	assigned = frappe.db.sql(
		"""
		SELECT
			st.sales_person AS sales_person,
			COALESCE(SUM(si.base_grand_total * COALESCE(st.allocated_percentage, 0) / 100.0), 0) AS total_sales,
			COUNT(DISTINCT si.name) AS invoice_count
		FROM `tabSales Team` st
		INNER JOIN `tabSales Invoice` si ON si.name = st.parent
		WHERE {where} AND st.parenttype = 'Sales Invoice'
		GROUP BY st.sales_person
		HAVING total_sales <> 0
		ORDER BY total_sales DESC
		""".format(where=where),
		params,
		as_dict=True,
	)

	return {"currency": currency, "rows": assigned}


@frappe.whitelist()
def get_companies():
	"""List of companies for the company filter."""
	_assert_access()
	return frappe.get_all("Company", fields=["name"], order_by="name", pluck="name")


@frappe.whitelist()
def get_roles_list():
	"""Assignable roles, for the access-control settings UI."""
	_assert_access()
	roles = frappe.get_all("Role", filters={"disabled": 0}, order_by="name", pluck="name")
	skip = {"Administrator", "Guest", "All"}
	return [r for r in roles if r not in skip]


@frappe.whitelist()
def save_insights_settings(payload):
	"""Save Isoft Insights settings. System Manager only."""
	if "System Manager" not in frappe.get_roles() and frappe.session.user != "Administrator":
		frappe.throw(_("Only a System Manager can change Isoft Insights settings."), frappe.PermissionError)

	if isinstance(payload, str):
		payload = frappe.parse_json(payload)
	payload = payload or {}

	s = frappe.get_single(SETTINGS_DOCTYPE)

	allowed_fields = {
		"default_company", "default_currency", "default_period", "top_n", "access_mode",
		"hide_price_currency",
	}
	for f in allowed_fields:
		if f in payload:
			s.set(f, payload.get(f))

	if "allowed_roles" in payload:
		s.allowed_roles = "\n".join(normalize_access_list(payload.get("allowed_roles")))
	if "allowed_users" in payload:
		s.allowed_users = "\n".join(normalize_access_list(payload.get("allowed_users")))

	s.save(ignore_permissions=True)
	frappe.db.commit()
	return get_insights_settings()


# --------------------------------------------------------------------------- #
# Angola income statement — Cálculo de Lucros e Perdas
# --------------------------------------------------------------------------- #
#
# The statement STRUCTURE, labels, footnote numbers and formulas are fixed here
# in code. The only thing configured in "Isoft Angola Income Statement Settings"
# is which Account each line maps to (searchable Link fields, empty by default).
#
# Line kinds:
#   magnitude : positive value of one account's sub-tree (income => credit-debit,
#               expense => debit-credit). Used for revenue, costs and taxes.
#   net       : natural (credit - debit) sum of one or two accounts. Used for the
#               financial / non-operational / extraordinary results where the
#               value is Proveitos - Custos and may be positive or negative.
#   formula   : arithmetic over other rows (row codes). Totals & results.

ANGOLA_STATEMENT = [
	{"code": "vendas", "label": "Vendas", "notas": "22", "kind": "magnitude", "field": "acc_vendas"},
	{"code": "servicos", "label": "Prestações de serviços", "notas": "23", "kind": "magnitude", "field": "acc_servicos"},
	{"code": "outros_prov_op", "label": "Outros proveitos operacionais", "notas": "24", "kind": "magnitude", "field": "acc_outros_prov_op"},
	{"code": "total_prov_op", "label": "Total de Proveitos Operacionais", "notas": "", "kind": "formula", "expr": "vendas + servicos + outros_prov_op", "bold": 1},
	{"code": "variacoes", "label": "Variações nos produtos acabados e produtos em vias de fabrico", "notas": "25", "kind": "magnitude", "field": "acc_variacoes"},
	{"code": "trabalhos", "label": "Trabalhos para a própria empresa", "notas": "", "kind": "magnitude", "field": "acc_trabalhos"},
	{"code": "cmvmc", "label": "Custo das mercadorias vendidas e das matérias primas e subsidiárias consumidas", "notas": "27", "kind": "magnitude", "field": "acc_cmvmc"},
	{"code": "custos_pessoal", "label": "Custos com o Pessoal", "notas": "28", "kind": "magnitude", "field": "acc_custos_pessoal"},
	{"code": "amortizacoes", "label": "Amortizações", "notas": "29", "kind": "magnitude", "field": "acc_amortizacoes"},
	{"code": "outros_custos_op", "label": "Outros custos e perdas operacionais", "notas": "30", "kind": "magnitude", "field": "acc_outros_custos_op"},
	{"code": "total_custos_op", "label": "Total de Custos Operacionais", "notas": "", "kind": "formula", "expr": "variacoes + trabalhos + cmvmc + custos_pessoal + amortizacoes + outros_custos_op", "bold": 1},
	{"code": "res_operacionais", "label": "Resultados Operacionais", "notas": "", "kind": "formula", "expr": "total_prov_op - total_custos_op", "bold": 1},
	{"code": "res_financeiros", "label": "Resultados financeiros", "notas": "31", "kind": "net", "fields": ["acc_fin_proveitos", "acc_fin_custos"]},
	{"code": "res_filiais", "label": "Resultados de filiais e associadas", "notas": "", "kind": "net", "fields": ["acc_res_filiais"]},
	{"code": "res_nao_op", "label": "Resultados não operacionais", "notas": "33", "kind": "net", "fields": ["acc_naoop_proveitos", "acc_naoop_custos"]},
	{"code": "res_antes_impostos", "label": "Resultados antes de impostos", "notas": "", "kind": "formula", "expr": "res_operacionais + res_financeiros + res_filiais + res_nao_op", "bold": 1},
	{"code": "impostos_rendimento", "label": "Impostos sobre o rendimento", "notas": "35", "kind": "magnitude", "field": "acc_impostos_rendimento"},
	{"code": "res_liq_correntes", "label": "Resultados líquidos das actividades correntes", "notas": "", "kind": "formula", "expr": "res_antes_impostos - impostos_rendimento", "bold": 1},
	{"code": "res_extraord", "label": "Resultados extraordinários", "notas": "34", "kind": "net", "fields": ["acc_extra_proveitos", "acc_extra_custos"]},
	{"code": "imposto_rend_extra", "label": "Imposto sobre o rendimento", "notas": "35", "kind": "magnitude", "field": "acc_imposto_rend_extra"},
	{"code": "res_liq_exercicio", "label": "Resultados líquidos do exercício", "notas": "", "kind": "formula", "expr": "res_liq_correntes + res_extraord - imposto_rend_extra", "bold": 1},
]

# All account Link fieldnames on the settings doctype.
ANGOLA_ACCOUNT_FIELDS = [f["field"] for f in ANGOLA_STATEMENT if f["kind"] == "magnitude"] + [
	fld for f in ANGOLA_STATEMENT if f["kind"] == "net" for fld in f["fields"]
]

# Lines where a HIGHER value is unfavorable (costs & taxes) — drives variation colour.
PL_COST_CODES = {
	"variacoes", "trabalhos", "cmvmc", "custos_pessoal", "amortizacoes", "outros_custos_op",
	"total_custos_op", "impostos_rendimento", "imposto_rend_extra",
}

# Standard Angola (PGC-A) account numbers per settings field. Used by the
# "auto-fill standard accounts" action to resolve each field to the real account
# in the selected company's chart (matched by Account Number). None = no standard
# number (map it manually if the company uses one).
ANGOLA_STANDARD_NUMBERS = {
	"acc_vendas": "61",
	"acc_servicos": "62",
	"acc_outros_prov_op": "63",
	"acc_variacoes": "64",
	"acc_trabalhos": "65",
	"acc_cmvmc": "71",
	"acc_custos_pessoal": "72",
	"acc_amortizacoes": "73",
	"acc_outros_custos_op": "75",
	"acc_fin_proveitos": "66",
	"acc_fin_custos": "76",
	"acc_res_filiais": None,
	"acc_naoop_proveitos": "68",
	"acc_naoop_custos": "78",
	"acc_impostos_rendimento": "3411",
	"acc_imposto_rend_extra": None,
	"acc_extra_proveitos": "69",
	"acc_extra_custos": "79",
}


@frappe.whitelist()
def automap_angola_accounts(overwrite=0):
	"""Fill each account field from its standard PGC-A number, matched in the
	selected company's chart. Existing values are kept unless overwrite=1.
	Returns which numbers were filled and which were not found."""
	if not _can_manage_angola():
		frappe.throw(_("Only an Accounts / System Manager can map the accounts."), frappe.PermissionError)

	doc = frappe.get_single(ANGOLA_PL_DOCTYPE)
	company = doc.default_company or frappe.defaults.get_user_default("Company")
	if not company:
		frappe.throw(_("Set the Company first, then map the standard accounts."))

	overwrite = cint(overwrite)
	filled, not_found = [], []
	for field, number in ANGOLA_STANDARD_NUMBERS.items():
		if not number:
			continue
		if doc.get(field) and not overwrite:
			continue
		account = frappe.db.get_value(
			"Account", {"account_number": number, "company": company}, "name"
		)
		if account:
			doc.set(field, account)
			filled.append(number)
		else:
			not_found.append(number)

	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {"company": company, "filled": sorted(filled), "not_found": sorted(not_found)}


def _can_manage_angola():
	roles = frappe.get_roles()
	return (
		"System Manager" in roles
		or "Accounts Manager" in roles
		or frappe.session.user == "Administrator"
	)


@frappe.whitelist()
def get_fiscal_years():
	"""Fiscal years, most recent first, for the statement year selector."""
	_assert_access()
	return frappe.get_all(
		"Fiscal Year",
		fields=["name", "year_start_date", "year_end_date"],
		order_by="year_start_date desc",
	)


@frappe.whitelist()
def get_angola_pl_config():
	"""Lightweight config for the front-end (is it set up + can the user manage it)."""
	_assert_access()
	doc = frappe.get_single(ANGOLA_PL_DOCTYPE)
	mapped = sum(1 for f in ANGOLA_ACCOUNT_FIELDS if doc.get(f))
	return {
		"enabled": cint(doc.enabled),
		"statement_title": doc.statement_title or ANGOLA_PL_TITLE,
		"default_company": doc.default_company or frappe.defaults.get_user_default("Company"),
		"default_fiscal_year": doc.default_fiscal_year,
		"mapped_accounts": mapped,
		"configured": 1 if mapped else 0,
		"can_manage": 1 if _can_manage_angola() else 0,
	}


def _fiscal_year_range(fiscal_year):
	row = frappe.db.get_value(
		"Fiscal Year", fiscal_year, ["year_start_date", "year_end_date"], as_dict=True
	)
	if not row:
		return None, None
	return getdate(row.year_start_date), getdate(row.year_end_date)


def _prev_fiscal_year_range(start, end):
	"""Previous comparable year: an actual prior Fiscal Year if one exists, else a year back."""
	prev = frappe.get_all(
		"Fiscal Year",
		filters={"year_end_date": ["<", start]},
		fields=["year_start_date", "year_end_date"],
		order_by="year_end_date desc",
		limit=1,
	)
	if prev:
		return getdate(prev[0].year_start_date), getdate(prev[0].year_end_date)
	return add_months(start, -12), add_months(end, -12)


def _account_credit_debit(account, start, end):
	"""(credit - debit) over an account's whole sub-tree, plus root_type.

	start=None gives the CUMULATIVE balance as of `end` (posting_date <= end) — the
	correct basis for balance-sheet accounts, which carry their opening forward.
	A concrete start gives only that period's movement — used for the P&L.
	"""
	acc = frappe.db.get_value(
		"Account", account, ["lft", "rgt", "root_type", "company"], as_dict=True
	)
	if not acc:
		return None, None
	conds = [
		"a.company = %(company)s",
		"a.lft >= %(lft)s",
		"a.rgt <= %(rgt)s",
		"gle.is_cancelled = 0",
		"gle.posting_date <= %(end)s",
	]
	params = {"company": acc.company, "lft": acc.lft, "rgt": acc.rgt, "end": end}
	if start is not None:
		conds.append("gle.posting_date >= %(start)s")
		params["start"] = start
	val = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(gle.credit - gle.debit), 0)
		FROM `tabGL Entry` gle
		INNER JOIN `tabAccount` a ON a.name = gle.account
		WHERE {where}
		""".format(where=" AND ".join(conds)),
		params,
	)[0][0]
	return flt(val), acc.root_type


def _magnitude(account, start, end, missing):
	"""Positive value of an account: income => credit-debit, expense => debit-credit."""
	if not account:
		return 0.0
	cd, root_type = _account_credit_debit(account, start, end)
	if cd is None:
		missing.add(account)
		return 0.0
	if root_type in ("Income", "Liability", "Equity"):
		return cd
	return -cd


def _net(accounts, start, end, missing):
	"""Natural net (credit - debit) summed over one or two accounts (Proveitos - Custos)."""
	total = 0.0
	for account in accounts:
		if not account:
			continue
		cd, _root = _account_credit_debit(account, start, end)
		if cd is None:
			missing.add(account)
			continue
		total += cd
	return total


_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div)


def _eval_formula(expr, values):
	"""Evaluate a fixed formula referencing row codes. Unknown names resolve to 0."""
	try:
		node = ast.parse(str(expr or "0"), mode="eval").body
	except SyntaxError:
		return 0.0

	def _ev(n):
		if isinstance(n, ast.BinOp) and isinstance(n.op, _ALLOWED_BINOPS):
			a, b = _ev(n.left), _ev(n.right)
			if isinstance(n.op, ast.Add):
				return a + b
			if isinstance(n.op, ast.Sub):
				return a - b
			if isinstance(n.op, ast.Mult):
				return a * b
			return a / b if b else 0.0
		if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.UAdd, ast.USub)):
			v = _ev(n.operand)
			return -v if isinstance(n.op, ast.USub) else v
		if isinstance(n, ast.Name):
			return flt(values.get(n.id, 0.0))
		if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
			return float(n.value)
		raise ValueError("unsupported expression")

	try:
		return flt(_ev(node))
	except Exception:
		return 0.0


def _compute_column(doc, start, end, missing):
	"""Compute every row's value for one date range."""
	values = {}
	# Account-backed rows first.
	for line in ANGOLA_STATEMENT:
		if line["kind"] == "magnitude":
			values[line["code"]] = _magnitude(doc.get(line["field"]), start, end, missing)
		elif line["kind"] == "net":
			accounts = [doc.get(f) for f in line["fields"]]
			values[line["code"]] = _net(accounts, start, end, missing)
	# Formula rows in declaration order (totals build on earlier rows).
	for line in ANGOLA_STATEMENT:
		if line["kind"] == "formula":
			values[line["code"]] = _eval_formula(line["expr"], values)
	return values


@frappe.whitelist()
def get_angola_income_statement(fiscal_year=None, company=None):
	"""Compute the two-column (current + previous year) Cálculo de Lucros e Perdas."""
	_assert_access()

	doc = frappe.get_single(ANGOLA_PL_DOCTYPE)
	company = company or doc.default_company or frappe.defaults.get_user_default("Company")
	if not company:
		company = frappe.db.get_value("Company", {}, "name")
	fiscal_year = fiscal_year or doc.default_fiscal_year
	if not fiscal_year:
		fy = frappe.get_all("Fiscal Year", fields=["name"], order_by="year_start_date desc", limit=1)
		fiscal_year = fy[0].name if fy else None
	if not fiscal_year:
		frappe.throw(_("No Fiscal Year found. Create one first."))

	start, end = _fiscal_year_range(fiscal_year)
	prev_start, prev_end = _prev_fiscal_year_range(start, end)
	currency = _company_currency(company)

	missing = set()
	cur = _compute_column(doc, start, end, missing)
	prev = _compute_column(doc, prev_start, prev_end, set())

	rows = []
	for line in ANGOLA_STATEMENT:
		cur_v = flt(cur.get(line["code"]))
		prev_v = flt(prev.get(line["code"]))
		pol = "good_down" if line["code"] in PL_COST_CODES else "good_up"
		var, pct, status = _variation(cur_v, prev_v, pol)
		drillable = 0
		if line["kind"] == "magnitude" and doc.get(line["field"]):
			drillable = 1
		elif line["kind"] == "net" and any(doc.get(f) for f in line["fields"]):
			drillable = 1
		rows.append(
			{
				"row_code": line["code"],
				"label": line["label"],
				"notas": line.get("notas", ""),
				"line_type": "Formula" if line["kind"] == "formula" else "Account",
				"bold": cint(line.get("bold")),
				"indent": 0,
				"current": cur_v,
				"previous": prev_v,
				"variation": var,
				"variation_pct": pct,
				"status": status,
				"drillable": drillable,
			}
		)

	return {
		"title": doc.statement_title or ANGOLA_PL_TITLE,
		"company": company,
		"currency": currency,
		"fiscal_year": fiscal_year,
		"current_label": getdate(end).year if end else "",
		"previous_label": getdate(prev_end).year if prev_end else "",
		"current_range": [str(start), str(end)] if start else None,
		"previous_range": [str(prev_start), str(prev_end)] if prev_start else None,
		"rows": rows,
		"missing_accounts": sorted(missing),
		"can_manage": 1 if _can_manage_angola() else 0,
	}


# --------------------------------------------------------------------------- #
# Angola balance sheet — Balanço
# --------------------------------------------------------------------------- #
#
# Same pattern as the income statement: structure/labels/notes/totals are fixed
# in code; only the account per line is configured (searchable Link fields).
#
# Columns (current year): Valor bruto | Amortizações | Valor líquido
# (previous year): Valor líquido.  Valor líquido = Valor bruto − Amortizações.
#
# Line kinds:
#   asset      : one asset account. bruto = líquido = debit-credit; amort = 0.
#   asset_dep  : gross + accumulated-depreciation accounts. bruto = gross value,
#                amort = accumulated depreciation, líquido = bruto - amort.
#   liab       : one equity/liability account. líquido = credit-debit; no bruto/amort.
#   pl_result  : Resultados do Exercício — the net result from the P&L for the year.
#   total      : sum of member rows per column.
#   header/subheader : section titles only.

ANGOLA_BS_DOCTYPE = "Isoft Angola Balance Sheet Settings"
ANGOLA_BS_TITLE = "Balanço (Balance)"

ANGOLA_BS = [
	{"code": "h_activo", "label": "ACTIVO", "kind": "header"},
	{"code": "h_anc", "label": "Activo não corrente", "kind": "subheader"},
	{"code": "imob_corp", "label": "Imobilizações corpóreas", "notas": "4", "kind": "asset_dep", "field": "bs_imob_corp", "amort_field": "bs_imob_corp_amort"},
	{"code": "imob_incorp", "label": "Imobilizações incorpóreas", "notas": "5", "kind": "asset_dep", "field": "bs_imob_incorp", "amort_field": "bs_imob_incorp_amort"},
	{"code": "investimentos", "label": "Investimentos em subsidiárias e associadas", "notas": "6", "kind": "asset", "field": "bs_investimentos"},
	{"code": "outros_ativos_fin", "label": "Outros activos financeiros", "notas": "7", "kind": "asset", "field": "bs_outros_ativos_fin"},
	{"code": "outros_ativos_nao_corr", "label": "Outros activos não correntes", "notas": "", "kind": "asset", "field": "bs_outros_ativos_nao_corr"},
	{"code": "total_anc", "label": "TOTAL DO ACTIVO NÃO CORRENTE", "kind": "total", "members": ["imob_corp", "imob_incorp", "investimentos", "outros_ativos_fin", "outros_ativos_nao_corr"], "bold": 1},
	{"code": "h_ac", "label": "Activo corrente", "kind": "subheader"},
	{"code": "existencias", "label": "Existências", "notas": "8", "kind": "asset", "field": "bs_existencias"},
	{"code": "contas_receber", "label": "Contas a receber", "notas": "9", "kind": "asset", "field": "bs_contas_receber"},
	{"code": "disponibilidades", "label": "Disponibilidades", "notas": "10", "kind": "asset", "field": "bs_disponibilidades"},
	{"code": "outros_ativos_corr", "label": "Outros activos correntes", "notas": "11", "kind": "asset", "field": "bs_outros_ativos_corr"},
	{"code": "total_ac", "label": "TOTAL DO ACTIVO CORRENTE", "kind": "total", "members": ["existencias", "contas_receber", "disponibilidades", "outros_ativos_corr"], "bold": 1},
	{"code": "total_activo", "label": "TOTAL DO ACTIVO", "kind": "total", "members": ["total_anc", "total_ac"], "bold": 1, "strong": 1},

	{"code": "h_cpp", "label": "CAPITAL PRÓPRIO E PASSIVO", "kind": "header"},
	{"code": "h_cp", "label": "Capital Próprio", "kind": "subheader"},
	{"code": "capital", "label": "Capital", "notas": "12", "kind": "liab", "field": "bs_capital"},
	{"code": "prest_supl", "label": "Prestações suplementares", "notas": "12", "kind": "liab", "field": "bs_prest_supl"},
	{"code": "reservas", "label": "Reservas", "notas": "13", "kind": "liab", "field": "bs_reservas"},
	{"code": "res_transitados", "label": "Resultados Transitados", "notas": "14", "kind": "liab", "field": "bs_res_transitados"},
	{"code": "res_exercicio", "label": "Resultados do Exercício", "notas": "", "kind": "pl_result"},
	{"code": "total_cp", "label": "TOTAL DO CAPITAL PRÓPRIO", "kind": "total", "members": ["capital", "prest_supl", "reservas", "res_transitados", "res_exercicio"], "bold": 1},
	{"code": "h_pnc", "label": "Passivo não corrente", "kind": "subheader"},
	{"code": "emprestimos_mlp", "label": "Empréstimos de médio e longo prazo", "notas": "15", "kind": "liab", "field": "bs_emprestimos_mlp"},
	{"code": "impostos_diferidos", "label": "Impostos diferidos", "notas": "16", "kind": "liab", "field": "bs_impostos_diferidos"},
	{"code": "prov_clientes", "label": "Provisões para Clientes de Cobrança Duvidosa", "notas": "17", "kind": "liab", "field": "bs_prov_clientes"},
	{"code": "prov_riscos", "label": "Provisões para outros riscos e encargos", "notas": "18", "kind": "liab", "field": "bs_prov_riscos"},
	{"code": "outros_passivos_nao_corr", "label": "Outros passivos não correntes", "notas": "19", "kind": "liab", "field": "bs_outros_passivos_nao_corr"},
	{"code": "total_pnc", "label": "TOTAL DO PASSIVO NÃO CORRENTE", "kind": "total", "members": ["emprestimos_mlp", "impostos_diferidos", "prov_clientes", "prov_riscos", "outros_passivos_nao_corr"], "bold": 1},
	{"code": "h_pc", "label": "Passivo corrente", "kind": "subheader"},
	{"code": "contas_pagar", "label": "Contas a pagar", "notas": "19", "kind": "liab", "field": "bs_contas_pagar"},
	{"code": "emprestimos_cp", "label": "Empréstimos de curto prazo", "notas": "20", "kind": "liab", "field": "bs_emprestimos_cp"},
	{"code": "parte_corr_mlp", "label": "Parte corrente de empréstimos a m/l prazo", "notas": "", "kind": "liab", "field": "bs_parte_corr_mlp"},
	{"code": "outros_passivos_corr", "label": "Outros passivos correntes", "notas": "21", "kind": "liab", "field": "bs_outros_passivos_corr"},
	{"code": "total_pc", "label": "TOTAL DO PASSIVO CORRENTE", "kind": "total", "members": ["contas_pagar", "emprestimos_cp", "parte_corr_mlp", "outros_passivos_corr"], "bold": 1},
	{"code": "total_cpp", "label": "TOTAL DO CAPITAL PRÓPRIO E PASSIVO", "kind": "total", "members": ["total_cp", "total_pnc", "total_pc"], "bold": 1, "strong": 1},
]

# Lines that are liabilities — a HIGHER balance is unfavorable (drives variation colour).
BS_LIABILITY_CODES = {
	"emprestimos_mlp", "impostos_diferidos", "prov_clientes", "prov_riscos", "outros_passivos_nao_corr",
	"total_pnc", "contas_pagar", "emprestimos_cp", "parte_corr_mlp", "outros_passivos_corr", "total_pc",
}

ANGOLA_BS_ACCOUNT_FIELDS = [
	"bs_imob_corp", "bs_imob_corp_amort", "bs_imob_incorp", "bs_imob_incorp_amort",
	"bs_investimentos", "bs_outros_ativos_fin", "bs_outros_ativos_nao_corr",
	"bs_existencias", "bs_contas_receber", "bs_disponibilidades", "bs_outros_ativos_corr",
	"bs_capital", "bs_prest_supl", "bs_reservas", "bs_res_transitados",
	"bs_emprestimos_mlp", "bs_impostos_diferidos", "bs_prov_clientes", "bs_prov_riscos", "bs_outros_passivos_nao_corr",
	"bs_contas_pagar", "bs_emprestimos_cp", "bs_parte_corr_mlp", "bs_outros_passivos_corr",
]

# Best-effort PGC-A mapping (ITEC chart). None = map manually.
ANGOLA_BS_STANDARD_NUMBERS = {
	"bs_imob_corp": "11",
	"bs_imob_corp_amort": None,
	"bs_imob_incorp": "12",
	"bs_imob_incorp_amort": None,
	"bs_investimentos": None,
	"bs_outros_ativos_fin": None,
	"bs_outros_ativos_nao_corr": None,
	"bs_existencias": "2",
	"bs_contas_receber": "31",
	"bs_disponibilidades": "4",
	"bs_outros_ativos_corr": None,
	"bs_capital": "5",
	"bs_prest_supl": None,
	"bs_reservas": None,
	"bs_res_transitados": "81",
	"bs_emprestimos_mlp": None,
	"bs_impostos_diferidos": "34",
	"bs_prov_clientes": None,
	"bs_prov_riscos": None,
	"bs_outros_passivos_nao_corr": None,
	"bs_contas_pagar": "32",
	"bs_emprestimos_cp": "33",
	"bs_parte_corr_mlp": None,
	"bs_outros_passivos_corr": "37",
}


@frappe.whitelist()
def automap_balance_sheet_accounts(overwrite=0):
	"""Fill each Balanço account field from its standard PGC-A number in the company's chart."""
	if not _can_manage_angola():
		frappe.throw(_("Only an Accounts / System Manager can map the accounts."), frappe.PermissionError)

	doc = frappe.get_single(ANGOLA_BS_DOCTYPE)
	company = doc.default_company or frappe.defaults.get_user_default("Company")
	if not company:
		frappe.throw(_("Set the Company first, then map the standard accounts."))

	overwrite = cint(overwrite)
	filled, not_found = [], []
	for field, number in ANGOLA_BS_STANDARD_NUMBERS.items():
		if not number:
			continue
		if doc.get(field) and not overwrite:
			continue
		account = frappe.db.get_value("Account", {"account_number": number, "company": company}, "name")
		if account:
			doc.set(field, account)
			filled.append(number)
		else:
			not_found.append(number)

	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {"company": company, "filled": sorted(filled), "not_found": sorted(not_found)}


@frappe.whitelist()
def get_balance_sheet_config():
	_assert_access()
	doc = frappe.get_single(ANGOLA_BS_DOCTYPE)
	mapped = sum(1 for f in ANGOLA_BS_ACCOUNT_FIELDS if doc.get(f))
	return {
		"enabled": cint(doc.enabled),
		"statement_title": doc.statement_title or ANGOLA_BS_TITLE,
		"default_company": doc.default_company or frappe.defaults.get_user_default("Company"),
		"default_fiscal_year": doc.default_fiscal_year,
		"mapped_accounts": mapped,
		"configured": 1 if mapped else 0,
		"can_manage": 1 if _can_manage_angola() else 0,
	}


def _pl_net_result(start, end):
	"""Resultados do Exercício = the P&L net result (res_liq_exercicio) for the period."""
	try:
		pl = frappe.get_single(ANGOLA_PL_DOCTYPE)
		vals = _compute_column(pl, start, end, set())
		return flt(vals.get("res_liq_exercicio", 0.0))
	except Exception:
		return 0.0


def _bs_line_values(line, doc, fy_start, end, missing):
	"""Return (bruto, amort, liquido) for one line; None means 'not applicable'.

	Balance-sheet account balances are CUMULATIVE as of `end` (start=None), so each
	account carries its opening from prior years. Only the Resultados do Exercício
	line uses the fiscal-year window (fy_start..end), being the year's net result.
	"""
	kind = line["kind"]

	if kind == "asset":
		acc = doc.get(line["field"])
		if not acc:
			return (0.0, 0.0, 0.0)
		cd, _root = _account_credit_debit(acc, None, end)
		if cd is None:
			missing.add(acc)
			return (0.0, 0.0, 0.0)
		liq = -cd  # debit - credit
		return (liq, 0.0, liq)

	if kind == "asset_dep":
		bruto = amort = 0.0
		gross = doc.get(line["field"])
		if gross:
			cd, _r = _account_credit_debit(gross, None, end)
			if cd is None:
				missing.add(gross)
			else:
				bruto = -cd  # debit - credit (gross cost)
		dep = doc.get(line.get("amort_field"))
		if dep:
			cd, _r = _account_credit_debit(dep, None, end)
			if cd is None:
				missing.add(dep)
			else:
				amort = cd  # credit - debit (accumulated depreciation, shown positive)
		return (bruto, amort, bruto - amort)

	if kind == "liab":
		acc = doc.get(line["field"])
		if not acc:
			return (None, None, 0.0)
		cd, _root = _account_credit_debit(acc, None, end)
		if cd is None:
			missing.add(acc)
			return (None, None, 0.0)
		return (None, None, cd)  # credit - debit

	if kind == "pl_result":
		return (None, None, _pl_net_result(fy_start, end))

	return (None, None, None)  # header / subheader


def _bs_total(members, results):
	bruto = amort = liquido = 0.0
	any_b = any_a = False
	for m in members:
		rb, ra, rl = results[m]
		if rb is not None:
			bruto += rb
			any_b = True
		if ra is not None:
			amort += ra
			any_a = True
		if rl is not None:
			liquido += rl
	return (bruto if any_b else None, amort if any_a else None, liquido)


def _bs_compute(doc, start, end, missing):
	results = {}
	for line in ANGOLA_BS:
		if line["kind"] == "total":
			results[line["code"]] = _bs_total(line["members"], results)
		else:
			results[line["code"]] = _bs_line_values(line, doc, start, end, missing)
	return results


@frappe.whitelist()
def get_angola_balance_sheet(fiscal_year=None, company=None):
	"""Compute the Balanço: current year (bruto/amort/líquido) + previous year (líquido)."""
	_assert_access()

	doc = frappe.get_single(ANGOLA_BS_DOCTYPE)
	company = company or doc.default_company or frappe.defaults.get_user_default("Company")
	if not company:
		company = frappe.db.get_value("Company", {}, "name")
	fiscal_year = fiscal_year or doc.default_fiscal_year
	if not fiscal_year:
		fy = frappe.get_all("Fiscal Year", fields=["name"], order_by="year_start_date desc", limit=1)
		fiscal_year = fy[0].name if fy else None
	if not fiscal_year:
		frappe.throw(_("No Fiscal Year found. Create one first."))

	start, end = _fiscal_year_range(fiscal_year)
	prev_start, prev_end = _prev_fiscal_year_range(start, end)
	currency = _company_currency(company)

	missing = set()
	cur = _bs_compute(doc, start, end, missing)
	prev = _bs_compute(doc, prev_start, prev_end, set())

	rows = []
	for line in ANGOLA_BS:
		cb, ca, cl = cur[line["code"]]
		_pb, _pa, pl = prev[line["code"]]
		is_header = line["kind"] in ("header", "subheader")
		# Liabilities: a higher balance is unfavorable; assets & equity: higher is favorable.
		pol = "good_down" if line["code"] in BS_LIABILITY_CODES else "good_up"
		var, pct, status = (None, None, None)
		if not is_header:
			var, pct, status = _variation(cl, pl, pol)
		drillable = 0
		if line["kind"] in ("asset", "liab") and doc.get(line["field"]):
			drillable = 1
		elif line["kind"] == "asset_dep" and (doc.get(line["field"]) or doc.get(line.get("amort_field"))):
			drillable = 1
		rows.append(
			{
				"row_code": line["code"],
				"label": line["label"],
				"notas": line.get("notas", ""),
				"kind": line["kind"],
				"is_header": 1 if is_header else 0,
				"bold": cint(line.get("bold")),
				"strong": cint(line.get("strong")),
				"bruto": None if is_header else cb,
				"amort": None if is_header else ca,
				"liquido": None if is_header else cl,
				"liquido_prev": None if is_header else pl,
				"variation": var,
				"variation_pct": pct,
				"status": status,
				"drillable": drillable,
			}
		)

	total_activo = cur["total_activo"][2]
	total_cpp = cur["total_cpp"][2]
	return {
		"title": doc.statement_title or ANGOLA_BS_TITLE,
		"company": company,
		"currency": currency,
		"fiscal_year": fiscal_year,
		"current_label": getdate(end).year if end else "",
		"previous_label": getdate(prev_end).year if prev_end else "",
		"rows": rows,
		"missing_accounts": sorted(missing),
		"total_activo": total_activo,
		"total_cpp": total_cpp,
		"balanced": abs(flt(total_activo) - flt(total_cpp)) < 1.0,
		"difference": flt(total_activo) - flt(total_cpp),
		"can_manage": 1 if _can_manage_angola() else 0,
	}


# --------------------------------------------------------------------------- #
# Settings modal endpoints (used by the in-app custom modal, not the doctype form)
# --------------------------------------------------------------------------- #
@frappe.whitelist()
def get_angola_pl_settings():
	"""Current account mappings for the P&L, for the settings modal."""
	_assert_access()
	doc = frappe.get_single(ANGOLA_PL_DOCTYPE)
	data = {
		"default_company": doc.default_company or frappe.defaults.get_user_default("Company"),
		"default_fiscal_year": doc.default_fiscal_year,
		"statement_title": doc.statement_title or ANGOLA_PL_TITLE,
		"can_manage": 1 if _can_manage_angola() else 0,
	}
	for f in ANGOLA_ACCOUNT_FIELDS:
		data[f] = doc.get(f)
	return data


@frappe.whitelist()
def save_angola_pl_settings(payload):
	"""Save the P&L account mappings from the settings modal."""
	if not _can_manage_angola():
		frappe.throw(_("Only an Accounts / System Manager can change these settings."), frappe.PermissionError)
	if isinstance(payload, str):
		payload = frappe.parse_json(payload)
	payload = payload or {}
	doc = frappe.get_single(ANGOLA_PL_DOCTYPE)
	for f in ["default_company", "default_fiscal_year"] + ANGOLA_ACCOUNT_FIELDS:
		if f in payload:
			doc.set(f, payload.get(f) or None)
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return get_angola_pl_settings()


@frappe.whitelist()
def get_balance_sheet_settings():
	"""Current account mappings for the Balanço, for the settings modal."""
	_assert_access()
	doc = frappe.get_single(ANGOLA_BS_DOCTYPE)
	data = {
		"default_company": doc.default_company or frappe.defaults.get_user_default("Company"),
		"default_fiscal_year": doc.default_fiscal_year,
		"statement_title": doc.statement_title or ANGOLA_BS_TITLE,
		"can_manage": 1 if _can_manage_angola() else 0,
	}
	for f in ANGOLA_BS_ACCOUNT_FIELDS:
		data[f] = doc.get(f)
	return data


@frappe.whitelist()
def save_balance_sheet_settings(payload):
	"""Save the Balanço account mappings from the settings modal."""
	if not _can_manage_angola():
		frappe.throw(_("Only an Accounts / System Manager can change these settings."), frappe.PermissionError)
	if isinstance(payload, str):
		payload = frappe.parse_json(payload)
	payload = payload or {}
	doc = frappe.get_single(ANGOLA_BS_DOCTYPE)
	for f in ["default_company", "default_fiscal_year"] + ANGOLA_BS_ACCOUNT_FIELDS:
		if f in payload:
			doc.set(f, payload.get(f) or None)
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return get_balance_sheet_settings()


@frappe.whitelist()
def resolve_standard_accounts(report, company):
	"""Resolve standard PGC-A numbers to accounts in the company (WITHOUT saving).
	Used by the modal's 'Auto-fill' button to populate fields for review."""
	_assert_access()
	mapping = ANGOLA_STANDARD_NUMBERS if report == "pl" else ANGOLA_BS_STANDARD_NUMBERS
	accounts, not_found = {}, []
	for field, number in mapping.items():
		if not number:
			continue
		account = frappe.db.get_value("Account", {"account_number": number, "company": company}, "name")
		if account:
			accounts[field] = account
		else:
			not_found.append(number)
	return {"accounts": accounts, "not_found": sorted(not_found)}


# --------------------------------------------------------------------------- #
# Drill-down: expand a report line into its child accounts (recursively)
# --------------------------------------------------------------------------- #
def _children_of(account, company):
	"""Immediate child accounts of a group account, ordered by number."""
	if not account:
		return []
	return frappe.get_all(
		"Account",
		filters={"parent_account": account, "company": company},
		pluck="name",
		order_by="account_number, account_name",
	)


def _node_value(account, mode, start, end):
	"""Presented value of one account's sub-tree.

	mode 'cd'  -> credit - debit (income positive, expense negative) — for P&L net lines.
	mode 'magnitude' -> natural positive by root type (income/liab/equity = credit-debit,
	                    asset/expense = debit-credit) — everything else.
	"""
	cd, root = _account_credit_debit(account, start, end)
	if cd is None:
		return 0.0
	if mode == "cd":
		return cd
	return cd if root in ("Income", "Liability", "Equity") else -cd


def _drill_nodes(accounts, mode, polarity, start, end, prev_start, prev_end):
	rows = []
	for acc in accounts:
		info = frappe.db.get_value(
			"Account", acc, ["account_number", "account_name", "is_group"], as_dict=True
		)
		if not info:
			continue
		cur_v = _node_value(acc, mode, start, end)
		prev_v = _node_value(acc, mode, prev_start, prev_end)
		var, pct, status = _variation(cur_v, prev_v, polarity)
		rows.append(
			{
				"account": acc,
				"number": info.account_number or "",
				"name": info.account_name or acc,
				"is_group": cint(info.is_group),
				"current": cur_v,
				"previous": prev_v,
				"variation": var,
				"variation_pct": pct,
				"status": status,
			}
		)
	return rows


def _drill_context(doc, fiscal_year, company):
	company = company or doc.default_company or frappe.defaults.get_user_default("Company")
	if not company:
		company = frappe.db.get_value("Company", {}, "name")
	fiscal_year = fiscal_year or doc.default_fiscal_year
	if not fiscal_year:
		fy = frappe.get_all("Fiscal Year", fields=["name"], order_by="year_start_date desc", limit=1)
		fiscal_year = fy[0].name if fy else None
	start, end = _fiscal_year_range(fiscal_year)
	prev_start, prev_end = _prev_fiscal_year_range(start, end)
	return company, start, end, prev_start, prev_end


@frappe.whitelist()
def drill_income_statement(row_code, account=None, fiscal_year=None, company=None):
	"""Children of a P&L line's account (or of a given account, for deeper levels)."""
	_assert_access()
	line = next((l for l in ANGOLA_STATEMENT if l["code"] == row_code), None)
	if not line or line["kind"] == "formula":
		return {"rows": []}

	doc = frappe.get_single(ANGOLA_PL_DOCTYPE)
	company, start, end, prev_start, prev_end = _drill_context(doc, fiscal_year, company)
	mode = "cd" if line["kind"] == "net" else "magnitude"
	polarity = "good_down" if row_code in PL_COST_CODES else "good_up"

	if account:
		accounts = _children_of(account, company)
	elif line["kind"] == "magnitude":
		accounts = _children_of(doc.get(line["field"]), company)
	else:  # net — first level shows the mapped accounts themselves
		accounts = [doc.get(f) for f in line["fields"] if doc.get(f)]

	return {"rows": _drill_nodes(accounts, mode, polarity, start, end, prev_start, prev_end)}


@frappe.whitelist()
def drill_balance_sheet(row_code, account=None, fiscal_year=None, company=None):
	"""Children of a Balanço line's account (or of a given account, for deeper levels)."""
	_assert_access()
	line = next((l for l in ANGOLA_BS if l["code"] == row_code), None)
	if not line or line["kind"] in ("total", "header", "subheader", "pl_result"):
		return {"rows": []}

	doc = frappe.get_single(ANGOLA_BS_DOCTYPE)
	company, start, end, prev_start, prev_end = _drill_context(doc, fiscal_year, company)
	polarity = "good_down" if row_code in BS_LIABILITY_CODES else "good_up"

	if account:
		accounts = _children_of(account, company)
	elif line["kind"] == "asset_dep":
		accounts = [a for a in (doc.get(line["field"]), doc.get(line.get("amort_field"))) if a]
	else:  # asset / liab — first level shows the mapped account's children
		accounts = _children_of(doc.get(line["field"]), company)

	# Balance-sheet balances are cumulative (opening carried forward): start = None.
	return {"rows": _drill_nodes(accounts, "magnitude", polarity, None, end, None, prev_end)}


# --------------------------------------------------------------------------- #
# Payables (supplier balances) — mirror of the receivables endpoints
# --------------------------------------------------------------------------- #
@frappe.whitelist()
def get_supplier_balance(as_on_date=None, company=None, only_overdue=0):
	"""Supplier payables with an aging breakdown (current / 1-30 / 31-60 / 61-90 / 90+).

	Derived from submitted Purchase Invoices with an outstanding balance. Amounts
	are converted to company currency via the invoice conversion rate.
	"""
	_assert_access()
	as_on = getdate(as_on_date) if as_on_date else getdate(today())
	currency = _company_currency(company)

	conds = ["pi.docstatus = 1", "pi.outstanding_amount > 0"]
	params = {"as_on": as_on}
	if company:
		conds.append("pi.company = %(company)s")
		params["company"] = company
	if cint(only_overdue):
		conds.append("COALESCE(pi.due_date, pi.posting_date) < %(as_on)s")
	where = " AND ".join(conds)

	rows = frappe.db.sql(
		"""
		SELECT
			supplier,
			MAX(supplier_name) AS supplier_name,
			COALESCE(SUM(out_base), 0) AS total_outstanding,
			COALESCE(SUM(CASE WHEN days <= 0 THEN out_base ELSE 0 END), 0) AS current_amt,
			COALESCE(SUM(CASE WHEN days BETWEEN 1 AND 30 THEN out_base ELSE 0 END), 0) AS b1_30,
			COALESCE(SUM(CASE WHEN days BETWEEN 31 AND 60 THEN out_base ELSE 0 END), 0) AS b31_60,
			COALESCE(SUM(CASE WHEN days BETWEEN 61 AND 90 THEN out_base ELSE 0 END), 0) AS b61_90,
			COALESCE(SUM(CASE WHEN days > 90 THEN out_base ELSE 0 END), 0) AS b90_plus,
			COUNT(*) AS invoice_count
		FROM (
			SELECT
				pi.supplier AS supplier,
				COALESCE(pi.supplier_name, pi.supplier) AS supplier_name,
				pi.outstanding_amount * COALESCE(pi.conversion_rate, 1) AS out_base,
				DATEDIFF(%(as_on)s, COALESCE(pi.due_date, pi.posting_date)) AS days
			FROM `tabPurchase Invoice` pi
			WHERE {where}
		) t
		GROUP BY supplier
		ORDER BY total_outstanding DESC
		""".format(where=where),
		params,
		as_dict=True,
	)

	# Real supplier balance from the GL (credit - debit for a payable).
	suppliers = [r.supplier for r in rows if r.supplier]
	balances = {}
	if suppliers:
		gl_conds = [
			"gle.party_type = 'Supplier'",
			"gle.is_cancelled = 0",
			"gle.posting_date <= %(as_on)s",
			"gle.party IN %(suppliers)s",
		]
		gl_params = {"as_on": as_on, "suppliers": tuple(suppliers)}
		if company:
			gl_conds.append("gle.company = %(company)s")
			gl_params["company"] = company
		gl_rows = frappe.db.sql(
			"""
			SELECT gle.party AS supplier, COALESCE(SUM(gle.credit - gle.debit), 0) AS balance
			FROM `tabGL Entry` gle
			WHERE {gl_where}
			GROUP BY gle.party
			""".format(gl_where=" AND ".join(gl_conds)),
			gl_params,
			as_dict=True,
		)
		balances = {b.supplier: flt(b.balance) for b in gl_rows}

	for r in rows:
		r["balance"] = balances.get(r.supplier, 0.0)

	totals = {
		"total_outstanding": sum(flt(r.total_outstanding) for r in rows),
		"balance": sum(flt(r.balance) for r in rows),
		"current_amt": sum(flt(r.current_amt) for r in rows),
		"b1_30": sum(flt(r.b1_30) for r in rows),
		"b31_60": sum(flt(r.b31_60) for r in rows),
		"b61_90": sum(flt(r.b61_90) for r in rows),
		"b90_plus": sum(flt(r.b90_plus) for r in rows),
	}

	return {"currency": currency, "as_on": str(as_on), "rows": rows, "totals": totals}


@frappe.whitelist()
def get_supplier_open_invoices(supplier, as_on_date=None, company=None):
	"""Open (outstanding) purchase invoices for one supplier - payables drill-down."""
	_assert_access()
	as_on = getdate(as_on_date) if as_on_date else getdate(today())
	currency = _company_currency(company)

	conds = ["pi.docstatus = 1", "pi.outstanding_amount > 0", "pi.supplier = %(supplier)s"]
	params = {"supplier": supplier, "as_on": as_on}
	if company:
		conds.append("pi.company = %(company)s")
		params["company"] = company
	where = " AND ".join(conds)

	rows = frappe.db.sql(
		"""
		SELECT
			pi.name AS invoice,
			pi.bill_no AS bill_no,
			pi.posting_date AS posting_date,
			pi.due_date AS due_date,
			pi.status AS status,
			pi.grand_total * COALESCE(pi.conversion_rate, 1) AS grand_total,
			pi.outstanding_amount * COALESCE(pi.conversion_rate, 1) AS outstanding,
			DATEDIFF(%(as_on)s, COALESCE(pi.due_date, pi.posting_date)) AS days_overdue
		FROM `tabPurchase Invoice` pi
		WHERE {where}
		ORDER BY pi.posting_date
		""".format(where=where),
		params,
		as_dict=True,
	)

	return {"currency": currency, "rows": rows}


# --------------------------------------------------------------------------- #
# Sales activity report — by transaction (expand to items) or by item (expand to
# transactions). Filters: date range, branch, customer, customer group.
# --------------------------------------------------------------------------- #
def _sales_activity_filters(from_date, to_date, company, branch, customer, customer_group):
	conds = ["si.docstatus = 1"]
	params = {}
	if from_date:
		conds.append("si.posting_date >= %(from_date)s")
		params["from_date"] = getdate(from_date)
	if to_date:
		conds.append("si.posting_date <= %(to_date)s")
		params["to_date"] = getdate(to_date)
	if company:
		conds.append("si.company = %(company)s")
		params["company"] = company
	if branch:
		conds.append("si.branch = %(branch)s")
		params["branch"] = branch
	if customer:
		conds.append("si.customer = %(customer)s")
		params["customer"] = customer
	if customer_group:
		conds.append("si.customer_group = %(customer_group)s")
		params["customer_group"] = customer_group
	return conds, params


@frappe.whitelist()
def get_sales_branches():
	"""Branches actually used on Sales Invoices (for the filter)."""
	_assert_access()
	rows = frappe.db.sql(
		"""
		SELECT DISTINCT branch FROM `tabSales Invoice`
		WHERE docstatus = 1 AND IFNULL(branch, '') <> ''
		ORDER BY branch
		"""
	)
	return [r[0] for r in rows]


@frappe.whitelist()
def get_customer_groups():
	"""Customer groups for the filter."""
	_assert_access()
	return frappe.get_all("Customer Group", filters={"is_group": 0}, order_by="name", pluck="name")


# Grouped row sets the report pages through. Each mode is one grouped SELECT;
# search, column filters, sorting, paging and totals are applied on top of it
# in SQL, so the browser only ever receives one page of rows.
SALES_ACTIVITY_PAGE_MAX = 500
SALES_ACTIVITY_PRINT_MAX = 5000
SALES_ACTIVITY_DETAIL_MAX = 500

# column id -> type ("text" | "num" | "money"); also the sort/filter whitelist.
SALES_ACTIVITY_COLS = {
	"transaction": {
		"invoice": "text", "posting_date": "text", "customer_name": "text",
		"customer_group": "text", "branch": "text",
		"qty": "num", "net_amount": "money", "grand_total": "money",
	},
	"item": {
		"item_code": "text", "item_name": "text", "item_group": "text",
		"last_date": "text", "customers": "text",
		"invoice_count": "num", "qty": "num", "net_amount": "money",
	},
}
SALES_ACTIVITY_SEARCH = {
	"transaction": ("invoice", "customer_name"),
	"item": ("item_code", "item_name"),
}
SALES_ACTIVITY_DEFAULT_ORDER = {
	"transaction": "t.posting_date DESC, t.invoice DESC",
	"item": "t.net_amount DESC, t.item_code ASC",
}
SALES_ACTIVITY_KEY = {"transaction": "invoice", "item": "item_code"}

_NUM_OP = re.compile(r"^(>=|<=|>|<|=)?\s*(-?[\d.,]+)$")
_NUM_RANGE = re.compile(r"^(-?[\d.,]+)\s*-\s*(-?[\d.,]+)$")


def _sales_activity_grouped_sql(group_by, where):
	if group_by == "item":
		return """
			SELECT
				sii.item_code AS item_code,
				MAX(COALESCE(sii.item_name, sii.item_code)) AS item_name,
				COALESCE(NULLIF(sii.item_group, ''), 'Not Set') AS item_group,
				COALESCE(SUM(sii.qty), 0) AS qty,
				COALESCE(SUM(sii.base_net_amount), 0) AS net_amount,
				COUNT(DISTINCT si.name) AS invoice_count,
				COUNT(DISTINCT si.customer) AS customer_count,
				GROUP_CONCAT(DISTINCT COALESCE(si.customer_name, si.customer) SEPARATOR ', ') AS customers,
				MIN(si.posting_date) AS first_date,
				MAX(si.posting_date) AS last_date
			FROM `tabSales Invoice Item` sii
			INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
			WHERE {where}
			GROUP BY sii.item_code, COALESCE(NULLIF(sii.item_group, ''), 'Not Set')
		""".format(where=where)
	return """
		SELECT
			si.name AS invoice,
			si.posting_date AS posting_date,
			si.customer AS customer,
			COALESCE(si.customer_name, si.customer) AS customer_name,
			COALESCE(NULLIF(si.customer_group, ''), 'Not Set') AS customer_group,
			COALESCE(NULLIF(si.branch, ''), 'Not Set') AS branch,
			si.status AS status,
			si.is_return AS is_return,
			COALESCE(SUM(sii.qty), 0) AS qty,
			COALESCE(SUM(sii.base_net_amount), 0) AS net_amount,
			MAX(si.base_grand_total) AS grand_total,
			COUNT(sii.name) AS item_count
		FROM `tabSales Invoice` si
		INNER JOIN `tabSales Invoice Item` sii ON sii.parent = si.name
		WHERE {where}
		GROUP BY si.name
	""".format(where=where)


def _like_escape(value):
	return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _num_filter(raw):
	"""'>100', '<=5', '=3', '7' -> (op, n); '100-200' -> ("range", (a, b)); else None."""
	s = (raw or "").strip()
	if not s:
		return None
	num = lambda x: flt(re.sub(r"[, ]", "", x))
	m = _NUM_OP.match(s)
	if m:
		return m.group(1) or "=", num(m.group(2))
	m = _NUM_RANGE.match(s)
	if m:
		return "range", (num(m.group(1)), num(m.group(2)))
	return None


def _sales_activity_outer_filters(group_by, search, column_filters, params):
	"""WHERE conditions on the grouped rows (alias t) for search + per-column filters."""
	cols = SALES_ACTIVITY_COLS[group_by]
	conds = []
	term = (search or "").strip()
	if term:
		params["ii_search"] = "%" + _like_escape(term) + "%"
		conds.append("(" + " OR ".join(
			"COALESCE(t.`{0}`, '') LIKE %(ii_search)s".format(c) for c in SALES_ACTIVITY_SEARCH[group_by]
		) + ")")

	if isinstance(column_filters, str):
		column_filters = frappe.parse_json(column_filters) if column_filters.strip() else {}
	for i, (col, raw) in enumerate((column_filters or {}).items()):
		ctype = cols.get(col)
		raw = (str(raw) if raw is not None else "").strip()
		if not ctype or not raw:
			continue
		p = "ii_cf%d" % i
		if ctype == "text":
			params[p] = "%" + _like_escape(raw) + "%"
			conds.append("CAST(COALESCE(t.`{0}`, '') AS CHAR) LIKE %({1})s".format(col, p))
			continue
		parsed = _num_filter(raw)
		if not parsed:
			continue  # unparseable numeric filter is ignored, same as before
		op, value = parsed
		col_sql = "t.`%s`" % col
		if op == "range":
			params[p + "_a"], params[p + "_b"] = value
			conds.append("{0} BETWEEN %({1}_a)s AND %({1}_b)s".format(col_sql, p))
		elif op == "=":
			params[p] = value
			conds.append("ABS({0} - %({1})s) < 0.005".format(col_sql, p))
		else:
			params[p] = value
			conds.append("{0} {1} %({2})s".format(col_sql, op, p))
	return conds


def _sales_activity_query(from_date, to_date, company, branch, customer, customer_group,
                          group_by, search, column_filters, sort_col, sort_dir):
	group_by = "item" if (group_by or "").lower() == "item" else "transaction"
	conds, params = _sales_activity_filters(from_date, to_date, company, branch, customer, customer_group)
	base_where = " AND ".join(conds)
	grouped = _sales_activity_grouped_sql(group_by, base_where)
	outer = _sales_activity_outer_filters(group_by, search, column_filters, params)
	outer_where = ("WHERE " + " AND ".join(outer)) if outer else ""

	if sort_col in SALES_ACTIVITY_COLS[group_by]:
		direction = "ASC" if (sort_dir or "").lower() == "asc" else "DESC"
		order = "t.`{0}` {1}, t.`{2}` ASC".format(sort_col, direction, SALES_ACTIVITY_KEY[group_by])
	else:
		order = SALES_ACTIVITY_DEFAULT_ORDER[group_by]
	return frappe._dict(
		group_by=group_by, base_where=base_where, grouped=grouped, outer_where=outer_where,
		order=order, params=params, filtered=bool(outer),
	)


def _sales_activity_totals(group_by, grouped, outer_where, params):
	row = frappe.db.sql(
		"""
		SELECT COUNT(*) AS cnt, COALESCE(SUM(t.qty), 0) AS qty,
			COALESCE(SUM(t.net_amount), 0) AS net_amount,
			{gt} AS grand_total, {ic} AS invoice_count
		FROM ({grouped}) t {outer_where}
		""".format(
			grouped=grouped, outer_where=outer_where,
			gt="COALESCE(SUM(t.grand_total), 0)" if group_by == "transaction" else "NULL",
			ic="COALESCE(SUM(t.invoice_count), 0)" if group_by == "item" else "NULL",
		),
		params,
		as_dict=True,
	)[0]
	return {
		"qty": flt(row.qty),
		"net_amount": flt(row.net_amount),
		"grand_total": flt(row.grand_total) if group_by == "transaction" else None,
		"invoice_count": cint(row.invoice_count) if group_by == "item" else None,
		"count": cint(row.cnt),
	}


def _sales_activity_rows(q, limit=None, offset=0):
	sql = "SELECT t.* FROM ({grouped}) t {outer_where} ORDER BY {order}".format(**q)
	if limit is not None:
		sql += " LIMIT %d OFFSET %d" % (cint(limit), cint(offset))
	return frappe.db.sql(sql, q.params, as_dict=True)


# Detail lines under each grouped row: the items of an invoice, or the invoice lines of an item.
# (fieldname, export label, type) -- the labels name the Excel columns when details are included.
SALES_ACTIVITY_DETAIL_COLS = {
	"transaction": [
		("item_code", "Item Code", "text"), ("item_name", "Item Description", "text"),
		("item_group", "Item Group", "text"), ("warehouse", "Warehouse", "text"),
		("qty", "Line Qty", "num"), ("rate", "Line Rate", "money"), ("net_amount", "Line Net Amount", "money"),
	],
	"item": [
		("invoice", "Invoice", "text"), ("posting_date", "Invoice Date", "text"),
		("customer_name", "Invoice Customer", "text"), ("branch", "Branch", "text"),
		("qty", "Line Qty", "num"), ("rate", "Line Rate", "money"), ("net_amount", "Line Net Amount", "money"),
	],
}
# Parent text columns repeated on detail rows in Excel, so filtering a column keeps the lines.
SALES_ACTIVITY_DETAIL_REPEAT = {
	"transaction": ("invoice", "posting_date", "customer_name", "customer_group", "branch"),
	"item": ("item_code", "item_name", "item_group"),
}
SALES_ACTIVITY_SCREEN_DETAIL = 25  # latest lines per item shown inline on screen
_ITEM_GROUP_SQL = "COALESCE(NULLIF(sii.item_group, ''), 'Not Set')"


def _sales_activity_row_key(group_by, row):
	"""Key of a grouped row in the dict _sales_activity_details returns. Item rows are
	grouped by code AND item group, so an item sold under two groups is two rows."""
	if group_by == "item":
		return (row.get("item_code"), row.get("item_group"))
	return row.get("invoice")


def _attach_details(group_by, rows, details):
	for r in rows:
		found = details.get(_sales_activity_row_key(group_by, r)) or {}
		r["details"] = found.get("rows", [])
		r["details_total"] = found.get("total", 0)


def _sales_activity_details(group_by, base_where, params, keys=None, per_key_limit=None):
	"""{row key: {"rows": [...], "total": n}} for the given invoices / item codes (None = every
	one in the filters); row keys as _sales_activity_row_key builds them.

	Transaction mode returns every item of each invoice (in idx order). Item mode returns the
	newest invoice lines first, at most `per_key_limit` per item, with the full count in total.
	"""
	params = dict(params)
	where = base_where
	if keys is not None:
		keys = [k for k in keys if k]
		if not keys:
			return {}
		params["ii_keys"] = tuple(keys)
		where += " AND {0} IN %(ii_keys)s".format("sii.parent" if group_by == "transaction" else "sii.item_code")

	if group_by == "transaction":
		rows = frappe.db.sql(
			"""
			SELECT
				sii.parent AS parent_key,
				sii.item_code AS item_code,
				COALESCE(sii.item_name, sii.item_code) AS item_name,
				COALESCE(NULLIF(sii.item_group, ''), 'Not Set') AS item_group,
				sii.qty AS qty,
				sii.base_net_rate AS rate,
				sii.base_net_amount AS net_amount,
				sii.warehouse AS warehouse
			FROM `tabSales Invoice Item` sii
			INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
			WHERE {where}
			ORDER BY sii.parent, sii.idx
			""".format(where=where),
			params,
			as_dict=True,
		)
	else:
		line_sql = """
			SELECT
				sii.item_code AS parent_key,
				{item_group} AS parent_group,
				si.name AS invoice,
				si.posting_date AS posting_date,
				COALESCE(si.customer_name, si.customer) AS customer_name,
				COALESCE(NULLIF(si.branch, ''), 'Not Set') AS branch,
				sii.qty AS qty,
				sii.base_net_rate AS rate,
				sii.base_net_amount AS net_amount{window}
			FROM `tabSales Invoice Item` sii
			INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
			WHERE {where}
		""".replace("{item_group}", _ITEM_GROUP_SQL)
		if per_key_limit:
			sql = """
				SELECT * FROM ({lines}) x WHERE x.ii_rn <= {limit}
				ORDER BY x.parent_key, x.parent_group, x.ii_rn
			""".format(
				lines=line_sql.format(where=where, window=""",
				ROW_NUMBER() OVER (PARTITION BY sii.item_code, {g}
					ORDER BY si.posting_date DESC, si.name DESC, sii.idx) AS ii_rn,
				COUNT(*) OVER (PARTITION BY sii.item_code, {g}) AS ii_cnt""".format(g=_ITEM_GROUP_SQL)),
				limit=cint(per_key_limit),
			)
		else:
			sql = line_sql.format(where=where, window="") + \
				" ORDER BY sii.item_code, si.posting_date DESC, si.name DESC, sii.idx"
		rows = frappe.db.sql(sql, params, as_dict=True)

	out = {}
	for r in rows:
		key = r.pop("parent_key")
		if group_by == "item":
			key = (key, r.pop("parent_group"))
		count = r.pop("ii_cnt", None)
		r.pop("ii_rn", None)
		bucket = out.setdefault(key, {"rows": [], "total": 0})
		bucket["rows"].append(r)
		bucket["total"] = cint(count) if count is not None else len(bucket["rows"])
	return out


@frappe.whitelist()
def get_sales_activity(from_date=None, to_date=None, company=None, branch=None,
                       customer=None, customer_group=None, group_by=None,
                       search=None, column_filters=None, sort_col=None, sort_dir=None,
                       start=0, page_length=100, with_kpis=1, with_details=0):
	"""One page of sales rows grouped by transaction (invoice) or by item.

	`totals` cover every row matching search + column filters (the table footer);
	`kpis` cover every row matching the top filters only (the KPI cards);
	with_details=1 adds each row's lines as row.details (+ row.details_total).
	"""
	_assert_access()
	currency = _company_currency(company)
	q = _sales_activity_query(
		from_date, to_date, company, branch, customer, customer_group,
		group_by, search, column_filters, sort_col, sort_dir,
	)
	page_length = min(max(cint(page_length) or 100, 1), SALES_ACTIVITY_PAGE_MAX)
	start = max(cint(start), 0)

	totals = _sales_activity_totals(q.group_by, q.grouped, q.outer_where, q.params)
	if start >= totals["count"] and totals["count"]:
		start = ((totals["count"] - 1) // page_length) * page_length

	rows = _sales_activity_rows(q, limit=page_length, offset=start)

	kpis = None
	if cint(with_kpis):
		kpis = _sales_activity_totals(q.group_by, q.grouped, "", q.params) if q.filtered else totals

	if cint(with_details):
		key = SALES_ACTIVITY_KEY[q.group_by]
		_attach_details(q.group_by, rows, _sales_activity_details(
			q.group_by, q.base_where, q.params, keys=list({r.get(key) for r in rows}),
			per_key_limit=SALES_ACTIVITY_SCREEN_DETAIL if q.group_by == "item" else None,
		))

	return {
		"currency": currency, "group_by": q.group_by, "rows": rows,
		"totals": totals, "kpis": kpis,
		"start": start, "page_length": page_length,
		# kept for older clients
		"total_count": totals["count"],
	}


@frappe.whitelist()
def get_sales_activity_all(from_date=None, to_date=None, company=None, branch=None,
                           customer=None, customer_group=None, group_by=None,
                           search=None, column_filters=None, sort_col=None, sort_dir=None,
                           with_details=0):
	"""Every filtered row (for Print), refused past SALES_ACTIVITY_PRINT_MAX printed lines
	(grouped rows plus, with_details=1, their detail lines)."""
	_assert_access()
	q = _sales_activity_query(
		from_date, to_date, company, branch, customer, customer_group,
		group_by, search, column_filters, sort_col, sort_dir,
	)
	too_many = {"too_many": 1, "max": SALES_ACTIVITY_PRINT_MAX, "rows": []}
	rows = _sales_activity_rows(q, limit=SALES_ACTIVITY_PRINT_MAX + 1)
	if len(rows) > SALES_ACTIVITY_PRINT_MAX:
		return too_many

	if cint(with_details):
		key = SALES_ACTIVITY_KEY[q.group_by]
		_attach_details(q.group_by, rows, _sales_activity_details(
			q.group_by, q.base_where, q.params, keys=list({r.get(key) for r in rows})))
		if len(rows) + sum(len(r["details"]) for r in rows) > SALES_ACTIVITY_PRINT_MAX:
			return too_many
	return {"too_many": 0, "max": SALES_ACTIVITY_PRINT_MAX, "rows": rows}


@frappe.whitelist()
def export_sales_activity_xlsx(columns, from_date=None, to_date=None, company=None, branch=None,
                               customer=None, customer_group=None, group_by=None,
                               search=None, column_filters=None, sort_col=None, sort_dir=None,
                               with_details=0):
	"""Excel of every filtered row, built here so the browser never holds the full set.

	`columns` is the [{id, label}] list the page shows (ids are checked against the whitelist).
	With with_details=1 each row is followed by its detail lines: a "Row" column tells them
	apart, the detail fields get their own columns, and the parent's numbers stay blank on
	detail lines so summing a column never double counts.
	"""
	_assert_access()
	q = _sales_activity_query(
		from_date, to_date, company, branch, customer, customer_group,
		group_by, search, column_filters, sort_col, sort_dir,
	)
	if isinstance(columns, str):
		columns = frappe.parse_json(columns)
	allowed = SALES_ACTIVITY_COLS[q.group_by]
	columns = [c for c in (columns or []) if c.get("id") in allowed]
	if not columns:
		frappe.throw(_("No columns to export."))

	def cell(value, ctype):
		return flt(value) if ctype != "text" else ("" if value is None else str(value))

	rows = _sales_activity_rows(q)
	header = [c.get("label") or c["id"] for c in columns]
	title = "Sales by Item" if q.group_by == "item" else "Sales by Transaction"

	if not cint(with_details):
		data = [[cell(r.get(c["id"]), allowed[c["id"]]) for c in columns] for r in rows]
		return export_table_xlsx(title, header, data)

	# Every detail line in the filters (one query), kept only for the exported rows.
	details = _sales_activity_details(q.group_by, q.base_where, q.params)
	dcols = SALES_ACTIVITY_DETAIL_COLS[q.group_by]
	repeat = SALES_ACTIVITY_DETAIL_REPEAT[q.group_by]
	parent_kind, line_kind = ("Item", "Invoice line") if q.group_by == "item" else ("Invoice", "Item")
	blank_detail = [""] * len(dcols)

	data = []
	for r in rows:
		data.append([parent_kind] + [cell(r.get(c["id"]), allowed[c["id"]]) for c in columns] + blank_detail)
		for d in (details.get(_sales_activity_row_key(q.group_by, r)) or {}).get("rows", []):
			parent_part = [
				cell(r.get(c["id"]), "text") if c["id"] in repeat else ""
				for c in columns
			]
			data.append([line_kind] + parent_part + [cell(d.get(f), t) for f, _l, t in dcols])
	title += " with " + ("Transactions" if q.group_by == "item" else "Items")
	return export_table_xlsx(title, ["Row"] + header + [l for _f, l, _t in dcols], data)


@frappe.whitelist()
def get_sales_activity_detail(group_by, key, from_date=None, to_date=None, company=None,
                              branch=None, customer=None, customer_group=None, item_group=None):
	"""Drill-down: items of an invoice, or transactions for an item (newest first, capped)."""
	_assert_access()
	group_by = "item" if (group_by or "").lower() == "item" else "transaction"
	currency = _company_currency(company)
	if group_by == "item":
		conds, params = _sales_activity_filters(from_date, to_date, company, branch, customer, customer_group)
		where = " AND ".join(conds)
	else:
		# an invoice's items regardless of the report filters
		where, params = "1=1", {}
	details = _sales_activity_details(
		group_by, where, params, keys=[key],
		per_key_limit=SALES_ACTIVITY_DETAIL_MAX if group_by == "item" else None,
	)
	if group_by == "item":
		# item_group given -> that row only; older clients send just the code -> first group found
		found = details.get((key, item_group)) if item_group else next(iter(details.values()), None)
	else:
		found = details.get(key)
	found = found or {"rows": [], "total": 0}
	return {"currency": currency, "group_by": group_by, "rows": found["rows"], "total": found["total"]}


@frappe.whitelist()
def export_table_xlsx(title, columns, rows):
	"""Build an .xlsx from a header list + row matrix. Returns {filename, content(b64)}."""
	_assert_access()
	import base64
	from frappe.utils.xlsxutils import make_xlsx

	if isinstance(columns, str):
		columns = frappe.parse_json(columns)
	if isinstance(rows, str):
		rows = frappe.parse_json(rows)
	columns = columns or []
	rows = rows or []

	data = [[str(c) for c in columns]] + [list(r) for r in rows]
	sheet = (title or "Export")[:31] or "Export"
	xlsx = make_xlsx(data, sheet)

	safe = "".join(ch for ch in (title or "export") if ch.isalnum() or ch in " -_").strip() or "export"
	return {
		"filename": "%s.xlsx" % safe.replace(" ", "_"),
		"content": base64.b64encode(xlsx.getvalue()).decode("utf-8"),
	}


# --------------------------------------------------------------------------- #
# Angola cash flow — Demonstração de Fluxos de Caixa (direct method)
# --------------------------------------------------------------------------- #
#
# Same pattern as the income statement / balance sheet: the structure, labels,
# footnotes and formulas are fixed here in code; only the account per line is
# configured (searchable Link fields on the settings doctype).
#
# Line kinds:
#   flow        : movement of the mapped account over the fiscal year (natural
#                 positive by root type). Payment lines are subtracted by formula.
#   cash_open   : cumulative cash balance the day BEFORE the year starts.
#   cash_close  : cumulative cash balance at the year end.
#   formula     : arithmetic over other rows.
#   header / subheader : section titles only.

ANGOLA_CF_DOCTYPE = "Isoft Angola Cash Flow Settings"
ANGOLA_CF_TITLE = "Demonstração de Fluxos de Caixa"

ANGOLA_CF = [
	{"code": "h_op", "label": "Fluxo de caixa das atividades operacionais – método directo", "kind": "header"},
	{"code": "receb_clientes", "label": "Recebimentos de clientes", "notas": "45", "kind": "flow", "field": "cf_receb_clientes"},
	{"code": "pag_fornecedores", "label": "Pagamentos a fornecedores", "notas": "", "kind": "flow", "field": "cf_pag_fornecedores"},
	{"code": "pag_pessoal", "label": "Pagamentos ao pessoal", "notas": "", "kind": "flow", "field": "cf_pag_pessoal"},
	{"code": "caixa_operacoes", "label": "Caixa gerada pelas operações", "notas": "", "kind": "formula",
	 "expr": "receb_clientes - pag_fornecedores - pag_pessoal", "bold": 1},
	{"code": "imposto_rendimento", "label": "Pagamentos/recebimentos de imposto sobre o rendimento", "notas": "", "kind": "flow", "field": "cf_imposto_rendimento"},
	{"code": "outro_receb_pag", "label": "Outro recebimento/pagamento", "notas": "", "kind": "flow", "field": "cf_outro_receb_pag"},
	{"code": "fluxo_operacional", "label": "Fluxos de caixa das atividades operacionais", "notas": "", "kind": "formula",
	 "expr": "caixa_operacoes + imposto_rendimento + outro_receb_pag", "bold": 1, "strong": 1},

	{"code": "h_inv", "label": "Fluxos de caixa das atividades de investimento", "notas": "46", "kind": "header"},
	{"code": "h_inv_pag", "label": "Pagamentos respeitantes a:", "kind": "subheader"},
	{"code": "inv_pag_tangiveis", "label": "Ativos fixos tangíveis", "notas": "", "kind": "flow", "field": "cf_inv_pag_tangiveis", "indent": 1},
	{"code": "inv_pag_intangiveis", "label": "Ativos intangíveis", "notas": "", "kind": "flow", "field": "cf_inv_pag_intangiveis", "indent": 1},
	{"code": "inv_pag_financeiros", "label": "Investimentos financeiros", "notas": "", "kind": "flow", "field": "cf_inv_pag_financeiros", "indent": 1},
	{"code": "inv_pag_outros", "label": "Outros ativos", "notas": "", "kind": "flow", "field": "cf_inv_pag_outros", "indent": 1},
	{"code": "h_inv_receb", "label": "Recebimentos provenientes de:", "kind": "subheader"},
	{"code": "inv_receb_tangiveis", "label": "Ativos fixos tangíveis", "notas": "", "kind": "flow", "field": "cf_inv_receb_tangiveis", "indent": 1},
	{"code": "inv_receb_intangiveis", "label": "Ativos intangíveis", "notas": "", "kind": "flow", "field": "cf_inv_receb_intangiveis", "indent": 1},
	{"code": "inv_receb_financeiros", "label": "Investimentos financeiros", "notas": "", "kind": "flow", "field": "cf_inv_receb_financeiros", "indent": 1},
	{"code": "inv_receb_outros", "label": "Outros ativos", "notas": "", "kind": "flow", "field": "cf_inv_receb_outros", "indent": 1},
	{"code": "inv_subsidios", "label": "Subsídios ao investimento", "notas": "", "kind": "flow", "field": "cf_inv_subsidios", "indent": 1},
	{"code": "inv_juros", "label": "Juros e rendimentos similares", "notas": "", "kind": "flow", "field": "cf_inv_juros", "indent": 1},
	{"code": "inv_dividendos", "label": "Dividendos", "notas": "", "kind": "flow", "field": "cf_inv_dividendos", "indent": 1},
	{"code": "fluxo_investimento", "label": "Fluxos de caixa das atividades de investimento", "notas": "", "kind": "formula",
	 "expr": "(inv_receb_tangiveis + inv_receb_intangiveis + inv_receb_financeiros + inv_receb_outros + inv_subsidios + inv_juros + inv_dividendos)"
	         " - (inv_pag_tangiveis + inv_pag_intangiveis + inv_pag_financeiros + inv_pag_outros)", "bold": 1, "strong": 1},

	{"code": "h_fin", "label": "Fluxos de caixa das atividades de financiamento", "kind": "header"},
	{"code": "h_fin_receb", "label": "Recebimentos provenientes de:", "kind": "subheader"},
	{"code": "fin_receb_financiamentos", "label": "Financiamentos obtidos", "notas": "", "kind": "flow", "field": "cf_fin_receb_financiamentos", "indent": 1},
	{"code": "fin_receb_capital", "label": "Realizações de capital e de outros instrumentos de capital próprio", "notas": "", "kind": "flow", "field": "cf_fin_receb_capital", "indent": 1},
	{"code": "fin_receb_cobertura", "label": "Cobertura de prejuízos", "notas": "", "kind": "flow", "field": "cf_fin_receb_cobertura", "indent": 1},
	{"code": "fin_receb_doacoes", "label": "Doações", "notas": "", "kind": "flow", "field": "cf_fin_receb_doacoes", "indent": 1},
	{"code": "fin_receb_outras", "label": "Outras operações de financiamento", "notas": "", "kind": "flow", "field": "cf_fin_receb_outras", "indent": 1},
	{"code": "h_fin_pag", "label": "Pagamentos respeitantes a:", "kind": "subheader"},
	{"code": "fin_pag_financiamentos", "label": "Financiamentos obtidos", "notas": "", "kind": "flow", "field": "cf_fin_pag_financiamentos", "indent": 1},
	{"code": "fin_pag_juros", "label": "Juros e gastos similares", "notas": "", "kind": "flow", "field": "cf_fin_pag_juros", "indent": 1},
	{"code": "fin_pag_dividendos", "label": "Dividendos", "notas": "", "kind": "flow", "field": "cf_fin_pag_dividendos", "indent": 1},
	{"code": "fin_pag_reducoes", "label": "Reduções de capital e de outros instrumentos de capital próprio", "notas": "", "kind": "flow", "field": "cf_fin_pag_reducoes", "indent": 1},
	{"code": "fin_pag_outras", "label": "Outras operações de financiamento", "notas": "", "kind": "flow", "field": "cf_fin_pag_outras", "indent": 1},
	{"code": "fluxo_financiamento", "label": "Fluxos de caixa das atividades de financiamento", "notas": "", "kind": "formula",
	 "expr": "(fin_receb_financiamentos + fin_receb_capital + fin_receb_cobertura + fin_receb_doacoes + fin_receb_outras)"
	         " - (fin_pag_financiamentos + fin_pag_juros + fin_pag_dividendos + fin_pag_reducoes + fin_pag_outras)", "bold": 1, "strong": 1},

	{"code": "variacao_caixa", "label": "Variação de caixa e seus equivalentes", "notas": "", "kind": "formula",
	 "expr": "fluxo_operacional + fluxo_investimento + fluxo_financiamento", "bold": 1, "strong": 1},
	{"code": "efeito_cambio", "label": "Efeito das diferenças de câmbio", "notas": "", "kind": "flow", "field": "cf_efeito_cambio"},
	{"code": "caixa_inicio", "label": "Caixa e seus equivalentes no início do período", "notas": "43,47", "kind": "cash_open", "field": "cf_caixa", "bold": 1},
	{"code": "caixa_fim", "label": "Caixa e seus equivalentes no fim do período", "notas": "43,47", "kind": "cash_close", "field": "cf_caixa", "bold": 1, "strong": 1},
]

ANGOLA_CF_ACCOUNT_FIELDS = [
	"cf_receb_clientes", "cf_pag_fornecedores", "cf_pag_pessoal", "cf_imposto_rendimento", "cf_outro_receb_pag",
	"cf_inv_pag_tangiveis", "cf_inv_pag_intangiveis", "cf_inv_pag_financeiros", "cf_inv_pag_outros",
	"cf_inv_receb_tangiveis", "cf_inv_receb_intangiveis", "cf_inv_receb_financeiros", "cf_inv_receb_outros",
	"cf_inv_subsidios", "cf_inv_juros", "cf_inv_dividendos",
	"cf_fin_receb_financiamentos", "cf_fin_receb_capital", "cf_fin_receb_cobertura", "cf_fin_receb_doacoes", "cf_fin_receb_outras",
	"cf_fin_pag_financiamentos", "cf_fin_pag_juros", "cf_fin_pag_dividendos", "cf_fin_pag_reducoes", "cf_fin_pag_outras",
	"cf_caixa", "cf_efeito_cambio",
]

# Lines where a HIGHER value is unfavorable (cash going out) — drives variation colour.
CF_OUTFLOW_CODES = {
	"pag_fornecedores", "pag_pessoal",
	"inv_pag_tangiveis", "inv_pag_intangiveis", "inv_pag_financeiros", "inv_pag_outros",
	"fin_pag_financiamentos", "fin_pag_juros", "fin_pag_dividendos", "fin_pag_reducoes", "fin_pag_outras",
}

# Best-effort PGC-A mapping (ITEC chart). None = map manually.
ANGOLA_CF_STANDARD_NUMBERS = {
	"cf_receb_clientes": "31",
	"cf_pag_fornecedores": "32",
	"cf_pag_pessoal": "36",
	"cf_imposto_rendimento": "34",
	"cf_outro_receb_pag": "37",
	"cf_inv_pag_tangiveis": "11",
	"cf_inv_pag_intangiveis": "12",
	"cf_inv_pag_financeiros": None,
	"cf_inv_pag_outros": None,
	"cf_inv_receb_tangiveis": None,
	"cf_inv_receb_intangiveis": None,
	"cf_inv_receb_financeiros": None,
	"cf_inv_receb_outros": None,
	"cf_inv_subsidios": None,
	"cf_inv_juros": "66",
	"cf_inv_dividendos": None,
	"cf_fin_receb_financiamentos": "33",
	"cf_fin_receb_capital": "5",
	"cf_fin_receb_cobertura": None,
	"cf_fin_receb_doacoes": None,
	"cf_fin_receb_outras": None,
	"cf_fin_pag_financiamentos": None,
	"cf_fin_pag_juros": "76",
	"cf_fin_pag_dividendos": None,
	"cf_fin_pag_reducoes": None,
	"cf_fin_pag_outras": None,
	"cf_caixa": "4",
	"cf_efeito_cambio": None,
}


@frappe.whitelist()
def automap_cash_flow_accounts(overwrite=0):
	"""Fill each cash-flow account field from its standard PGC-A number."""
	if not _can_manage_angola():
		frappe.throw(_("Only an Accounts / System Manager can map the accounts."), frappe.PermissionError)

	doc = frappe.get_single(ANGOLA_CF_DOCTYPE)
	company = doc.default_company or frappe.defaults.get_user_default("Company")
	if not company:
		frappe.throw(_("Set the Company first, then map the standard accounts."))

	overwrite = cint(overwrite)
	filled, not_found = [], []
	for field, number in ANGOLA_CF_STANDARD_NUMBERS.items():
		if not number:
			continue
		if doc.get(field) and not overwrite:
			continue
		account = frappe.db.get_value("Account", {"account_number": number, "company": company}, "name")
		if account:
			doc.set(field, account)
			filled.append(number)
		else:
			not_found.append(number)

	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {"company": company, "filled": sorted(set(filled)), "not_found": sorted(set(not_found))}


@frappe.whitelist()
def get_cash_flow_config():
	_assert_access()
	doc = frappe.get_single(ANGOLA_CF_DOCTYPE)
	mapped = sum(1 for f in ANGOLA_CF_ACCOUNT_FIELDS if doc.get(f))
	return {
		"enabled": cint(doc.enabled),
		"statement_title": doc.statement_title or ANGOLA_CF_TITLE,
		"default_company": doc.default_company or frappe.defaults.get_user_default("Company"),
		"default_fiscal_year": doc.default_fiscal_year,
		"mapped_accounts": mapped,
		"configured": 1 if mapped else 0,
		"can_manage": 1 if _can_manage_angola() else 0,
	}


@frappe.whitelist()
def get_cash_flow_settings():
	"""Current account mappings for the cash flow, for the settings modal."""
	_assert_access()
	doc = frappe.get_single(ANGOLA_CF_DOCTYPE)
	data = {
		"default_company": doc.default_company or frappe.defaults.get_user_default("Company"),
		"default_fiscal_year": doc.default_fiscal_year,
		"statement_title": doc.statement_title or ANGOLA_CF_TITLE,
		"can_manage": 1 if _can_manage_angola() else 0,
	}
	for f in ANGOLA_CF_ACCOUNT_FIELDS:
		data[f] = doc.get(f)
	return data


@frappe.whitelist()
def save_cash_flow_settings(payload):
	if not _can_manage_angola():
		frappe.throw(_("Only an Accounts / System Manager can change these settings."), frappe.PermissionError)
	if isinstance(payload, str):
		payload = frappe.parse_json(payload)
	payload = payload or {}
	doc = frappe.get_single(ANGOLA_CF_DOCTYPE)
	for f in ["default_company", "default_fiscal_year"] + ANGOLA_CF_ACCOUNT_FIELDS:
		if f in payload:
			doc.set(f, payload.get(f) or None)
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return get_cash_flow_settings()


def _cf_cash_balance(account, as_of, missing):
	"""Cumulative cash balance as of a date (assets: debit - credit)."""
	if not account:
		return 0.0
	cd, root = _account_credit_debit(account, None, as_of)
	if cd is None:
		missing.add(account)
		return 0.0
	return cd if root in ("Income", "Liability", "Equity") else -cd


def _cf_compute(doc, start, end, missing):
	"""Values for one fiscal year: flows over [start, end] + opening/closing cash."""
	values = {}
	for line in ANGOLA_CF:
		kind = line["kind"]
		if kind == "flow":
			values[line["code"]] = _magnitude(doc.get(line["field"]), start, end, missing)
		elif kind == "cash_open":
			values[line["code"]] = _cf_cash_balance(doc.get(line["field"]), add_days(getdate(start), -1), missing)
		elif kind == "cash_close":
			values[line["code"]] = _cf_cash_balance(doc.get(line["field"]), end, missing)
	for line in ANGOLA_CF:
		if line["kind"] == "formula":
			values[line["code"]] = _eval_formula(line["expr"], values)
	return values


@frappe.whitelist()
def get_angola_cash_flow(fiscal_year=None, company=None):
	"""Compute the two-column (N + N-1) Demonstração de Fluxos de Caixa."""
	_assert_access()

	doc = frappe.get_single(ANGOLA_CF_DOCTYPE)
	company = company or doc.default_company or frappe.defaults.get_user_default("Company")
	if not company:
		company = frappe.db.get_value("Company", {}, "name")
	fiscal_year = fiscal_year or doc.default_fiscal_year
	if not fiscal_year:
		fy = frappe.get_all("Fiscal Year", fields=["name"], order_by="year_start_date desc", limit=1)
		fiscal_year = fy[0].name if fy else None
	if not fiscal_year:
		frappe.throw(_("No Fiscal Year found. Create one first."))

	start, end = _fiscal_year_range(fiscal_year)
	prev_start, prev_end = _prev_fiscal_year_range(start, end)
	currency = _company_currency(company)

	missing = set()
	cur = _cf_compute(doc, start, end, missing)
	prev = _cf_compute(doc, prev_start, prev_end, set())

	rows = []
	for line in ANGOLA_CF:
		code = line["code"]
		is_header = line["kind"] in ("header", "subheader")
		pol = "good_down" if code in CF_OUTFLOW_CODES else "good_up"
		cur_v = None if is_header else flt(cur.get(code))
		prev_v = None if is_header else flt(prev.get(code))
		var = pct = status = None
		if not is_header:
			var, pct, status = _variation(cur_v, prev_v, pol)
		rows.append(
			{
				"row_code": code,
				"label": line["label"],
				"notas": line.get("notas", ""),
				"kind": line["kind"],
				"is_header": 1 if is_header else 0,
				"line_type": "Header" if is_header else ("Formula" if line["kind"] == "formula" else "Account"),
				"bold": cint(line.get("bold")),
				"strong": cint(line.get("strong")),
				"indent": cint(line.get("indent")),
				"current": cur_v,
				"previous": prev_v,
				"variation": var,
				"variation_pct": pct,
				"status": status,
				"drillable": 1 if (line["kind"] in ("flow", "cash_open", "cash_close") and doc.get(line.get("field"))) else 0,
			}
		)

	# Reconciliation: opening + variação + câmbio should equal the closing balance.
	expected_close = flt(cur.get("caixa_inicio")) + flt(cur.get("variacao_caixa")) + flt(cur.get("efeito_cambio"))
	actual_close = flt(cur.get("caixa_fim"))
	return {
		"title": doc.statement_title or ANGOLA_CF_TITLE,
		"company": company,
		"currency": currency,
		"fiscal_year": fiscal_year,
		"current_label": getdate(end).year if end else "",
		"previous_label": getdate(prev_end).year if prev_end else "",
		"rows": rows,
		"missing_accounts": sorted(missing),
		"expected_close": expected_close,
		"actual_close": actual_close,
		"reconciled": abs(expected_close - actual_close) < 1.0,
		"difference": expected_close - actual_close,
		"can_manage": 1 if _can_manage_angola() else 0,
	}


@frappe.whitelist()
def drill_cash_flow(row_code, account=None, fiscal_year=None, company=None):
	"""Children of a cash-flow line's account (or of a given account, deeper levels)."""
	_assert_access()
	line = next((l for l in ANGOLA_CF if l["code"] == row_code), None)
	if not line or line["kind"] not in ("flow", "cash_open", "cash_close"):
		return {"rows": []}

	doc = frappe.get_single(ANGOLA_CF_DOCTYPE)
	company, start, end, prev_start, prev_end = _drill_context(doc, fiscal_year, company)
	polarity = "good_down" if row_code in CF_OUTFLOW_CODES else "good_up"
	accounts = _children_of(account or doc.get(line["field"]), company)

	if line["kind"] == "cash_open":
		# opening balances: cumulative to the day before each year starts
		return {"rows": _drill_nodes(accounts, "magnitude", polarity, None, add_days(getdate(start), -1),
		                             None, add_days(getdate(prev_start), -1))}
	if line["kind"] == "cash_close":
		return {"rows": _drill_nodes(accounts, "magnitude", polarity, None, end, None, prev_end)}
	return {"rows": _drill_nodes(accounts, "magnitude", polarity, start, end, prev_start, prev_end)}


# --------------------------------------------------------------------------- #
# Balancete Geral (PGC Angola trial balance)
# --------------------------------------------------------------------------- #
#
# One row per account of the company's own chart of accounts -- nothing is
# hard-coded here, the tree and the numbering come straight from tabAccount.
#
# Columns mirror the Angolan balancete:
#   Conta | Descrição | Mov. Débito | Mov. Crédito | Saldo Débito | Saldo Crédito
#
# Group accounts carry the rolled-up movement of everything below them, and the
# saldo is the net of the two movement columns placed on its natural side. With
# "saldo inicial" on, two extra columns hold the balance carried into the period
# and the saldo becomes opening + movement.
#
# After every PGC class (the first digit of the account number) the report emits
# "Soma Líquida" (the four columns summed over the class' top-level accounts) and
# "Soma Saldos" (just the two balance columns), then the same pair for the whole
# report. The single-digit class account itself is not printed as a row -- those
# two lines are its total.

BALANCETE_MAX_ENTRIES = 500


def _balancete_dates(from_date, to_date):
	"""Resolve the period, defaulting to the fiscal year that holds `to_date`."""
	end = getdate(to_date or today())
	if from_date:
		start = getdate(from_date)
	else:
		fy = frappe.db.sql(
			"""select year_start_date from `tabFiscal Year`
			   where %s between year_start_date and year_end_date
			   order by year_start_date desc limit 1""",
			end,
		)
		start = getdate(fy[0][0]) if fy else getdate("%d-01-01" % end.year)
	if start > end:
		start, end = end, start
	return start, end


def _balancete_movements(company, start, end, voucher_type, opening):
	"""Debit/credit per account, either inside the period or before it."""
	conds = ["company = %(company)s", "ifnull(is_cancelled, 0) = 0"]
	args = {"company": company, "start": start, "end": end}
	if voucher_type:
		conds.append("voucher_type = %(voucher_type)s")
		args["voucher_type"] = voucher_type
	conds.append("posting_date < %(start)s" if opening else "posting_date between %(start)s and %(end)s")

	return frappe.db.sql(
		"""select account, sum(debit) as debit, sum(credit) as credit
		   from `tabGL Entry` where {conds} group by account""".format(conds=" and ".join(conds)),
		args,
		as_dict=True,
	)


def _split_saldo(net):
	"""Put a net balance on its natural side: positive = débito, negative = crédito."""
	net = flt(net, 2)
	if net > 0:
		return net, 0.0
	if net < 0:
		return 0.0, -net
	return 0.0, 0.0


@frappe.whitelist()
def get_balancete_geral(
	from_date=None,
	to_date=None,
	company=None,
	voucher_type=None,
	only_with_movement=1,
	include_opening=0,
	max_depth=0,
):
	"""Balancete Geral over the company's chart of accounts for a date range."""
	_assert_access()

	company = company or frappe.defaults.get_user_default("Company")
	if not company:
		frappe.throw(_("Select a company to run the Balancete Geral."))

	start, end = _balancete_dates(from_date, to_date)
	only_with_movement = cint(only_with_movement)
	include_opening = cint(include_opening)
	max_depth = cint(max_depth)
	voucher_type = (voucher_type or "").strip() or None

	accounts = frappe.db.sql(
		"""select name, account_number, account_name, is_group, parent_account, root_type
		   from tabAccount where company = %s""",
		company,
		as_dict=True,
	)

	base = {
		"company": company,
		"from_date": str(start),
		"to_date": str(end),
		"currency": _company_currency(company),
		"voucher_type": voucher_type or "",
		"include_opening": include_opening,
		"only_with_movement": only_with_movement,
		"max_depth": max_depth,
		"voucher_types": _balancete_voucher_types(company),
	}
	if not accounts:
		return dict(base, rows=[], totals={}, depth=0)

	by_name = {a.name: a for a in accounts}

	# Roll every posted movement up through the whole parent chain, so a group
	# account shows the total of its sub-tree without a second query.
	def rollup(raw):
		totals = {}
		for row in raw:
			node = by_name.get(row.account)
			while node:
				bucket = totals.setdefault(node.name, [0.0, 0.0])
				bucket[0] += flt(row.debit)
				bucket[1] += flt(row.credit)
				node = by_name.get(node.parent_account)
		return totals

	movement = rollup(_balancete_movements(company, start, end, voucher_type, False))
	opening = rollup(_balancete_movements(company, start, end, voucher_type, True)) if include_opening else {}

	# Children sorted by account number: inside one parent the numbers share a
	# prefix, so a plain string sort is the PGC order.
	children = {}
	roots = []
	for acc in accounts:
		parent = (acc.parent_account or "").strip()
		if parent and parent in by_name:
			children.setdefault(parent, []).append(acc)
		else:
			roots.append(acc)
	sort_key = lambda a: ((a.account_number or "").strip(), a.account_name or "")
	for kids in children.values():
		kids.sort(key=sort_key)
	roots.sort(key=sort_key)

	def class_of(root):
		"""PGC class of a root account: the first digit of its number."""
		return ((root.account_number or "").strip() or (root.account_name or "?"))[:1]

	def figures(acc):
		mov_d, mov_c = movement.get(acc.name, (0.0, 0.0))
		open_d, open_c = opening.get(acc.name, (0.0, 0.0))
		open_debit, open_credit = _split_saldo(open_d - open_c)
		net = (open_d - open_c) + (mov_d - mov_c) if include_opening else (mov_d - mov_c)
		saldo_debit, saldo_credit = _split_saldo(net)
		return {
			"opening_debit": open_debit,
			"opening_credit": open_credit,
			"debit": flt(mov_d, 2),
			"credit": flt(mov_c, 2),
			"saldo_debit": saldo_debit,
			"saldo_credit": saldo_credit,
		}

	def moved(acc):
		mov = movement.get(acc.name)
		if mov and (abs(mov[0]) >= 0.005 or abs(mov[1]) >= 0.005):
			return True
		op = opening.get(acc.name)
		return bool(op and (abs(op[0]) >= 0.005 or abs(op[1]) >= 0.005))

	SUM_FIELDS = ("opening_debit", "opening_credit", "debit", "credit", "saldo_debit", "saldo_credit")
	rows = []
	deepest = [0]

	def emit(acc, level):
		if only_with_movement and not moved(acc):
			return
		# `deepest` is the depth of the whole report, not of what survived the
		# "Nível" cut, so the level selector keeps offering every level.
		deepest[0] = max(deepest[0], level)
		kids = children.get(acc.name) or []
		if not max_depth or level < max_depth:
			rows.append(dict(
				{
					"kind": "account",
					"account": acc.name,
					"number": (acc.account_number or "").strip(),
					"name": acc.account_name,
					"level": level,
					"is_group": cint(acc.is_group),
					"has_children": bool(kids),
					"root_type": acc.root_type,
				},
				**figures(acc)
			))
		for kid in kids:
			emit(kid, level + 1)

	def summed(nodes):
		total = dict.fromkeys(SUM_FIELDS, 0.0)
		for node in nodes:
			vals = figures(node)
			for field in SUM_FIELDS:
				total[field] = flt(total[field] + vals[field], 2)
		return total

	# Group the roots into PGC classes; a single-digit class account is not a row
	# of its own, its children take its place and its total becomes the Soma.
	classes = []
	for root in roots:
		key = class_of(root)
		is_class_root = len((root.account_number or "").strip()) == 1
		tops = (children.get(root.name) or []) if is_class_root else [root]
		if classes and classes[-1]["key"] == key:
			classes[-1]["tops"].extend(tops)
		else:
			classes.append({"key": key, "tops": list(tops)})

	grand_tops = []
	for group in classes:
		tops = sorted(group["tops"], key=sort_key)
		visible = [t for t in tops if not only_with_movement or moved(t)]
		if not visible:
			continue
		before = len(rows)
		for top in visible:
			emit(top, 0)
		if len(rows) == before:
			continue

		grand_tops.extend(visible)
		totals = summed(visible)
		rows.append(dict({"kind": "subtotal", "label": _("Soma Líquida"), "class": group["key"]}, **totals))
		if abs(totals["saldo_debit"]) >= 0.005 or abs(totals["saldo_credit"]) >= 0.005:
			rows.append(dict(
				{"kind": "subtotal_saldos", "label": _("Soma Saldos"), "class": group["key"]},
				**{f: (totals[f] if f.startswith("saldo") or f.startswith("opening") else None) for f in SUM_FIELDS}
			))

	totals = summed(grand_tops)
	if grand_tops:
		rows.append(dict({"kind": "total", "label": _("Soma Líquida Geral"), "class": None}, **totals))
		rows.append(dict(
			{"kind": "total_saldos", "label": _("Soma Saldos Geral"), "class": None},
			**{f: (totals[f] if f.startswith("saldo") or f.startswith("opening") else None) for f in SUM_FIELDS}
		))

	return dict(base, rows=rows, totals=totals, depth=deepest[0] + 1)


def _balancete_voucher_types(company):
	"""Document types that actually posted to this company's ledger."""
	return [
		r[0]
		for r in frappe.db.sql(
			"""select distinct voucher_type from `tabGL Entry`
			   where company = %s and ifnull(is_cancelled, 0) = 0 order by voucher_type""",
			company,
		)
		if r[0]
	]


@frappe.whitelist()
def get_balancete_entries(account, from_date=None, to_date=None, company=None, voucher_type=None):
	"""Ledger lines behind one Balancete row, for the drill-down."""
	_assert_access()
	if not account:
		return {"rows": [], "truncated": 0}

	company = company or frappe.db.get_value("Account", account, "company")
	start, end = _balancete_dates(from_date, to_date)

	conds = ["gl.company = %(company)s", "ifnull(gl.is_cancelled, 0) = 0",
	         "gl.posting_date between %(start)s and %(end)s"]
	args = {"company": company, "start": start, "end": end, "limit": BALANCETE_MAX_ENTRIES + 1}
	if (voucher_type or "").strip():
		conds.append("gl.voucher_type = %(voucher_type)s")
		args["voucher_type"] = voucher_type.strip()

	# A group account drills into everything under it.
	lft, rgt, is_group = frappe.db.get_value("Account", account, ["lft", "rgt", "is_group"])
	if cint(is_group):
		conds.append("""gl.account in (select name from tabAccount
		                where company = %(company)s and lft >= %(lft)s and rgt <= %(rgt)s)""")
		args.update({"lft": lft, "rgt": rgt})
	else:
		conds.append("gl.account = %(account)s")
		args["account"] = account

	rows = frappe.db.sql(
		"""select gl.posting_date, gl.account, gl.voucher_type, gl.voucher_no, gl.party,
		          gl.remarks, gl.debit, gl.credit
		   from `tabGL Entry` gl where {conds}
		   order by gl.posting_date, gl.creation limit %(limit)s""".format(conds=" and ".join(conds)),
		args,
		as_dict=True,
	)

	truncated = len(rows) > BALANCETE_MAX_ENTRIES
	return {"rows": rows[:BALANCETE_MAX_ENTRIES], "truncated": 1 if truncated else 0}
