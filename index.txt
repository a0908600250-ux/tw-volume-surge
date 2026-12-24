<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>台股爆量選股</title>
<style>
  :root { color-scheme: light dark; --line: #8884; --muted: #888; --accent: #d9480f; }
  body { font-family: system-ui, -apple-system, "PingFang TC", "Microsoft JhengHei", sans-serif;
         margin: 0 auto; max-width: 900px; padding: 16px; line-height: 1.5; }
  h1 { font-size: 1.4rem; margin: 0 0 4px; }
  .meta { color: var(--muted); font-size: .9rem; margin-bottom: 12px; }
  .bar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
  select, input { font: inherit; padding: 6px 8px; border: 1px solid var(--line); border-radius: 6px;
                  background: transparent; color: inherit; }
  table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
  th, td { padding: 8px 6px; border-bottom: 1px solid var(--line); text-align: left; white-space: nowrap; }
  th { cursor: pointer; user-select: none; font-weight: 600; }
  th.num, td.num { text-align: right; }
  th .arrow { color: var(--muted); font-size: .8em; }
  td.ratio { font-weight: 600; color: var(--accent); }
  .empty { padding: 24px 0; color: var(--muted); }
  .wrap { overflow-x: auto; }
</style>
</head>
<body>
<h1>台股爆量選股</h1>
<div class="meta" id="meta">載入中…</div>
<div class="bar">
  <label>日期 <select id="date"></select></label>
  <input id="q" type="search" placeholder="搜尋代號或名稱">
  <label>市場 <select id="mkt"><option value="">全部</option><option>上市</option><option>上櫃</option></select></label>
</div>
<div class="wrap">
<table>
  <thead><tr>
    <th data-k="code">代號 <span class="arrow"></span></th>
    <th data-k="name">名稱 <span class="arrow"></span></th>
    <th data-k="market">市場 <span class="arrow"></span></th>
    <th data-k="recent_lots" class="num">近期日均量(張) <span class="arrow"></span></th>
    <th data-k="prior_lots" class="num">前期日均量(張) <span class="arrow"></span></th>
    <th data-k="ratio" class="num">量比 <span class="arrow"></span></th>
  </tr></thead>
  <tbody id="rows"></tbody>
</table>
</div>
<div class="empty" id="empty" hidden>這一天沒有符合條件的股票。</div>

<script>
let data = null, sortKey = "ratio", sortDir = -1;
const $ = (id) => document.getElementById(id);
const fmt = (n) => n == null ? "" : Number(n).toLocaleString("zh-TW", { minimumFractionDigits: 1, maximumFractionDigits: 2 });

function render() {
  const day = $("date").value, q = $("q").value.trim().toLowerCase(), mkt = $("mkt").value;
  let rows = (data.runs[day] || []).filter(r =>
    (!mkt || r.market === mkt) && (!q || r.code.includes(q) || r.name.toLowerCase().includes(q)));
  rows.sort((a, b) => {
    const x = a[sortKey], y = b[sortKey];
    return (typeof x === "number" ? x - y : String(x).localeCompare(String(y), "zh-Hant")) * sortDir;
  });
  const tb = $("rows"); tb.replaceChildren();
  for (const r of rows) {
    const tr = document.createElement("tr");
    for (const [k, cls] of [["code"], ["name"], ["market"], ["recent_lots", "num"], ["prior_lots", "num"], ["ratio", "num ratio"]]) {
      const td = document.createElement("td");
      if (cls) td.className = cls;
      td.textContent = k === "ratio" ? "×" + r[k] : (cls ? fmt(r[k]) : r[k]);
      tr.appendChild(td);
    }
    tb.appendChild(tr);
  }
  $("empty").hidden = rows.length > 0;
  document.querySelectorAll("th").forEach(th =>
    th.querySelector(".arrow").textContent = th.dataset.k === sortKey ? (sortDir > 0 ? "▲" : "▼") : "");
}

document.querySelectorAll("th").forEach(th => th.addEventListener("click", () => {
  const k = th.dataset.k;
  if (k === sortKey) sortDir = -sortDir; else { sortKey = k; sortDir = ["code", "name", "market"].includes(k) ? 1 : -1; }
  render();
}));
["date", "q", "mkt"].forEach(id => $(id).addEventListener("input", render));

fetch("data.json", { cache: "no-store" }).then(r => r.json()).then(d => {
  data = d;
  const dates = Object.keys(d.runs).sort().reverse();
  for (const day of dates) { const o = document.createElement("option"); o.value = o.textContent = day; $("date").appendChild(o); }
  $("meta").textContent =
    `條件：近 ${d.recent_days} 個交易日日均量 ÷ 前 ${d.prior_days} 個交易日日均量 > ${d.threshold} 倍。` +
    `最新：近期 ${d.recent_range.join("～")}，前期 ${d.prior_range.join("～")}，檢查 ${d.checked} 檔。更新於 ${d.generated_at.replace("T", " ")}。`;
  render();
}).catch(() => { $("meta").textContent = "還沒有資料，等第一次自動執行完成後再來看。"; });
</script>
</body>
</html>
