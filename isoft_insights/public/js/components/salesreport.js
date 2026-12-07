(function () {
'use strict';
// Isoft Insights - Sales activity report.
// Group by Transaction (expand -> items) or by Item (expand -> transactions).
// Filters: date range, branch, customer, customer group.
// Paged on the server: search, column filters, sorting and totals run in SQL and
// only one page of rows reaches the browser (a year can be 20k+ invoices).
frappe.provide('isoft_insights.views');

const PAGE_SIZES = [50, 100, 250, 500];
const PRINT_MAX = 5000;  // mirrors SALES_ACTIVITY_PRINT_MAX in utils.py
const DETAIL_MAX = 500;  // mirrors SALES_ACTIVITY_DETAIL_MAX (one row's drill-down)
// Lines under each row in Print (Excel takes its labels from SALES_ACTIVITY_DETAIL_COLS).
const DETAIL_COLS = {
	transaction: [
		{ id: 'item_code', label: 'Item', type: 'text' }, { id: 'item_name', label: 'Description', type: 'text' },
		{ id: 'item_group', label: 'Item Group', type: 'text' }, { id: 'warehouse', label: 'Warehouse', type: 'text' },
		{ id: 'qty', label: 'Qty', type: 'num' }, { id: 'rate', label: 'Rate', type: 'money' },
		{ id: 'net_amount', label: 'Net Amount', type: 'money' }
	],
	item: [
		{ id: 'invoice', label: 'Invoice', type: 'text' }, { id: 'posting_date', label: 'Date', type: 'text' },
		{ id: 'customer_name', label: 'Customer', type: 'text' }, { id: 'branch', label: 'Branch', type: 'text' },
		{ id: 'qty', label: 'Qty', type: 'num' }, { id: 'rate', label: 'Rate', type: 'money' },
		{ id: 'net_amount', label: 'Net Amount', type: 'money' }
	]
};

isoft_insights.util = isoft_insights.util || {
	esc: (s) => frappe.utils.escape_html(s == null ? '' : String(s)),
	empty: (msg) => `<div class="ii-empty"><i class="fa fa-inbox"></i>${msg || 'No data.'}</div>`
};

isoft_insights.views.salesreport = function (ctx) {
	const esc = isoft_insights.util.esc;
	const st = ctx.state.salesreport = ctx.state.salesreport || {
		from: startOfYear(), to: frappe.datetime.get_today(),
		branch: '', customer: '', customer_group: '', group_by: 'transaction',
		search: '', colf: {}, sort: { col: null, dir: 'desc' }, start: 0, page_length: 100,
		with_details: false
	};
	st.colf = st.colf || {};
	st.sort = st.sort || { col: null, dir: 'desc' };
	st.start = cint(st.start);
	if (!PAGE_SIZES.includes(cint(st.page_length))) st.page_length = 100;
	injectStyles();

	// ---- column definitions per mode ----
	const MODES = {
		transaction: {
			keyOf: (r) => r.invoice,
			cols: [
				{ id: 'invoice', label: 'Invoice', type: 'text', get: (r) => r.invoice || '' },
				{ id: 'posting_date', label: 'Date', type: 'text', get: (r) => r.posting_date || '' },
				{ id: 'customer_name', label: 'Customer', type: 'text', get: (r) => r.customer_name || '' },
				{ id: 'customer_group', label: 'Group', type: 'text', get: (r) => r.customer_group || '' },
				{ id: 'branch', label: 'Branch', type: 'text', get: (r) => r.branch || '' },
				{ id: 'qty', label: 'Qty', type: 'num', get: (r) => flt(r.qty) },
				{ id: 'net_amount', label: 'Net Amount', type: 'money', get: (r) => flt(r.net_amount) },
				{ id: 'grand_total', label: 'Grand Total', type: 'money', get: (r) => flt(r.grand_total) }
			]
		},
		item: {
			keyOf: (r) => r.item_code,
			cols: [
				{ id: 'item_code', label: 'Item', type: 'text', get: (r) => r.item_code || '' },
				{ id: 'item_name', label: 'Description', type: 'text', get: (r) => r.item_name || '' },
				{ id: 'item_group', label: 'Item Group', type: 'text', get: (r) => r.item_group || '' },
				{
					id: 'last_date', label: 'Date', type: 'text',
					get: (r) => r.last_date || '',
					// Last sale date; if the item sold on several dates, the full range is on hover.
					render: (r) => {
						const f = r.first_date, l = r.last_date;
						if (!l) return '';
						if (!f || String(f) === String(l)) return esc(l);
						return `<span title="${esc(f)} → ${esc(l)}">${esc(l)} <span class="sr-more">…</span></span>`;
					}
				},
				{
					id: 'customers', label: 'Customer', type: 'text',
					get: (r) => r.customers || '',
					// One customer -> show the name; several -> first name + "+N" (full list on hover).
					render: (r) => {
						const names = String(r.customers || '').split(', ').filter(Boolean);
						const n = cint(r.customer_count);
						if (!names.length) return '';
						if (n <= 1) return esc(names[0]);
						return `<span title="${esc(r.customers)}">${esc(names[0])} <span class="sr-more">+${n - 1}</span></span>`;
					}
				},
				{ id: 'invoice_count', label: 'Invoices', type: 'num', get: (r) => flt(r.invoice_count) },
				{ id: 'qty', label: 'Qty', type: 'num', get: (r) => flt(r.qty) },
				{ id: 'net_amount', label: 'Net Amount', type: 'money', get: (r) => flt(r.net_amount) }
			]
		}
	};
	// When filtering by a single customer the customer column is the same on every
	// row, so drop it (By Item -> "customers", By Transaction -> "customer_name").
	const mode = () => {
		const m = MODES[st.group_by] || MODES.transaction;
		if (!st.customer) return m;
		const hide = st.group_by === 'item' ? 'customers' : 'customer_name';
		return Object.assign({}, m, { cols: m.cols.filter((c) => c.id !== hide) });
	};

	// The checkbox follows the view: invoices expand to items, items to transactions.
	function detailsLabel() { return st.group_by === 'item' ? 'Include transactions' : 'Include items'; }

	let lastRows = [];     // the current page only
	let lastTotals = {};   // over every row matching search + column filters
	let reqSeq = 0;        // only the newest request may paint

	// Display name of the customer currently filtered on (falls back to its code).
	const custLabel = () => {
		if (!st.customer) return '';
		const r = lastRows[0];
		if (!r) return st.customer;
		if (st.group_by === 'item') return String(r.customers || '').split(', ')[0] || st.customer;
		return r.customer_name || st.customer;
	};

	// ---- shell ----
	ctx.$content.html(`
		<div class="ii-card">
			<div class="ii-rowfilters">
				<label>From</label><input type="date" class="form-control ii-input" id="sr-from" value="${esc(st.from)}">
				<label>To</label><input type="date" class="form-control ii-input" id="sr-to" value="${esc(st.to)}">
				<label>Branch</label><select class="form-control ii-input" id="sr-branch"></select>
				<label>Cust. Group</label><select class="form-control ii-input" id="sr-cgroup"></select>
				<span class="sr-link-wrap" id="sr-customer-wrap"></span>
				<label>View</label>
				<select class="form-control ii-input" id="sr-groupby">
					<option value="transaction" ${st.group_by === 'transaction' ? 'selected' : ''}>By Transaction</option>
					<option value="item" ${st.group_by === 'item' ? 'selected' : ''}>By Item</option>
				</select>
				<label class="sr-check" title="Show the lines under every row, and include them in Excel and Print">
					<input type="checkbox" id="sr-details" ${st.with_details ? 'checked' : ''}>
					<span id="sr-details-label">${detailsLabel()}</span>
				</label>
				<button class="btn btn-default ii-refresh" id="sr-reload" title="Refresh"><i class="fa fa-refresh"></i></button>
				<button class="btn btn-default ii-refresh" id="sr-xlsx" title="Export to Excel"><i class="fa fa-file-excel-o"></i></button>
				<button class="btn btn-default ii-refresh" id="sr-print" title="Print / Save as PDF"><i class="fa fa-print"></i></button>
				<input type="text" class="form-control ii-input ii-search" id="sr-search" placeholder="Search…" value="${esc(st.search)}" style="margin-left:auto;">
			</div>
			<div id="ii-sr-kpis"></div>
			<div id="ii-sr-body"><div class="ii-loading"><i class="fa fa-spinner fa-spin"></i> Loading…</div></div>
		</div>
	`);

	// Customer link picker (searchable)
	const custCtl = frappe.ui.form.make_control({
		df: {
			fieldtype: 'Link', options: 'Customer', fieldname: 'sr_customer',
			placeholder: 'Customer…', only_select: true,
			onchange: () => { st.customer = custCtl.get_value() || ''; load(); }
		},
		parent: ctx.$content.find('#sr-customer-wrap'),
		render_input: true
	});
	custCtl.$input.addClass('ii-input').attr('placeholder', 'Customer…');
	if (st.customer) custCtl.set_value(st.customer);

	const fillSelect = (sel, values, current, allLabel) => {
		const opts = [`<option value="">${allLabel}</option>`].concat(
			(values || []).map((v) => `<option value="${esc(v)}" ${v === current ? 'selected' : ''}>${esc(v)}</option>`)
		);
		ctx.$content.find(sel).html(opts.join(''));
	};
	ctx.api('get_sales_branches').then((b) => fillSelect('#sr-branch', b, st.branch, 'All Branches')).catch(() => {});
	ctx.api('get_customer_groups').then((g) => fillSelect('#sr-cgroup', g, st.customer_group, 'All Groups')).catch(() => {});

	// ---- KPIs ----
	const renderKpis = (t, currency) => {
		const isTxn = st.group_by === 'transaction';
		ctx.$content.find('#ii-sr-kpis').html(`
			<div class="ii-grid" style="margin-bottom:8px;">
				<div class="ii-kpi"><div class="ii-kpi-label">Net Sales (excl. tax)</div><div class="ii-kpi-value">${ctx.money(t.net_amount)}</div></div>
				${isTxn ? `<div class="ii-kpi"><div class="ii-kpi-label">Grand Total (incl. tax)</div><div class="ii-kpi-value">${ctx.money(t.grand_total)}</div></div>` : ''}
				<div class="ii-kpi"><div class="ii-kpi-label">Quantity</div><div class="ii-kpi-value">${ctx.number(t.qty)}</div></div>
				<div class="ii-kpi"><div class="ii-kpi-label">${isTxn ? 'Transactions' : 'Items'}</div><div class="ii-kpi-value">${ctx.number(t.count)}</div></div>
			</div>
		`);
	};

	// ---- server query (search, column filters, sort run in SQL; see get_sales_activity) ----
	const queryArgs = () => {
		const colf = {};
		Object.keys(st.colf || {}).forEach((k) => { if ((st.colf[k] || '').trim()) colf[k] = st.colf[k]; });
		return {
			from_date: st.from || null, to_date: st.to || null,
			company: ctx.app.filters().company, branch: st.branch || null,
			customer: st.customer || null, customer_group: st.customer_group || null,
			group_by: st.group_by,
			search: (st.search || '').trim() || null,
			column_filters: Object.keys(colf).length ? JSON.stringify(colf) : null,
			sort_col: st.sort.col || null, sort_dir: st.sort.dir || null,
			with_details: st.with_details ? 1 : 0
		};
	};

	let debounceTimer = null;
	const debouncedFetch = () => {
		clearTimeout(debounceTimer);
		debounceTimer = setTimeout(() => { st.start = 0; fetchPage(false); }, 350);
	};

	const cellHtml = (c, r) => {
		if (c.render) return `<td>${c.render(r)}</td>`;
		const v = c.get(r);
		if (c.type === 'money') return `<td class="ii-num">${ctx.money(v)}</td>`;
		if (c.type === 'num') return `<td class="ii-num">${ctx.number(v)}</td>`;
		return `<td>${esc(v)}</td>`;
	};

	const paintPager = () => {
		const total = cint(lastTotals.count);
		const $p = ctx.$content.find('#ii-sr-pager');
		if (!total) { $p.empty(); return; }
		const size = cint(st.page_length);
		const page = Math.floor(st.start / size) + 1;
		const pages = Math.max(1, Math.ceil(total / size));
		const from = st.start + 1, to = Math.min(st.start + size, total);
		const sizes = PAGE_SIZES.map((n) => `<option value="${n}" ${n === size ? 'selected' : ''}>${n}</option>`).join('');
		$p.html(`
			<span class="sr-pg-info">Rows ${ctx.number(from)}–${ctx.number(to)} of ${ctx.number(total)}</span>
			<span class="sr-pg-nav">
				<button class="btn btn-default btn-xs" data-pg="first" ${page <= 1 ? 'disabled' : ''} title="First page">«</button>
				<button class="btn btn-default btn-xs" data-pg="prev" ${page <= 1 ? 'disabled' : ''} title="Previous page">‹</button>
				<span>Page ${ctx.number(page)} of ${ctx.number(pages)}</span>
				<button class="btn btn-default btn-xs" data-pg="next" ${page >= pages ? 'disabled' : ''} title="Next page">›</button>
				<button class="btn btn-default btn-xs" data-pg="last" ${page >= pages ? 'disabled' : ''} title="Last page">»</button>
			</span>
			<label class="sr-pg-size">Rows per page <select class="form-control ii-input" id="sr-pgsize">${sizes}</select></label>
		`);
	};

	const paint = () => {
		const m = mode();
		const rows = lastRows;
		const $tb = ctx.$content.find('#ii-sr-tbody');
		const $tf = ctx.$content.find('#ii-sr-tfoot');
		paintPager();
		if (!rows.length) {
			$tb.html(`<tr><td colspan="${m.cols.length}">${isoft_insights.util.empty('No rows match the filters.')}</td></tr>`);
			$tf.empty();
			return;
		}
		$tb.html(rows.map((r) => {
			const cells = m.cols.map((c, i) => {
				if (i === 0) return `<td><i class="fa fa-chevron-right ii-caret"></i><b>${esc(c.get(r))}</b></td>`;
				return cellHtml(c, r);
			}).join('');
			const grp = st.group_by === 'item' ? ` data-group="${esc(r.item_group || '')}"` : '';
			const row = `<tr class="ii-sr-row${st.with_details ? ' open' : ''}" data-key="${esc(m.keyOf(r))}"${grp}>${cells}</tr>`;
			if (!st.with_details) return row;
			const detail = detailHtml({ rows: r.details || [], total: r.details_total }, r);
			return row + `<tr class="ii-detail-row"><td colspan="${m.cols.length}">${detail}</td></tr>`;
		}).join(''));

		// Footer = totals over every filtered row (all pages), worked out on the server.
		const foot = m.cols.map((c, i) => {
			if (i === 0) return `<td>Total (${ctx.number(cint(lastTotals.count))})</td>`;
			const v = lastTotals[c.id];
			if (v == null) return '<td></td>';
			if (c.type === 'money') return `<td class="ii-num">${ctx.money(v)}</td>`;
			if (c.type === 'num') return `<td class="ii-num">${ctx.number(v)}</td>`;
			return '<td></td>';
		}).join('');
		$tf.html(`<tr class="ii-totrow">${foot}</tr>`);
	};

	const updateSortIndicators = () => {
		ctx.$content.find('.ii-sortable').each(function () {
			const col = $(this).data('sort');
			const active = st.sort.col === col;
			$(this).toggleClass('sorted', active);
			$(this).find('.ii-sort-ind').text(active ? (st.sort.dir === 'asc' ? ' ▲' : ' ▼') : '');
		});
	};

	const renderTable = () => {
		const m = mode();
		const head = m.cols.map((c) => {
			const numCls = (c.type === 'text') ? '' : 'ii-num ';
			return `<th class="${numCls}ii-sortable" data-sort="${c.id}">${esc(c.label)}<span class="ii-sort-ind"></span></th>`;
		}).join('');
		const filters = m.cols.map((c) =>
			`<td><input type="text" class="ii-colf form-control" data-col="${c.id}" value="${esc(st.colf[c.id] || '')}" placeholder="${c.type === 'text' ? '…' : '> <'}"></td>`
		).join('');

		const custTag = st.customer ? `<span class="sr-ctx"><i class="fa fa-user"></i> ${esc(custLabel())}</span>` : '';
		ctx.$content.find('#ii-sr-body').html(`
			<div class="ii-card-title" style="margin:8px 0 10px;"><i class="fa fa-shopping-cart"></i>
				${st.group_by === 'item' ? 'Sales by item' : 'Sales by transaction'} ${custTag}
				<span class="ii-pill">click a row to expand ${st.group_by === 'item' ? 'transactions' : 'items'} · filter row supports &gt; &lt; &gt;= &lt;= and 100-200</span>
			</div>
			<table class="ii-table">
				<thead><tr>${head}</tr><tr class="ii-filterrow">${filters}</tr></thead>
				<tbody id="ii-sr-tbody"></tbody>
				<tfoot id="ii-sr-tfoot"></tfoot>
			</table>
			<div class="sr-pager" id="ii-sr-pager"></div>
		`);
		updateSortIndicators();
		paint();
	};

	// ---- drill-down ----
	const detailHtml = (data, parent) => {
		const rows = (data && data.rows) || [];
		if (!rows.length) return '<div style="color:var(--ii-muted);font-size:12px;">No detail.</div>';
		if (st.group_by === 'item') {
			const lines = rows.map((d) => `
				<tr class="ii-inv-row" data-href="/app/sales-invoice/${encodeURIComponent(d.invoice)}" style="cursor:pointer;">
					<td><a href="/app/sales-invoice/${encodeURIComponent(d.invoice)}" target="_blank" rel="noopener">${esc(d.invoice)}</a></td>
					<td>${esc(d.posting_date || '')}</td>
					<td>${esc(d.customer_name || '')}</td>
					<td>${esc(d.branch || '')}</td>
					<td class="ii-num">${ctx.number(d.qty)}</td>
					<td class="ii-num">${ctx.money(d.rate)}</td>
					<td class="ii-num">${ctx.money(d.net_amount)}</td>
				</tr>`).join('');
			const total = cint(data.total);
			let capped = '';
			if (total > rows.length) {
				const more = parent && rows.length < DETAIL_MAX
					? ` <a class="sr-load-more" data-key="${esc(parent.item_code)}" data-group="${esc(parent.item_group || '')}">Show up to ${ctx.number(Math.min(total, DETAIL_MAX))}</a>`
					: ' Narrow the dates or filters to see older ones.';
				capped = `<div class="sr-capnote">Showing the latest ${ctx.number(rows.length)} of ${ctx.number(total)} transactions.${more}</div>`;
			}
			return `<table class="ii-subtable">
				<thead><tr><th>Invoice</th><th>Date</th><th>Customer</th><th>Branch</th>
					<th class="ii-num">Qty</th><th class="ii-num">Rate</th><th class="ii-num">Net Amount</th></tr></thead>
				<tbody>${lines}</tbody></table>${capped}`;
		}
		const lines = rows.map((d) => `
			<tr>
				<td>${esc(d.item_code)}</td>
				<td>${esc(d.item_name || '')}</td>
				<td>${esc(d.item_group || '')}</td>
				<td>${esc(d.warehouse || '')}</td>
				<td class="ii-num">${ctx.number(d.qty)}</td>
				<td class="ii-num">${ctx.money(d.rate)}</td>
				<td class="ii-num">${ctx.money(d.net_amount)}</td>
			</tr>`).join('');
		return `<table class="ii-subtable">
			<thead><tr><th>Item</th><th>Description</th><th>Item Group</th><th>Warehouse</th>
				<th class="ii-num">Qty</th><th class="ii-num">Rate</th><th class="ii-num">Net Amount</th></tr></thead>
			<tbody>${lines}</tbody></table>`;
	};

	ctx.$content.off('click', '.ii-inv-row').on('click', '.ii-inv-row', function (e) {
		if ($(e.target).closest('a').length) return;
		const href = $(this).data('href');
		if (href) window.open(href, '_blank', 'noopener');
	});

	ctx.$content.off('click', '.ii-sr-row').on('click', '.ii-sr-row', function () {
		const $row = $(this);
		const m = mode();
		const $next = $row.next('.ii-detail-row');
		if ($next.length) { $next.remove(); $row.removeClass('open'); return; }
		if (!st.with_details) {  // accordion: one open row at a time
			ctx.$content.find('.ii-detail-row').remove();
			ctx.$content.find('.ii-sr-row').removeClass('open');
		}
		$row.addClass('open');
		const $detail = $(`<tr class="ii-detail-row"><td colspan="${m.cols.length}"></td></tr>`);
		$row.after($detail);
		loadDetail($detail.find('td'), $row.attr('data-key'), $row.attr('data-group'));
	});

	// One row's full drill-down (items mode: up to DETAIL_MAX latest lines).
	function loadDetail($td, key, group) {
		$td.html('<div class="ii-loading" style="padding:18px"><i class="fa fa-spinner fa-spin"></i> Loading…</div>');
		ctx.api('get_sales_activity_detail', {
			group_by: st.group_by, key: key, item_group: group || null,
			from_date: st.from || null, to_date: st.to || null,
			company: ctx.app.filters().company, branch: st.branch || null,
			customer: st.customer || null, customer_group: st.customer_group || null
		}).then((data) => $td.html(detailHtml(data)))
			.catch(() => $td.html('<div style="color:var(--ii-muted)">Could not load detail.</div>'));
	}

	ctx.$content.off('click', '.sr-load-more').on('click', '.sr-load-more', function (e) {
		e.stopPropagation();
		loadDetail($(this).closest('td'), $(this).attr('data-key'), $(this).attr('data-group'));
	});

	ctx.$content.off('click', '.ii-sortable').on('click', '.ii-sortable', function () {
		const col = $(this).data('sort');
		const m = mode();
		const def = m.cols.find((c) => c.id === col);
		if (st.sort.col === col) st.sort.dir = st.sort.dir === 'asc' ? 'desc' : 'asc';
		else { st.sort.col = col; st.sort.dir = (def && def.type === 'text') ? 'asc' : 'desc'; }
		updateSortIndicators();
		st.start = 0;
		fetchPage(false);
	});

	ctx.$content.off('input', '.ii-colf').on('input', '.ii-colf', function () {
		st.colf[$(this).data('col')] = $(this).val();
		debouncedFetch();
	});

	ctx.$content.off('click', '#ii-sr-pager [data-pg]').on('click', '#ii-sr-pager [data-pg]', function () {
		const size = cint(st.page_length), total = cint(lastTotals.count);
		const lastStart = Math.max(0, Math.floor((total - 1) / size) * size);
		const pg = $(this).data('pg');
		st.start = pg === 'first' ? 0 : pg === 'prev' ? Math.max(0, st.start - size)
			: pg === 'next' ? Math.min(lastStart, st.start + size) : lastStart;
		fetchPage(false);
	});

	ctx.$content.off('change', '#sr-pgsize').on('change', '#sr-pgsize', function () {
		st.page_length = cint($(this).val()) || 100;
		st.start = 0;
		fetchPage(false);
	});

	// ---- load ----
	// fetchPage(true): top filters changed -> rebuild the table and the KPI cards.
	// fetchPage(false): page / sort / search / column filter -> refresh rows + footer only,
	// keeping the filter inputs (and their focus) in place.
	function fetchPage(full) {
		const seq = ++reqSeq;
		const $body = ctx.$content.find('#ii-sr-body');
		const hasTable = !full && ctx.$content.find('#ii-sr-tbody').length;
		if (hasTable) $body.addClass('sr-busy');
		else $body.html('<div class="ii-loading"><i class="fa fa-spinner fa-spin"></i> Loading…</div>');

		ctx.api('get_sales_activity', Object.assign(queryArgs(), {
			start: st.start, page_length: st.page_length, with_kpis: full ? 1 : 0
		})).then((data) => {
			if (seq !== reqSeq) return;  // a newer request is on its way
			lastRows = (data && data.rows) || [];
			lastTotals = (data && data.totals) || {};
			st.start = cint(data && data.start);
			if (full) renderKpis((data && data.kpis) || lastTotals, data && data.currency);
			$body.removeClass('sr-busy');
			if (hasTable) paint(); else renderTable();
		}).catch(() => {
			if (seq !== reqSeq) return;
			$body.removeClass('sr-busy').html(isoft_insights.util.empty('Could not load sales. Try a shorter date range, then Refresh.'));
		});
	}

	function load() {
		clearTimeout(debounceTimer);
		st.start = 0;
		fetchPage(true);
	}

	ctx.$content.find('#sr-from').on('change', function () { st.from = $(this).val(); load(); });
	ctx.$content.find('#sr-to').on('change', function () { st.to = $(this).val(); load(); });
	ctx.$content.find('#sr-branch').on('change', function () { st.branch = $(this).val(); load(); });
	ctx.$content.find('#sr-cgroup').on('change', function () { st.customer_group = $(this).val(); load(); });
	ctx.$content.find('#sr-groupby').on('change', function () {
		st.group_by = $(this).val(); st.colf = {}; st.sort = { col: null, dir: 'desc' };
		ctx.$content.find('#sr-details-label').text(detailsLabel());
		load();
	});
	ctx.$content.find('#sr-details').on('change', function () {
		st.with_details = $(this).is(':checked');
		fetchPage(false);
	});
	ctx.$content.find('#sr-reload').on('click', load);
	ctx.$content.find('#sr-search').on('input', function () { st.search = $(this).val(); debouncedFetch(); });

	// ---- export / print: every filtered row in the on-screen order; lines too when ticked ----
	const reportTitle = () => (st.group_by === 'item' ? 'Sales by Item' : 'Sales by Transaction')
		+ (st.with_details ? (st.group_by === 'item' ? ' with Transactions' : ' with Items') : '');
	const metaLines = () => {
		const l = [`Período: ${st.from || '—'} → ${st.to || '—'}`];
		if (st.branch) l.push(`Branch: ${st.branch}`);
		if (st.customer_group) l.push(`Customer Group: ${st.customer_group}`);
		if (st.customer) l.push(`Customer: ${custLabel()}`);
		return l;
	};

	// Excel: built on the server from every filtered row (all pages), in the on-screen order.
	ctx.$content.find('#sr-xlsx').on('click', function () {
		if (!cint(lastTotals.count)) { frappe.msgprint(__('Nothing to export.')); return; }
		const m = mode();
		frappe.call({
			method: isoft_insights.METHOD + 'export_sales_activity_xlsx',
			args: Object.assign(queryArgs(), {
				columns: JSON.stringify(m.cols.map((c) => ({ id: c.id, label: c.label })))
			}),
			freeze: true, freeze_message: __('Building Excel…')
		}).then((r) => isoft_insights.saveXlsx(r.message));
	});

	// Print: every filtered row, up to PRINT_MAX (a bigger print would hang the browser).
	ctx.$content.find('#sr-print').on('click', function () {
		const total = cint(lastTotals.count);
		if (!total) { frappe.msgprint(__('Nothing to print.')); return; }
		if (total > PRINT_MAX) {
			frappe.msgprint(__('{0} rows is too many to print (limit {1}). Narrow the filters or use Export to Excel.',
				[ctx.number(total), ctx.number(PRINT_MAX)]));
			return;
		}
		const linesNote = st.with_details ? __(' rows and lines together') : ' rows';
		frappe.call({
			method: isoft_insights.METHOD + 'get_sales_activity_all',
			args: queryArgs(),
			freeze: true, freeze_message: __('Preparing print…')
		}).then((r) => {
			const res = r.message || {};
			if (res.too_many) {
				frappe.msgprint(st.with_details
					? __('Too much to print: the limit is {0}{1}. Narrow the filters, untick "{2}", or use Export to Excel.',
						[ctx.number(res.max), linesNote, detailsLabel()])
					: __('Too much to print: the limit is {0}{1}. Narrow the filters or use Export to Excel.',
						[ctx.number(res.max), linesNote]));
				return;
			}
			printRows(res.rows || []);
		});
	});

	const printRows = (rows) => {
		const m = mode();
		const fmt = (v, type) => type === 'money' ? ctx.money(v) : type === 'num' ? ctx.number(v) : (v == null ? '' : String(v));
		const dcols = DETAIL_COLS[st.group_by];
		const data = [];
		rows.forEach((r) => {
			data.push(m.cols.map((c) => fmt(c.get(r), c.type)));
			if (st.with_details && (r.details || []).length) {
				data.push({ sub: {
					columns: dcols.map((d) => ({ label: d.label, num: d.type !== 'text' })),
					rows: r.details.map((d) => dcols.map((dc) => fmt(d[dc.id], dc.type)))
				} });
			}
		});
		// Totals row
		const totals = m.cols.map((c, i) => {
			if (i === 0) return `Total (${rows.length})`;
			if (c.type === 'money') return ctx.money(rows.reduce((a, r) => a + flt(c.get(r)), 0));
			if (c.type === 'num') return ctx.number(rows.reduce((a, r) => a + flt(c.get(r)), 0));
			return '';
		});
		data.push(totals);
		isoft_insights.printTable({
			title: reportTitle(),
			company: (ctx.app.state.company || 'All Companies'),
			meta: metaLines(),
			columns: m.cols.map((c) => ({ label: c.label, num: c.type !== 'text' })),
			rows: data,
			landscape: true
		});
	};

	load();
};

function startOfYear() {
	const d = frappe.datetime.str_to_obj(frappe.datetime.get_today());
	return frappe.datetime.obj_to_str(new Date(d.getFullYear(), 0, 1));
}

function injectStyles() {
	if (document.getElementById('ii-sr-styles')) return;
	$('head').append(`<style id="ii-sr-styles">
		.ii-table th.ii-sortable { cursor: pointer; user-select: none; white-space: nowrap; }
		.ii-table th.ii-sortable:hover { color: var(--ii-primary); }
		.ii-table th.ii-sortable.sorted { color: var(--ii-primary); }
		.ii-table th .ii-sort-ind { font-size: 10px; }
		.ii-sr-row { cursor: pointer; }
		.ii-sr-row .ii-caret { transition: transform .2s; color: var(--ii-muted); margin-right: 7px; font-size: 11px; }
		.ii-sr-row.open .ii-caret { transform: rotate(90deg); color: var(--ii-primary); }
		.ii-sr-row.open > td { background: var(--ii-soft-solid); }
		.sr-link-wrap { display: inline-block; min-width: 160px; }
		.sr-link-wrap .form-group { margin-bottom: 0 !important; }
		.sr-link-wrap .control-label, .sr-link-wrap .help-box { display: none !important; }
		.sr-link-wrap input { height: 32px; border: 1px solid var(--ii-border) !important; border-radius: 9px !important; }
		.sr-more { display: inline-block; margin-left: 4px; padding: 1px 6px; border-radius: 20px; font-size: 11px;
			font-weight: 700; background: var(--ii-bg); color: var(--ii-muted); border: 1px solid var(--ii-border); cursor: help; }
		.sr-ctx { display: inline-flex; align-items: center; gap: 5px; margin-left: 8px; padding: 2px 9px; border-radius: 20px;
			font-size: 12px; font-weight: 600; background: var(--ii-primary); color: #fff; }
		#ii-sr-body.sr-busy #ii-sr-tbody { opacity: .45; pointer-events: none; transition: opacity .15s; }
		.sr-pager { display: flex; align-items: center; flex-wrap: wrap; gap: 14px; padding: 10px 2px 2px;
			font-size: 12px; color: var(--ii-muted); }
		.sr-pager:empty { display: none; }
		.sr-pg-nav { display: inline-flex; align-items: center; gap: 6px; margin-left: auto; }
		.sr-pg-nav .btn { min-width: 28px; }
		.sr-pg-size { display: inline-flex; align-items: center; gap: 6px; margin: 0; font-weight: 500; }
		.sr-pg-size select { width: 72px !important; min-width: 0 !important; height: 28px; padding: 2px 6px; }
		.sr-capnote { margin-top: 6px; font-size: 12px; color: var(--ii-muted); }
		.sr-capnote .sr-load-more { cursor: pointer; font-weight: 600; margin-left: 4px; }
		.sr-check { display: inline-flex; align-items: center; gap: 6px; margin: 0; font-weight: 500; cursor: pointer; white-space: nowrap; }
		.sr-check input { margin: 0; }
	</style>`);
}
})();
