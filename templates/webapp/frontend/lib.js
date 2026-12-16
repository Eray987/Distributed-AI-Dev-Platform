// Ready helpers of the page, loaded before the page's own script. Not written by the agents.
//   api(path, {method, body})   fetch JSON; shows the error in #message and throws
//   apiList(data)             the rows of a list answer, bare list or envelope
//                               ({"count": .., "things": [..]}); use for every list
//   showMessage(text, kind)     "ok" or "error" in the #message toast
//   renderTable(id, rows, columns, actions)   a table with row buttons; status badges
//                               are colored by their text, number cells align right;
//                               the first argument is the div id (its element works too)
//                               and rows may be a bare list or an envelope
//   showSkeleton(id)            a shimmer in a list div while its first load runs
//   formData(form) / fillForm(form, record)   read and fill a form
//   escapeHtml(value), debounce(run, ms)
//   wireSearch(inputId, route, apply)   a search box that calls route?search=...
// Buttons with data-reset reset their form.

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  });
  const body = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    const detail = Array.isArray(body?.detail)
      ? body.detail.map((d) => `${d.loc?.at(-1)}: ${d.msg}`).join("; ")
      : (body?.detail ?? body?.error);
    showMessage(detail ?? `Error ${response.status}`, "error");
    throw new Error(`${path}: ${response.status}`);
  }
  return body;
}

// The rows of a list answer, whatever shape the route chose: a bare list, or an
// envelope object holding the list ({"count": 3, "books": [...]}, {"items": [...]}).
// Anything else answers an empty list instead of throwing in the page.
function apiList(data) {
  if (Array.isArray(data)) return data;
  if (data && typeof data === "object") {
    for (const value of Object.values(data)) {
      if (Array.isArray(value)) return value;
    }
  }
  return [];
}

// renderTable and showSkeleton take the id of their div; the div itself works too.
function _targetOf(idOrElement) {
  return typeof idOrElement === "string" ? document.getElementById(idOrElement) : idOrElement;
}

function showMessage(text, kind = "ok") {
  const message = document.getElementById("message");
  message.textContent = text;
  message.className = kind;
  clearTimeout(showMessage.timer);
  showMessage.timer = setTimeout(() => { message.textContent = ""; message.className = ""; }, 4000);
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// A shimmer placeholder: put it on a list div before its first load; the table render
// replaces it.
function showSkeleton(elementId) {
  const target = _targetOf(elementId);
  if (target) target.classList.add("skeleton");
}

// Columns: [{ key: "title", label: "Title", format: (value, row) => "html" }]
// Actions: [{ label: "Edit", kind: "secondary", run: (row) => ... }]
function renderTable(elementId, rows, columns, actions = []) {
  const target = _targetOf(elementId);
  if (!target) return;
  rows = apiList(rows);
  target.classList.remove("skeleton");
  if (!rows.length) {
    target.innerHTML = '<p class="empty">Nothing here yet.</p>';
    return;
  }
  const head = columns.map((c) => `<th${typeof rows[0][c.key] === "number" ? ' class="num"' : ""}>${escapeHtml(c.label)}</th>`).join("");
  const body = rows.map((row, index) => {
    const cells = columns.map((c) => {
      const value = c.format ? c.format(row[c.key], row) : escapeHtml(row[c.key]);
      const numeric = c.format === undefined && typeof row[c.key] === "number";
      return `<td${numeric ? ' class="num"' : ""}>${colorBadge(value)}</td>`;
    }).join("");
    const buttons = actions.map((a, n) => `<button type="button" class="${a.kind ?? ""}" data-row="${index}" data-action="${n}">${escapeHtml(a.label)}</button>`).join(" ");
    return `<tr>${cells}${actions.length ? `<td class="actions">${buttons}</td>` : ""}</tr>`;
  }).join("");
  target.innerHTML = `<table><thead><tr>${head}${actions.length ? "<th></th>" : ""}</tr></thead><tbody>${body}</tbody></table>`;
  target.querySelectorAll("button[data-action]").forEach((button) => {
    button.addEventListener("click", () => actions[button.dataset.action].run(rows[button.dataset.row]));
  });
}

// Status words get their color for free: good states green, waiting states amber,
// bad states red. The theme's variables decide the exact colors.
const BADGE_WORDS = {
  ok: ["paid", "done", "complete", "completed", "ok", "active", "available", "returned",
       "approved", "confirmed", "delivered", "success", "open", "in stock", "yes"],
  bad: ["failed", "fail", "cancelled", "canceled", "error", "rejected", "overdue",
        "deleted", "gone", "lost", "out of stock", "no"],
  warn: ["pending", "waiting", "inside", "draft", "processing", "reserved", "hold",
         "due", "partial", "review"],
};

function colorBadge(html) {
  if (typeof html !== "string" || !html.includes('class="badge"')) return html;
  return html.replace(/<span class="badge">([^<]+)<\/span>/g, (match, text) => {
    const word = text.trim().toLowerCase();
    const kind = Object.keys(BADGE_WORDS).find((k) =>
      BADGE_WORDS[k].some((w) => word === w || word.startsWith(w + " ") || word.startsWith(w + ":")));
    return kind ? `<span class="badge badge-${kind}">${text}</span>` : match;
  });
}

// The form's fields as an object: numbers as numbers, empty fields left out.
// "id" is kept on purpose: the page reads it to choose POST (new) or PUT (edit),
// then deletes it before sending the body.
function formData(form) {
  const data = {};
  for (const element of form.elements) {
    if (!element.name || element.value === "") continue;
    data[element.name] = element.type === "number" ? Number(element.value)
      : element.type === "checkbox" ? element.checked : element.value;
  }
  return data;
}

function fillForm(form, record) {
  for (const element of form.elements) {
    if (!element.name || !(element.name in record)) continue;
    if (element.type === "checkbox") element.checked = Boolean(record[element.name]);
    else element.value = record[element.name] ?? "";
  }
  form.scrollIntoView({ behavior: "smooth" });
}

function debounce(run, ms = 300) {
  let timer;
  return (...args) => { clearTimeout(timer); timer = setTimeout(() => run(...args), ms); };
}

// A search box that really filters one section's table: wireSearch(inputId, route, apply)
// calls route?search=... (while the user types, debounced) and gives the answer to apply.
//   wireSearch("search-books", "/api/books", (rows) => renderTable("books", rows, cols));
function wireSearch(inputId, route, apply) {
  const box = document.getElementById(inputId);
  if (!box) return;
  const run = () => api(`${route}?search=${encodeURIComponent(box.value.trim())}`)
    .then((r) => apply(apiList(r)));
  box.addEventListener("input", debounce(run));
  box.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); run(); } });
}

// The sidebar link of the section on screen is marked active (the lib.js scrollspy).
const scrollspy = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    document.querySelectorAll("#nav a").forEach((link) =>
      link.classList.toggle("active", link.getAttribute("href") === `#${entry.target.id}`));
  }
}, { rootMargin: "-20% 0px -70% 0px" });

// The sidebar behaves like page navigation: one panel on screen at a time, the
// Dashboard link shows the stats. A section link #section-... switches to it; the
// section named in the URL hash is shown on load.
function setupSectionNav() {
  const nav = document.getElementById("nav");
  if (!nav) return;  // an older page without a sidebar: everything stays on one page
  const sections = [...document.querySelectorAll("[id^='section-']")];
  const stats = document.querySelector(".stats");
  const show = (id) => {
    sections.forEach((s) => { s.style.display = s.id === id ? "" : "none"; });
    if (stats) stats.style.display = id === "dashboard" ? "" : "none";
    document.querySelectorAll("#nav a").forEach((link) =>
      link.classList.toggle("active", link.getAttribute("href") === `#${id}`));
    window.scrollTo({ top: 0 });
  };
  nav.addEventListener("click", (event) => {
    const link = event.target.closest("a[href^='#']");
    if (!link) return;
    event.preventDefault();
    const id = link.getAttribute("href").slice(1);
    history.replaceState(null, "", `#${id}`);
    show(id);
  });
  document.querySelectorAll(".content section[id]").forEach((section) => scrollspy.observe(section));
  const initial = location.hash.slice(1);
  const known = new Set(["dashboard", ...sections.map((section) => section.id)]);
  show(known.has(initial) ? initial : "dashboard");  // an unknown hash shows the dashboard
}
// lib.js is loaded after the shell markup, so the sections exist: initialize at once,
// and again on DOMContentLoaded for pages that load it earlier.
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", setupSectionNav);
} else {
  setupSectionNav();
}

document.addEventListener("click", (event) => {
  if (event.target.matches("[data-reset]")) event.target.form?.reset();
});
