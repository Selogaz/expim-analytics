// Дашборд собственника: vanilla JS, без сборки.
const $ = (s, r = document) => r.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const nf = new Intl.NumberFormat("ru-RU");
const money = (v) => (v == null ? "—" : nf.format(v).replace(/−|-/, "−").replace(/ | /g, " ") + " ₽");
const pct = (v) => (v == null ? "—" : (v * 100).toFixed(1).replace(".", ",") + " %");
const qty = (v) => nf.format(v) + " шт";
const dmy = (iso) => (iso ? iso.split("-").reverse().join(".") : "");
const signCls = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const MP = { ozon: "Ozon", wb: "Wildberries" };
const mpName = (c) => MP[c] || c;
const EXP = { commission: "Комиссия", logistics: "Логистика", ads: "Реклама" };

const state = { from: "", to: "", tab: "overview", data: null, expanded: new Set(), showCancelled: false, loading: true, error: null };

async function api(path, opts) {
  let res;
  try {
    res = await fetch(path, opts);
  } catch (e) {
    throw new Error("Нет связи с сервером. Проверьте, что он запущен.");
  }
  let body = null;
  try { body = await res.json(); } catch (e) { /* пустой ответ */ }
  if (!res.ok) {
    const d = body && body.detail;
    const msg = Array.isArray(d) ? d.map(validationMsg).join("; ") : d || `Ошибка сервера (${res.status})`;
    const err = new Error(msg);
    err.status = res.status;
    throw err;
  }
  return body;
}

// Ошибки валидации FastAPI/pydantic -> по-русски для формы.
const FIELD = { date: "Дата", product_id: "Товар", marketplace: "Площадка", qty: "Количество", unit_price: "Цена",
  unit_cost: "Цена", commission: "Комиссия", logistics: "Логистика", ads: "Реклама" };
function validationMsg(x) {
  const f = FIELD[x.loc?.[x.loc.length - 1]] || x.loc?.join(".") || "Поле";
  const c = x.ctx || {};
  const why = { greater_than: `должно быть больше ${c.gt}`, greater_than_equal: `не может быть меньше ${c.ge}`,
    less_than_equal: `не может быть больше ${c.le}` }[x.type]
    || (x.type?.startsWith("int") ? "должно быть целым числом" : x.type?.startsWith("date") ? "некорректная дата" : x.msg);
  return `${f}: ${why}`;
}

const qs = (extra = {}) => {
  const p = new URLSearchParams();
  if (state.from) p.set("date_from", state.from);
  if (state.to) p.set("date_to", state.to);
  for (const [k, v] of Object.entries(extra)) if (v != null && v !== "") p.set(k, v);
  const s = p.toString();
  return s ? "?" + s : "";
};

async function loadAll() {
  state.loading = true; state.error = null; render();
  try {
    const [pnl, stock, receipts, sales, products] = await Promise.all([
      api("/api/pnl" + qs()), api("/api/stock" + qs()), api("/api/receipts" + qs({ include_cancelled: state.showCancelled })),
      api("/api/sales" + qs({ include_cancelled: state.showCancelled })), state.data ? Promise.resolve(state.data.products) : api("/api/products"),
    ]);
    state.data = { pnl, stock, receipts: receipts.receipts, sales: sales.sales, products };
  } catch (e) {
    state.error = e.message;
  }
  state.loading = false;
  render();
}

// ---------- рендер ----------
function render() {
  const banner = $("#banner");
  banner.hidden = !state.error;
  if (state.error) banner.innerHTML = `<span>${esc(state.error)}</span><button class="btn" id="retry" type="button">Повторить</button>`;
  $("#retry")?.addEventListener("click", loadAll);

  document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === state.tab));
  $("#preset-all").classList.toggle("active", !state.from && !state.to);

  if (!state.data) {
    $("#kpis").innerHTML = "";
    $("#view").innerHTML = state.loading ? `<div class="loading">Загрузка…</div>` : `<div class="empty">Нет данных</div>`;
    return;
  }
  renderKpis();
  renderUnallocBanner();
  const v = { overview: viewOverview, sales: viewSales, receipts: viewReceipts, stock: viewStock }[state.tab];
  $("#view").innerHTML = (state.loading ? `<div class="loading">Обновление…</div>` : "") + v();
}

function renderUnallocBanner() {
  const bad = state.data.sales.filter((x) => x.unallocated_qty > 0 && !x.cancelled_at);
  const el = $("#unalloc-banner");
  el.hidden = !bad.length;
  if (!bad.length) return;
  const units = bad.reduce((a, x) => a + x.unallocated_qty, 0);
  el.innerHTML = `<span>Есть продажи без полной себестоимости: ${bad.length} (не покрыто партиями ${units} шт) — прибыль по ним завышена. Проверьте, все ли поступления внесены.</span><button class="btn" id="to-sales" type="button">Открыть «Продажи»</button>`;
  $("#to-sales").addEventListener("click", () => { state.tab = "sales"; render(); });
}

function renderKpis() {
  const t = state.data.pnl.total, st = state.data.stock.total;
  const items = [
    ["revenue", "Выручка", money(t.revenue), "", ""],
    ["cogs", "Себестоимость (FIFO)", money(t.cogs), "", ""],
    ["expenses", "Расходы", money(t.expenses), "", ""],
    ["profit", "Прибыль", money(t.profit), signCls(t.profit), ""],
    ["margin", "Маржинальность", pct(t.margin), signCls(t.margin), "прибыль / выручка"],
    ["stock", "Деньги в остатках", money(st.value), "", `${qty(st.qty)}, на ${state.to ? dmy(state.to) : "сегодня"}`],
  ];
  $("#kpis").innerHTML = items.map(([m, l, v, c, h]) =>
    `<button class="kpi" type="button" data-metric="${m}"><div class="label">${l}</div><div class="value ${c}">${v}</div><div class="hint">${h || "Из чего сложилось →"}</div></button>`).join("");
}

const empty = (t) => `<div class="empty">${t}</div>`;

function viewOverview() {
  const { pnl } = state.data;
  if (!pnl.rows.length) return empty("За выбранный период продаж нет.");
  return `<div class="grid2">${blockProfit(pnl)}${blockExpenses(pnl)}</div>${blockPnl(pnl)}`;
}

function blockProfit(pnl) {
  const rows = [...pnl.by_product].sort((a, b) => b.profit - a.profit);
  const max = Math.max(1, ...rows.map((r) => Math.abs(r.profit)));
  const hasNeg = rows.some((r) => r.profit < 0);
  const html = rows.map((r) => {
    const w = (Math.abs(r.profit) / max) * (hasNeg ? 50 : 100);
    const style = r.profit < 0 ? `right:50%;width:${w}%` : `left:${hasNeg ? 50 : 0}%;width:${w}%`;
    return `<div class="bar-row"><div class="bar-label" title="${esc(r.product_name)}">${esc(r.product_name)}</div>
      <div class="bar-track">${hasNeg ? '<div class="bar-mid" style="left:50%"></div>' : ""}<div class="bar-fill ${r.profit < 0 ? "neg" : ""}" style="${style}"></div></div>
      <div class="num ${signCls(r.profit)}">${money(r.profit)}</div></div>`;
  }).join("");
  return `<div class="card"><h3>Прибыль по товарам</h3>${html}</div>`;
}

function blockExpenses(pnl) {
  const rows = [...pnl.by_marketplace].sort((a, b) => b.expenses - a.expenses);
  const max = Math.max(1, ...rows.map((r) => r.expenses));
  const legend = `<div class="legend">${Object.entries(EXP).map(([k, l]) => `<span><i class="seg ${k}"></i>${l}</span>`).join("")}</div>`;
  const html = rows.map((r) => {
    const segs = ["commission", "logistics", "ads"].map((k) => r[k] > 0 ? `<div class="seg ${k}" style="width:${(r[k] / max) * 100}%" title="${EXP[k]}: ${money(r[k])}"></div>` : "").join("");
    return `<div class="stack-row"><div class="stack-head"><b>${esc(mpName(r.marketplace))}</b><span>${money(r.expenses)}</span></div>
      <div class="stack">${segs}</div>
      <div class="stack-det">${["commission", "logistics", "ads"].map((k) => `${EXP[k]} ${money(r[k])}`).join(" · ")}</div></div>`;
  }).join("");
  return `<div class="card"><h3>Расходы по площадкам</h3>${legend}${html}</div>`;
}

function blockPnl(pnl) {
  const row = (r, cls) => `<tr class="${cls}" ${r.product_id != null ? `data-pid="${r.product_id}" data-mp="${esc(r.marketplace)}"` : ""}>
    <td>${esc(r.product_name ?? "Итого")}</td><td>${r.marketplace ? esc(mpName(r.marketplace)) : ""}</td>
    <td class="num">${money(r.revenue)}</td><td class="num">${money(r.cogs)}</td><td class="num">${money(r.commission)}</td>
    <td class="num">${money(r.logistics)}</td><td class="num">${money(r.ads)}</td>
    <td class="num ${signCls(r.profit)}">${money(r.profit)}</td><td class="num">${pct(r.margin)}</td></tr>`;
  return `<div class="card"><h3>P&amp;L: товар × площадка <span class="note">клик по строке — детализация прибыли</span></h3><div class="table-wrap"><table>
    <thead><tr><th>Товар</th><th>Площадка</th><th class="num">Выручка</th><th class="num">Себест.</th><th class="num">Комиссия</th><th class="num">Логистика</th><th class="num">Реклама</th><th class="num">Прибыль</th><th class="num">Маржа</th></tr></thead>
    <tbody>${pnl.rows.map((r) => row(r, "click")).join("")}</tbody>
    <tfoot>${row(pnl.total, "total")}</tfoot></table></div></div>`;
}

// Сторно: переключатель, пометки и кнопки действий в строках.
const cancelToggle = () => `<label class="toggle-cancelled"><input type="checkbox" id="show-cancelled" ${state.showCancelled ? "checked" : ""}> Показать отменённые</label>`;
const replacesBadge = (x) => (x.replaces_id ? `<span class="badge info">исправляет #${x.replaces_id}</span>` : "");
const cancelNote = (x) => (x.cancelled_at ? `<div class="cancel-reason">Отменено ${esc(x.cancelled_at.slice(0, 10).split("-").reverse().join("."))}: ${esc(x.cancel_reason)}</div>` : "");
const rowActions = (kind, x) => (x.cancelled_at ? "" : `<button class="btn sm" type="button" data-act="correct" data-kind="${kind}" data-id="${x.id}">Исправить</button> <button class="btn sm danger-o" type="button" data-act="cancel" data-kind="${kind}" data-id="${x.id}">Отменить</button>`);

function viewSales() {
  const sales = state.data.sales;
  if (!sales.length) return cancelToggle() + empty("Продаж за период нет.");
  const body = [...sales].reverse().map((s) => {
    const open = state.expanded.has(s.id);
    const badges = replacesBadge(s) + (s.expenses_missing && !s.cancelled_at ? `<span class="badge">расходы не внесены</span>` : "") +
      (s.unallocated_qty > 0 && !s.cancelled_at ? `<span class="badge red">не хватает остатка: ${s.unallocated_qty} шт</span>` : "");
    let detail = "";
    if (open) {
      // Колонки: Дата | Товар | Площадка | Кол-во × цена | Выручка | Себест. | Расходы | Прибыль
      const al = s.allocations.map((a) => `<tr class="sub"><td></td><td colspan="2">FIFO: партия от ${dmy(a.receipt_date)}</td><td class="num">${a.qty} × ${money(a.unit_cost)}</td><td></td><td class="num">${money(a.amount)}</td><td colspan="3"></td></tr>`).join("");
      const ex = s.expense_items.map((e) => `<tr class="sub"><td></td><td colspan="2">Расход: ${EXP[e.type] || esc(e.type)}</td><td colspan="3"></td><td class="num">${money(e.amount)}</td><td colspan="2"></td></tr>`).join("");
      detail = (al || ex) ? al + ex : `<tr class="sub"><td></td><td colspan="8">Нет списаний и расходов</td></tr>`;
    }
    return `<tr class="click${s.cancelled_at ? " cancelled" : ""}" data-sale="${s.id}"><td><span class="toggle">${open ? "▾" : "▸"}</span>${dmy(s.date)}</td><td>${esc(s.product_name)}${badges}${cancelNote(s)}</td><td>${esc(mpName(s.marketplace))}</td>
      <td class="num">${s.qty} × ${money(s.unit_price)}</td><td class="num">${money(s.revenue)}</td><td class="num">${money(s.cogs)}</td><td class="num">${money(s.expenses)}</td><td class="num ${signCls(s.profit)}">${money(s.profit)}</td><td class="num nowrap">${rowActions("sales", s)}</td></tr>${detail}`;
  }).join("");
  return cancelToggle() + `<div class="card"><div class="table-wrap"><table><thead><tr><th>Дата</th><th>Товар</th><th>Площадка</th><th class="num">Кол-во × цена</th><th class="num">Выручка</th><th class="num">Себест.</th><th class="num">Расходы</th><th class="num">Прибыль</th><th></th></tr></thead><tbody>${body}</tbody></table></div></div>`;
}

function viewReceipts() {
  const r = state.data.receipts;
  if (!r.length) return cancelToggle() + empty("Поступлений за период нет.");
  const body = [...r].reverse().map((x) => `<tr class="${x.cancelled_at ? "cancelled" : ""}"><td>${dmy(x.date)}</td><td>${esc(x.product_name)}${replacesBadge(x)}${cancelNote(x)}</td><td class="num">${x.qty}</td><td class="num">${money(x.unit_cost)}</td><td class="num">${money(x.amount)}</td>
    <td class="num">${x.cancelled_at ? "—" : `${x.remaining_qty} шт${x.remaining_qty === 0 ? ' <span class="muted">(израсходована)</span>' : ""}`}</td><td class="num nowrap">${rowActions("receipts", x)}</td></tr>`).join("");
  return cancelToggle() + `<div class="card"><div class="table-wrap"><table><thead><tr><th>Дата</th><th>Товар</th><th class="num">Кол-во</th><th class="num">Цена за шт</th><th class="num">Сумма</th><th class="num">Остаток партии</th><th></th></tr></thead><tbody>${body}</tbody></table></div></div>`;
}

function viewStock() {
  const st = state.data.stock;
  const on = st.as_of ? `на ${dmy(st.as_of)}` : "на сегодня";
  if (!st.batches.length) return empty(`Остатков ${on} нет.`);
  const byP = st.by_product.map((p) => `<tr><td>${esc(p.product_name)}</td><td class="num">${qty(p.qty)}</td><td class="num">${money(p.value)}</td></tr>`).join("");
  const byB = st.batches.map((b) => `<tr><td>${esc(b.product_name)}</td><td>партия от ${dmy(b.date)}</td><td class="num">${b.qty} из ${b.qty_in} шт</td><td class="num">${money(b.unit_cost)}</td><td class="num">${money(b.value)}</td></tr>`).join("");
  return `<div class="card"><h3>Остатки по товарам <span class="note">${on}</span></h3><table><thead><tr><th>Товар</th><th class="num">Кол-во</th><th class="num">Стоимость</th></tr></thead><tbody>${byP}</tbody>
    <tfoot><tr><td>Итого</td><td class="num">${qty(st.total.qty)}</td><td class="num">${money(st.total.value)}</td></tr></tfoot></table></div>
    <div class="card"><h3>Остатки по партиям</h3><div class="table-wrap"><table><thead><tr><th>Товар</th><th>Партия</th><th class="num">Остаток</th><th class="num">Цена за шт</th><th class="num">Стоимость</th></tr></thead><tbody>${byB}</tbody>
    <tfoot><tr><td colspan="4">Итого</td><td class="num">${money(st.total.value)}</td></tr></tfoot></table></div></div>`;
}

// ---------- панель «из чего сложилось» ----------
const METRIC_TITLE = { revenue: "Выручка", cogs: "Себестоимость (FIFO)", expenses: "Расходы", profit: "Прибыль", stock: "Деньги в остатках", margin: "Маржинальность" };

async function openPanel(metric, extra = {}, subtitle = "") {
  const m = metric === "margin" ? "profit" : metric;
  $("#panel-title").textContent = METRIC_TITLE[metric] + (subtitle ? ` — ${subtitle}` : "");
  $("#panel-body").innerHTML = `<div class="loading">Загрузка…</div>`;
  $("#panel").hidden = false; $("#overlay").hidden = false;
  try {
    const d = await api("/api/breakdown" + qs({ metric: m, ...extra }));
    $("#panel-body").innerHTML = breakdownHtml(d, metric === "margin");
  } catch (e) {
    $("#panel-body").innerHTML = `<div class="form-error">${esc(e.message)}</div>`;
  }
}
const closePanel = () => { $("#panel").hidden = true; $("#overlay").hidden = true; };

function breakdownHtml(d, isMargin) {
  const items = d.items;
  if (!items.length) return empty("Нет операций за выбранный период.");
  let head, rows;
  const sub = (cols, label, right, amt) => `<tr class="sub"><td></td><td colspan="${cols}">${label}</td><td class="num">${right}</td><td class="num">${amt}</td></tr>`;
  if (d.metric === "stock") {
    head = "<th>Партия</th><th>Товар</th><th class='num'>Кол-во × цена</th><th class='num'>Сумма</th>";
    rows = items.map((i) => `<tr><td>от ${dmy(i.date)}</td><td>${esc(i.product_name)}</td><td class="num">${i.qty} × ${money(i.unit_cost)}</td><td class="num">${money(i.amount)}</td></tr>`).join("");
  } else if (d.metric === "expenses") {
    head = "<th>Дата</th><th>Тип</th><th>Площадка</th><th>Товар</th><th class='num'>Сумма</th>";
    rows = items.map((i) => `<tr><td>${dmy(i.date)}</td><td>${EXP[i.type] || esc(i.type)}</td><td>${esc(mpName(i.marketplace))}</td><td>${esc(i.product_name)}</td><td class="num">${money(i.amount)}</td></tr>`).join("");
  } else {
    const isProfit = d.metric === "profit";
    head = `<th>Дата</th><th>Товар / площадка</th><th class='num'>Кол-во × цена</th>${isProfit ? "<th class='num'>Выручка</th><th class='num'>Себест.</th><th class='num'>Расходы</th>" : ""}<th class='num'>Сумма</th>`;
    rows = items.map((i) => {
      let r = `<tr><td>${dmy(i.date)}</td><td>${esc(i.product_name)}<div class="muted">${esc(mpName(i.marketplace))}</div></td><td class="num">${i.qty} × ${money(i.unit_price)}</td>
        ${isProfit ? `<td class="num">${money(i.revenue)}</td><td class="num">${money(i.cogs)}</td><td class="num">${money(i.expenses)}</td>` : ""}<td class="num ${isProfit ? signCls(i.amount) : ""}">${money(i.amount)}</td></tr>`;
      const colspan = isProfit ? 5 : 2;
      if (d.metric === "cogs" || isProfit) {
        r += i.allocations.map((a) => `<tr class="sub"><td></td><td colspan="${isProfit ? 2 : 1}">FIFO: партия от ${dmy(a.receipt_date)}</td><td class="num">${a.qty} × ${money(a.unit_cost)}</td>${isProfit ? "<td></td><td></td>" : ""}<td class="num">${money(a.amount)}</td></tr>`).join("");
        if (i.unallocated_qty > 0) r += `<tr class="sub"><td></td><td colspan="${colspan}"><span class="badge red">не хватает остатка: ${i.unallocated_qty} шт</span></td></tr>`;
      }
      return r;
    }).join("");
  }
  const note = isMargin ? `<div class="muted" style="margin-bottom:10px">Маржинальность = прибыль / выручка. Ниже — операции, из которых складывается прибыль.</div>` : "";
  return `${note}<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${rows}</tbody></table></div>
    <div class="total-line"><span>Итого</span><span class="${d.metric === "profit" ? signCls(d.total) : ""}">${money(d.total)}</span></div>`;
}

// ---------- модалки ----------
function modal(html) {
  const root = $("#modal-root");
  root.innerHTML = `<div class="modal-back"><div class="modal" role="dialog" aria-modal="true">${html}</div></div>`;
  const close = () => { root.innerHTML = ""; };
  root.querySelector(".modal-back").addEventListener("mousedown", (e) => { if (e.target.classList.contains("modal-back")) close(); });
  root.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", close));
  return { root, close };
}

function confirmReset() {
  const { root, close } = modal(`<h2>Сбросить к тестовым данным?</h2><p>Все добавленные вручную поступления и продажи будут удалены, данные вернутся к исходным.</p>
    <div class="form-error" id="f-err" hidden></div>
    <div class="modal-actions"><button class="btn" data-close type="button">Отмена</button><button class="btn danger" id="do-reset" type="button">Сбросить</button></div>`);
  $("#do-reset", root).addEventListener("click", async (e) => {
    e.target.disabled = true;
    try {
      await api("/api/reset", { method: "POST" });
      close(); state.expanded.clear(); await loadAll(); toast("Данные сброшены к тестовым");
    } catch (err) { const el = $("#f-err", root); el.hidden = false; el.textContent = err.message; e.target.disabled = false; }
  });
}

function confirmCancel(kind, x) {
  const label = kind === "sales" ? `продажу #${x.id} от ${dmy(x.date)}` : `поступление #${x.id} от ${dmy(x.date)}`;
  const { root, close } = modal(`<h2>Отменить ${label}?</h2><p>Запись не удаляется: она останется в истории («Показать отменённые»), но исключается из расчётов.</p>
    <form id="f" novalidate><div class="form-error" id="f-err" hidden></div>
    <label class="field"><span>Причина отмены</span><input name="reason" type="text" maxlength="500" required></label>
    <div class="modal-actions"><button class="btn" data-close type="button">Назад</button><button class="btn danger" type="submit">Отменить запись</button></div></form>`);
  $("#f", root).addEventListener("submit", async (e) => {
    e.preventDefault();
    const err = $("#f-err", root), btn = $("button[type=submit]", root), reason = e.target.elements.reason.value.trim();
    if (!reason) { err.hidden = false; err.textContent = "Укажите причину отмены."; return; }
    btn.disabled = true; err.hidden = true;
    try {
      const res = await api(`/api/${kind}/${x.id}/cancel`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ reason }) });
      close(); await loadAll(); toast("Запись отменена");
      if (res?.warnings?.length) toast(res.warnings, "warn");
    } catch (ex) { err.hidden = false; err.textContent = ex.message; btn.disabled = false; }
  });
  $("input[name=reason]", root).focus();
}

function openForm(kind, old = null) {
  const isSale = kind === "sale";
  const v = old || { product_id: null, marketplace: null, date: new Date().toISOString().slice(0, 10), qty: "", unit_price: "", unit_cost: "",
    commission: 0, logistics: 0, ads: 0 };
  if (old && isSale) Object.assign(v, old.expenses_by_type);
  const prods = state.data?.products?.products || [];
  const mps = state.data?.products?.marketplaces || [{ code: "ozon", name: "Ozon" }, { code: "wb", name: "Wildberries" }];
  const num = (n, label, min = 0, val = "") => `<label class="field"><span>${label}</span><input name="${n}" type="number" min="${min}" step="1" value="${val}" required></label>`;
  const { root, close } = modal(`<h2>${old ? `Исправление ${isSale ? "продажи" : "поступления"} #${old.id}` : isSale ? "Новая продажа" : "Новое поступление"}</h2>
    ${old ? `<p class="muted">Старая запись будет отменена (останется в истории), вместо неё создастся новая.</p>` : ""}<form id="f" novalidate>
    <div class="form-error" id="f-err" hidden></div>
    <label class="field"><span>Товар</span><select name="product_id">${prods.map((p) => `<option value="${p.id}"${p.id === v.product_id ? " selected" : ""}>${esc(p.name)}</option>`).join("")}</select></label>
    ${isSale ? `<label class="field"><span>Площадка</span><select name="marketplace">${mps.map((m) => `<option value="${esc(m.code)}"${m.code === v.marketplace ? " selected" : ""}>${esc(m.name)}</option>`).join("")}</select></label>` : ""}
    <label class="field"><span>Дата</span><input name="date" type="date" value="${v.date}" required></label>
    <div class="field-row">${num("qty", "Количество, шт", 1, v.qty)}${num(isSale ? "unit_price" : "unit_cost", isSale ? "Цена продажи за шт, ₽" : "Цена закупки за шт, ₽", 0, isSale ? v.unit_price : v.unit_cost)}</div>
    ${isSale ? `<div class="field-row3">${num("commission", "Комиссия, ₽", 0, v.commission)}${num("logistics", "Логистика, ₽", 0, v.logistics)}${num("ads", "Реклама, ₽", 0, v.ads)}</div>` : ""}
    ${old ? `<label class="field"><span>Причина исправления</span><input name="reason" type="text" maxlength="500" required></label>` : ""}
    <div class="modal-actions"><button class="btn" data-close type="button">Отмена</button><button class="btn primary" type="submit">Сохранить</button></div></form>`);
  $("#f", root).addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target, err = $("#f-err", root), btn = $("button[type=submit]", f);
    const body = {};
    for (const el of f.elements) {
      if (!el.name) continue;
      if (el.value === "") { err.hidden = false; err.textContent = "Заполните все поля."; return; }
      body[el.name] = el.type === "number" || el.name === "product_id" ? Number(el.value) : el.value;
      if (el.name === "reason" && !el.value.trim()) { err.hidden = false; err.textContent = "Укажите причину исправления."; return; }
    }
    btn.disabled = true; err.hidden = true;
    try {
      const url = (isSale ? "/api/sales" : "/api/receipts") + (old ? `/${old.id}/correct` : "");
      const res = await api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      close(); await loadAll(); toast(old ? "Запись исправлена" : isSale ? "Продажа добавлена" : "Поступление добавлено");
      if (res?.warnings?.length) toast(res.warnings, "warn");
    } catch (ex) { err.hidden = false; err.textContent = ex.message; btn.disabled = false; }
  });
}

let toastTimer;
function toast(msg, kind = "") {
  const t = $("#toast"); t.hidden = false; t.className = "toast" + (kind ? " " + kind : "");
  clearTimeout(toastTimer);
  if (kind === "warn") {  // предупреждения не исчезают сами: закрываются кликом
    const list = [].concat(msg);
    t.innerHTML = `<strong>Сохранено, но есть замечания</strong><ul>${list.map((m) => `<li>${esc(m)}</li>`).join("")}</ul><button class="btn" type="button" id="toast-close">Понятно</button>`;
    $("#toast-close").addEventListener("click", () => { t.hidden = true; });
    return;
  }
  t.textContent = msg; toastTimer = setTimeout(() => { t.hidden = true; }, 3000);
}

// ---------- события ----------
function setPeriod(from, to) {
  if (from && to && from > to) { toast("Дата «с» позже даты «по» — период не изменён"); from = state.from; to = state.to; }
  state.from = from; state.to = to; $("#date-from").value = from; $("#date-to").value = to; loadAll();
}
$("#preset-all").addEventListener("click", () => setPeriod("", ""));
$("#date-from").addEventListener("change", (e) => setPeriod(e.target.value, state.to));
$("#date-to").addEventListener("change", (e) => setPeriod(state.from, e.target.value));
$("#btn-reset").addEventListener("click", confirmReset);
$("#btn-add-receipt").addEventListener("click", () => openForm("receipt"));
$("#btn-add-sale").addEventListener("click", () => openForm("sale"));
$("#tabs").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) { state.tab = b.dataset.tab; render(); } });
$("#kpis").addEventListener("click", (e) => { const k = e.target.closest(".kpi"); if (k) openPanel(k.dataset.metric); });
$("#panel-close").addEventListener("click", closePanel);
$("#overlay").addEventListener("click", closePanel);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closePanel(); $("#modal-root").innerHTML = ""; } });
$("#view").addEventListener("change", (e) => {
  if (e.target.id === "show-cancelled") { state.showCancelled = e.target.checked; loadAll(); }
});
$("#view").addEventListener("click", (e) => {
  const act = e.target.closest("button[data-act]");
  if (act) {
    const kind = act.dataset.kind, id = Number(act.dataset.id);
    const x = state.data[kind].find((r) => r.id === id);
    return act.dataset.act === "cancel" ? confirmCancel(kind, x) : openForm(kind === "sales" ? "sale" : "receipt", x);
  }
  const pr = e.target.closest("tr[data-pid]");
  if (pr) {
    const name = pr.children[0].textContent, mp = pr.children[1].textContent;
    return openPanel("profit", { product_id: pr.dataset.pid, marketplace: pr.dataset.mp }, `${name}, ${mp}`);
  }
  const sr = e.target.closest("tr[data-sale]");
  if (sr) { const id = Number(sr.dataset.sale); state.expanded.has(id) ? state.expanded.delete(id) : state.expanded.add(id); render(); }
});

loadAll();
