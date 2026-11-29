// SOC Wiki editor: a plain textarea with markdown helpers, a server-rendered live
// preview (so the preview is exactly what will be published), image paste / drop,
// and a local draft so a closed tab or an expired session never costs anyone their work.
(() => {
  "use strict";

  const form = document.querySelector("[data-editor]");
  if (!form) return;

  const { enhance, store } = window.SocWiki;
  const area = form.elements.body;
  const title = form.elements.title;
  const box = form.querySelector(".editor-box");
  const preview = form.querySelector("[data-preview]");
  const statusLine = form.querySelector("[data-editor-status]");
  const fileInput = form.querySelector("[data-file-input]");
  const pathInput = form.querySelector("[data-path-input]");
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const HINT = "Markdown. Paste or drop screenshots into the text. Ctrl+S saves. After ``` add a language (kql, spl, powershell, bash, yaml) for highlighting.";

  function setStatus(message, isError = false) {
    statusLine.textContent = message || HINT;
    statusLine.classList.toggle("error", isError);
  }
  setStatus();

  // ------------------------------------------------------------------ text helpers

  function insert(text, selectFrom = null, selectTo = null) {
    area.focus();
    const start = area.selectionStart;
    // execCommand keeps the browser's undo history intact; setRangeText is the fallback.
    if (!document.execCommand("insertText", false, text)) {
      area.setRangeText(text, start, area.selectionEnd, "end");
      area.dispatchEvent(new Event("input", { bubbles: true }));
    }
    if (selectFrom !== null) area.setSelectionRange(start + selectFrom, start + selectTo);
  }

  function selection() {
    return area.value.slice(area.selectionStart, area.selectionEnd);
  }

  function wrap(before, after, placeholder) {
    const text = selection() || placeholder;
    insert(before + text + after, before.length, before.length + text.length);
  }

  // Expand the selection to whole lines and return them.
  function selectLines() {
    const value = area.value;
    const start = value.lastIndexOf("\n", area.selectionStart - 1) + 1;
    let end = value.indexOf("\n", Math.max(area.selectionEnd - 1, area.selectionStart));
    if (end === -1) end = value.length;
    area.setSelectionRange(start, end);
    return value.slice(start, end).split("\n");
  }

  function prefixLines(makePrefix, placeholder) {
    const lines = selectLines();
    const empty = lines.length === 1 && !lines[0].trim();
    const result = lines.map((line, i) => makePrefix(i) + (empty ? placeholder : line)).join("\n");
    insert(result, empty ? makePrefix(0).length : 0, result.length);
  }

  function block(text, selectFrom, selectTo) {
    const before = area.value.slice(0, area.selectionStart);
    const lead = !before || before.endsWith("\n\n") ? "" : before.endsWith("\n") ? "\n" : "\n\n";
    insert(lead + text + "\n", lead.length + selectFrom, lead.length + selectTo);
  }

  const actions = {
    bold: () => wrap("**", "**", "bold text"),
    italic: () => wrap("_", "_", "emphasis"),
    code: () => wrap("`", "`", "code"),
    heading: () => prefixLines(() => "## ", "Heading"),
    ul: () => prefixLines(() => "- ", "item"),
    ol: () => prefixLines((i) => `${i + 1}. `, "step"),
    task: () => prefixLines(() => "- [ ] ", "step"),
    link: () => {
      const text = selection() || "link text";
      insert(`[${text}](https://)`, text.length + 3, text.length + 11);
    },
    wikilink: () => wrap("[[", "]]", "Page title"),
    codeblock: () => {
      const text = selection() || "query or command";
      block("```\n" + text + "\n```", 4, 4 + text.length);
    },
    table: () => block("| Column | Column |\n|---|---|\n| value | value |\n| value | value |", 2, 8),
    callout: () => block("> [!WARNING]\n> What the reader must not miss.", 15, 45),
    image: () => fileInput.click(),
  };

  form.querySelector(".editor-toolbar").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.md) actions[button.dataset.md]();
    else if (button.dataset.modeSet) setMode(button.dataset.modeSet);
  });

  const LIST_ITEM = /^(\s*)(?:([-*+])|(\d+)([.)]))(\s+\[[ xX]\])?\s+/;

  area.addEventListener("keydown", (event) => {
    const mod = event.ctrlKey || event.metaKey;
    if (mod && !event.altKey) {
      const key = event.key.toLowerCase();
      if (key === "s") { event.preventDefault(); form.requestSubmit(); return; }
      if (key === "b") { event.preventDefault(); actions.bold(); return; }
      if (key === "i") { event.preventDefault(); actions.italic(); return; }
      if (key === "k") { event.preventDefault(); actions.link(); return; }
    }
    if (event.key === "Escape") {
      // Tab is captured for indenting, so Escape is the keyboard way out of the text area.
      form.querySelector(".editor-bottom button[type=submit]").focus();
      return;
    }
    if (event.key === "Tab" && !mod && !event.altKey) {
      event.preventDefault();
      const multiline = selection().includes("\n");
      if (!multiline && !event.shiftKey) { insert("  "); return; }
      const lines = selectLines();
      const result = lines.map((line) => (event.shiftKey ? line.replace(/^( {1,2}|\t)/, "") : "  " + line)).join("\n");
      insert(result, 0, result.length);
      return;
    }
    if (event.key === "Enter" && !mod && !event.shiftKey && area.selectionStart === area.selectionEnd) {
      const value = area.value;
      const lineStart = value.lastIndexOf("\n", area.selectionStart - 1) + 1;
      const line = value.slice(lineStart, area.selectionStart);
      const match = LIST_ITEM.exec(line);
      if (!match) return;
      event.preventDefault();
      if (line.length === match[0].length) {
        // Enter on an empty item ends the list.
        area.setSelectionRange(lineStart, area.selectionStart);
        insert("");
        return;
      }
      const marker = match[2] ? match[2] : `${Number(match[3]) + 1}${match[4]}`;
      insert(`\n${match[1]}${marker}${match[5] ? " [ ]" : ""} `);
    }
  });

  document.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s" && event.target !== area) {
      event.preventDefault();
      form.requestSubmit();
    }
  });

  // ------------------------------------------------------------------ live preview

  let previewTimer;
  let previewSequence = 0;
  let previewed = null;

  function currentPath() {
    return form.dataset.pagePath || (pathInput ? pathInput.value : "");
  }

  async function updatePreview() {
    if (box.dataset.mode === "write" || area.value === previewed) return;
    const body = area.value;
    const mine = ++previewSequence;
    const data = new FormData();
    data.set("body", body);
    data.set("path", currentPath());
    try {
      const response = await fetch(form.dataset.previewUrl, {
        method: "POST", body: data, headers: { "X-CSRF-Token": csrf }, credentials: "same-origin",
      });
      const result = await response.json();
      if (mine !== previewSequence) return;
      if (!response.ok) { setStatus(result.error || "The preview could not be updated.", true); return; }
      preview.innerHTML = result.html; // sanitized by the server, same pipeline as the published page
      enhance(preview);
      previewed = body;
      if (statusLine.classList.contains("error")) setStatus();
    } catch {
      setStatus("The preview is unavailable (connection problem). Your text is kept in this browser; keep writing.", true);
    }
  }

  function schedulePreview() {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(updatePreview, 350);
  }

  function setMode(mode) {
    box.dataset.mode = mode;
    store.set("socwiki:editor-mode", mode);
    if (mode !== "write") updatePreview();
    if (mode !== "preview") area.focus();
  }

  area.addEventListener("scroll", () => {
    const range = area.scrollHeight - area.clientHeight;
    if (range > 0) preview.scrollTop = (area.scrollTop / range) * (preview.scrollHeight - preview.clientHeight);
  });

  // ------------------------------------------------------------------ uploads (button, paste, drop)

  function uploadName(file) {
    if (file.name && file.name !== "image.png") return file.name;
    const stamp = new Date().toISOString().slice(0, 19).replace(/[-:]/g, "").replace("T", "-");
    return `screenshot-${stamp}.png`;
  }

  async function uploadFiles(files) {
    for (const file of files) {
      const name = uploadName(file);
      setStatus(`Uploading ${name}…`);
      const data = new FormData();
      data.set("file", file, name);
      data.set("path", form.dataset.pagePath || "");
      try {
        const response = await fetch(form.dataset.uploadUrl, {
          method: "POST", body: data, headers: { "X-CSRF-Token": csrf }, credentials: "same-origin",
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) { setStatus(result.error || `${name} could not be uploaded.`, true); continue; }
        const before = area.value.slice(0, area.selectionStart);
        insert((before && !before.endsWith("\n") ? "\n" : "") + result.markdown + "\n");
        setStatus(`Added ${result.filename}.`);
      } catch {
        setStatus(`${name} could not be uploaded (connection problem).`, true);
      }
    }
  }

  fileInput.addEventListener("change", () => { uploadFiles(Array.from(fileInput.files)); fileInput.value = ""; });

  area.addEventListener("paste", (event) => {
    const files = Array.from(event.clipboardData.files || []);
    // Spreadsheets and Word put both text and a picture on the clipboard: prefer the text.
    if (!files.length || event.clipboardData.getData("text/plain")) return;
    event.preventDefault();
    uploadFiles(files);
  });

  box.addEventListener("dragover", (event) => {
    if (!Array.from(event.dataTransfer.types).includes("Files")) return;
    event.preventDefault();
    box.classList.add("dragging");
  });
  box.addEventListener("dragleave", () => box.classList.remove("dragging"));
  box.addEventListener("drop", (event) => {
    box.classList.remove("dragging");
    const files = Array.from(event.dataTransfer.files || []);
    if (!files.length) return;
    event.preventDefault();
    uploadFiles(files);
  });

  // ------------------------------------------------------------------ new page: location follows the title

  if (pathInput) {
    const slugify = (text) => text.normalize("NFKD").replace(/[̀-ͯ]/g, "")
      .replace(/[^a-zA-Z0-9]+/g, "-").replace(/^-+|-+$/g, "").toLowerCase().slice(0, 80);
    const initial = pathInput.value;
    const prefix = initial.endsWith("/") ? initial : initial === "" ? "" : null; // null: a full path was given
    let touched = false;
    pathInput.addEventListener("input", () => { touched = true; });
    if (prefix !== null) {
      title.addEventListener("input", () => { if (!touched) pathInput.value = prefix + slugify(title.value); });
    }
  }

  // ------------------------------------------------------------------ drafts and leaving

  // Drafts are per user, so a shared browser never offers one person's text to another.
  const userMeta = document.querySelector('meta[name="socwiki-user"]');
  const draftKey = `socwiki:draft:${userMeta ? userMeta.content : "anon"}:` + form.dataset.draftKey;
  const original = { title: title.value, body: area.value };
  const serverRejected = Boolean(form.querySelector(".form-error")); // re-rendered after a failed save
  let submitting = false;
  let draftTimer;

  const isDirty = () => serverRejected || area.value !== original.body || title.value !== original.title;

  function saveDraft() {
    if (area.value === original.body && title.value === original.title) { store.remove(draftKey); return; }
    store.set(draftKey, JSON.stringify({ title: title.value, body: area.value, savedAt: Date.now() }));
  }

  function offerDraft() {
    try { sessionStorage.removeItem("socwiki:submitted"); } catch { /* ignore */ }
    let draft;
    try { draft = JSON.parse(store.get(draftKey) || "null"); } catch { draft = null; }
    if (!draft || typeof draft.body !== "string") return;
    if (!draft.body.trim() || (draft.body === area.value && draft.title === title.value)) { store.remove(draftKey); return; }
    const notice = form.querySelector("[data-draft-notice]");
    notice.querySelector("[data-draft-time]").textContent = new Date(draft.savedAt).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
    notice.hidden = false;
    notice.querySelector("[data-draft-restore]").addEventListener("click", () => {
      area.value = draft.body;
      if (draft.title) title.value = draft.title;
      notice.hidden = true;
      schedulePreview();
      area.focus();
    });
    notice.querySelector("[data-draft-discard]").addEventListener("click", () => {
      store.remove(draftKey);
      notice.hidden = true;
    });
  }

  for (const field of [area, title]) {
    field.addEventListener("input", () => {
      schedulePreview();
      clearTimeout(draftTimer);
      draftTimer = setTimeout(saveDraft, 800);
    });
  }

  form.addEventListener("submit", () => {
    submitting = true;
    clearTimeout(draftTimer);
    saveDraft();
    // app.js removes the draft once we land on the saved page; it stays if we land on sign-in.
    try { sessionStorage.setItem("socwiki:submitted", draftKey); } catch { /* ignore */ }
  });

  window.addEventListener("beforeunload", (event) => {
    if (submitting || !isDirty()) return;
    event.preventDefault();
    event.returnValue = "";
  });

  // ------------------------------------------------------------------ start

  const savedMode = store.get("socwiki:editor-mode");
  box.dataset.mode = window.innerWidth < 900 ? "write" : ["write", "split", "preview"].includes(savedMode) ? savedMode : "split";
  offerDraft();
  updatePreview();
})();
