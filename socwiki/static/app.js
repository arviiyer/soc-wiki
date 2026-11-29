// SOC Wiki: behaviour shared by every page. No dependencies.
(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const el = (tag, props = {}, ...children) => {
    const node = Object.assign(document.createElement(tag), props);
    node.append(...children);
    return node;
  };
  const store = {
    get(key) { try { return localStorage.getItem(key); } catch { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch { /* full or blocked */ } },
    remove(key) { try { localStorage.removeItem(key); } catch { /* ignore */ } },
  };

  // ------------------------------------------------------------------ times in the viewer's zone

  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  const UNITS = [["year", 31536000], ["month", 2592000], ["week", 604800], ["day", 86400], ["hour", 3600], ["minute", 60]];

  function relative(date) {
    const seconds = (date - Date.now()) / 1000;
    if (Math.abs(seconds) < 45) return "just now";
    for (const [unit, size] of UNITS) {
      if (Math.abs(seconds) >= size) return rtf.format(Math.round(seconds / size), unit);
    }
    return rtf.format(Math.round(seconds / 60), "minute");
  }

  function localizeTimes(root = document) {
    for (const node of $$("time[datetime]", root)) {
      const date = new Date(node.getAttribute("datetime"));
      if (Number.isNaN(date.getTime())) continue;
      const format = node.dataset.format;
      if (format === "date") {
        node.textContent = date.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" });
      } else if (format === "datetime") {
        node.textContent = date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "medium" });
      } else {
        node.textContent = relative(date);
        node.title = date.toLocaleString(undefined, { dateStyle: "full", timeStyle: "short" });
      }
    }
  }

  // ------------------------------------------------------------------ rendered markdown extras

  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    // Plain-HTTP fallback (the async clipboard API needs HTTPS).
    const area = el("textarea", { value: text, readOnly: true });
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.append(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    if (!ok) throw new Error("copy failed");
  }

  function enhance(root = document) {
    for (const pre of $$("pre", root)) {
      if (pre.parentElement.classList.contains("code-block")) continue;
      const button = el("button", { type: "button", className: "copy-btn", textContent: "Copy" });
      button.addEventListener("click", async () => {
        try {
          await copyText(pre.innerText.replace(/\n$/, ""));
          button.textContent = "Copied";
          button.classList.add("done");
        } catch {
          button.textContent = "Select and copy manually";
        }
        setTimeout(() => { button.textContent = "Copy"; button.classList.remove("done"); }, 1600);
      });
      const bar = el("div", { className: "code-bar" });
      if (pre.dataset.lang) bar.append(el("span", { className: "code-lang", textContent: pre.dataset.lang }));
      bar.append(button);
      const wrapper = el("div", { className: "code-block" });
      pre.replaceWith(wrapper);
      wrapper.append(pre, bar);
    }
    for (const table of $$("table", root)) {
      if (table.parentElement.classList.contains("table-wrap")) continue;
      const wrapper = el("div", { className: "table-wrap" });
      table.replaceWith(wrapper);
      wrapper.append(table);
    }
    localizeTimes(root);
  }

  // ------------------------------------------------------------------ search as you type

  function initSearch() {
    const form = $("[data-search]");
    if (!form) return;
    const input = $("input", form);
    const box = $("[data-search-results]", form);
    let links = [];
    let active = -1;
    let sequence = 0;
    let timer;

    const close = () => { box.hidden = true; active = -1; };
    const setActive = (index) => {
      links.forEach((link, i) => link.classList.toggle("active", i === index));
      active = index;
      if (links[index]) links[index].scrollIntoView({ block: "nearest" });
    };

    function show(results, query) {
      links = results.map((r) =>
        el("a", { href: r.url },
          el("span", { className: "hit-title", textContent: r.title }),
          el("span", { className: r.hue == null ? "badge" : `badge hue-${r.hue}`, textContent: r.type }),
          el("span", { className: "hit-path", textContent: "/" + r.path })));
      box.replaceChildren(...links);
      if (!links.length) box.append(el("div", { className: "search-empty", textContent: `No page matches “${query}”.` }));
      const all = el("a", { className: "search-all", href: `${form.getAttribute("action")}?q=${encodeURIComponent(query)}`, textContent: "Search page text and see all results" });
      box.append(all);
      links.push(all);
      active = -1;
      box.hidden = false;
    }

    async function run() {
      const query = input.value.trim();
      if (query.length < 2) return close();
      const mine = ++sequence;
      try {
        const response = await fetch(`/api/search?q=${encodeURIComponent(query)}`, { credentials: "same-origin" });
        if (!response.ok || mine !== sequence) return;
        show((await response.json()).results, query);
      } catch { /* offline: the form still submits normally */ }
    }

    input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(run, 140); });
    input.addEventListener("focus", () => { if (links.length && input.value.trim().length >= 2) box.hidden = false; });
    input.addEventListener("keydown", (event) => {
      if (event.key === "Escape") { close(); input.blur(); return; }
      if (box.hidden || !links.length) return;
      if (event.key === "ArrowDown") { event.preventDefault(); setActive((active + 1) % links.length); }
      else if (event.key === "ArrowUp") { event.preventDefault(); setActive((active - 1 + links.length) % links.length); }
      else if (event.key === "Enter" && active >= 0) { event.preventDefault(); location.href = links[active].href; }
    });
    document.addEventListener("click", (event) => { if (!form.contains(event.target)) close(); });
  }

  // ------------------------------------------------------------------ small page behaviours

  function initShortcuts() {
    document.addEventListener("keydown", (event) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target;
      const typing = target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName);
      if (event.key === "Escape") {
        for (const menu of $$("details.menu[open]")) menu.open = false;
        return;
      }
      if (typing) return;
      if (event.key === "/") {
        const input = $("[data-search] input");
        if (input) { event.preventDefault(); input.focus(); input.select(); }
      } else if (event.key === "e") {
        const edit = $('[data-shortcut="e"]');
        if (edit) location.href = edit.href;
      }
    });
  }

  // Signing out removes this person's unsaved drafts from the browser (shared workstations).
  function clearDrafts() {
    const user = $('meta[name="socwiki-user"]');
    if (!user) return;
    const prefix = `socwiki:draft:${user.content}:`;
    try {
      for (let i = localStorage.length - 1; i >= 0; i -= 1) {
        const key = localStorage.key(i);
        if (key && key.startsWith(prefix)) localStorage.removeItem(key);
      }
    } catch { /* storage unavailable */ }
  }

  function initMenus() {
    document.addEventListener("click", (event) => {
      for (const menu of $$("details.menu[open]")) {
        if (!menu.contains(event.target)) menu.open = false;
      }
    });
    document.addEventListener("submit", (event) => {
      const message = event.target.dataset && event.target.dataset.confirm;
      if (message && !window.confirm(message)) event.preventDefault();
    });
    document.addEventListener("submit", (event) => {
      if (event.target.matches && event.target.matches("form[data-logout]")) clearDrafts();
    });
    document.addEventListener("change", (event) => {
      if (event.target.matches && event.target.matches("[data-autosubmit]")) event.target.form.requestSubmit();
    });
    for (const button of $$("[data-print]")) button.addEventListener("click", () => window.print());
    const navToggle = $("[data-nav-toggle]");
    if (navToggle) navToggle.addEventListener("click", () => document.body.classList.toggle("nav-toggled"));
  }

  function initTheme() {
    const button = $("[data-theme-toggle]");
    if (!button) return;
    button.addEventListener("click", () => {
      const root = document.documentElement;
      const dark = root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
      root.dataset.theme = dark ? "light" : "dark";
      store.set("socwiki:theme", root.dataset.theme);
    });
  }

  // Remember which folders in the sidebar tree the reader opened or closed by hand.
  // (Listening for clicks rather than "toggle": that also fires for folders the server
  // opened around the current page, which would pin every visited branch open for good.)
  function initTree() {
    const tree = $("[data-tree]");
    if (!tree) return;
    let saved = {};
    try { saved = JSON.parse(store.get("socwiki:tree") || "{}"); } catch { saved = {}; }
    for (const details of $$("details[data-tree-path]", tree)) {
      if (saved[details.dataset.treePath] && !details.open) details.open = true;
    }
    tree.addEventListener("click", (event) => {
      const summary = event.target.closest("summary");
      if (!summary || event.target.closest("a")) return;
      const details = summary.parentElement;
      setTimeout(() => { // the open state flips after the click has been handled
        if (details.open) saved[details.dataset.treePath] = 1; else delete saved[details.dataset.treePath];
        store.set("socwiki:tree", JSON.stringify(saved));
      }, 0);
    });
    const current = $("a.current", tree);
    if (current) current.scrollIntoView({ block: "nearest" });
  }

  // Highlight the section being read in the "On this page" list.
  function initToc() {
    const links = $$(".toc a");
    if (!links.length || !("IntersectionObserver" in window)) return;
    const byId = new Map(links.map((a) => [decodeURIComponent(a.hash.slice(1)), a]));
    const visible = new Set();
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) visible.add(entry.target.id); else visible.delete(entry.target.id);
      }
      const first = [...byId.keys()].find((id) => visible.has(id));
      if (first) links.forEach((a) => a.classList.toggle("active", a === byId.get(first)));
    }, { rootMargin: "-64px 0px -65% 0px" });
    for (const id of byId.keys()) {
      const heading = document.getElementById(id);
      if (heading) observer.observe(heading);
    }
  }

  // The editor keeps a local draft until the server confirms the save. Landing on a normal
  // page right after submitting means it went through; on the sign-in or an error page it did not.
  function settleDraft() {
    let key;
    try { key = sessionStorage.getItem("socwiki:submitted"); } catch { return; }
    if (!key || $("[data-editor]")) return;
    if (!$("[data-keep-draft]")) store.remove(key);
    try { sessionStorage.removeItem("socwiki:submitted"); } catch { /* ignore */ }
  }

  window.SocWiki = { enhance, store };

  settleDraft();
  for (const body of $$("[data-enhance]")) enhance(body);
  localizeTimes();
  initSearch();
  initShortcuts();
  initMenus();
  initTheme();
  initTree();
  initToc();
})();
