"""Standalone Web Console UI for Dev Brain (v1.0.0).

Features:
- Clean `--db-*` CSS custom properties with Light/Dark theme persistence (`localStorage` + `prefers-color-scheme`).
- Works both directly on localhost (`DEV_BRAIN_PANEL_MODE=loopback`) and behind Docker/VPS reverse proxies
  (`DEV_BRAIN_PANEL_MODE=token`) via HttpOnly session cookies and per-process `X-Dev-Brain-Token`.
- Full lifecycle CRUD: inline memory editing/restoring, pagination/sorting, user-profile preference editing,
  note editing/reopening, inline KB editor, revision diff viewer, candidate promotion & unregistered CWD helper.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re

PANEL_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" width="16" height="16"
     fill="none" stroke="#7b8089" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
  <path d="M6.2 2.3a2.3 2.3 0 0 0-2.3 2.3v.3a2.1 2.1 0 0 0-1.5 2c0 .8.4 1.5 1.1 1.8a2.2 2.2 0 0 0 1.9 3.2h.8V2.3Z"/>
  <path d="M9.8 2.3a2.3 2.3 0 0 1 2.3 2.3v.3a2.1 2.1 0 0 1 1.5 2c0 .8-.4 1.5-1.1 1.8a2.2 2.2 0 0 1-1.9 3.2H9.8V2.3Z"/>
  <path d="M6.2 6.2h3.6M6.2 9.2h3.6M8 11.9v2.2M5.5 14.1h5"/>
</svg>
"""

_SAFE_ENVELOPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")

BRIDGE_SHIM_TEMPLATE = r"""(() => {
  const ENVELOPE = "__ENVELOPE__";
  const STORAGE_KEY = "dev-brain.theme";
  const waiting = new Map();
  let nextId = 0;
  const themed = [];
  const watched = [];

  function callHost(method, params) {
    if (parent === window) return Promise.resolve(undefined);
    const id = ++nextId;
    return new Promise((resolve, reject) => {
      waiting.set(id, { resolve, reject });
      parent.postMessage({ [ENVELOPE]: 1, id, method, params }, "*");
    });
  }

  function applyTheme(theme) {
    if (!theme) return;
    const root = document.documentElement;
    if (typeof theme.dark === "boolean") {
      root.dataset.theme = theme.dark ? "dark" : "light";
      root.style.colorScheme = theme.dark ? "dark" : "light";
    }
    if (theme.lang) root.lang = theme.lang;
    for (const [key, value] of Object.entries(theme.tokens || {})) {
      if (typeof value === "string") root.style.setProperty("--db-" + key, value);
    }
  }

  function getStoredTheme() {
    try { return localStorage.getItem(STORAGE_KEY); } catch { return null; }
  }

  function setStoredTheme(val) {
    try { localStorage.setItem(STORAGE_KEY, val); } catch {}
  }

  function initTheme() {
    let explicitTheme = "";
    try {
      explicitTheme = (new URLSearchParams(location.search).get("theme") || "").toLowerCase();
    } catch {}
    if (explicitTheme === "dark" || explicitTheme === "light") {
      applyTheme({ dark: explicitTheme === "dark" });
      return;
    }
    if (parent !== window) return;
    const stored = getStoredTheme();
    if (stored === "dark" || stored === "light") {
      applyTheme({ dark: stored === "dark" });
      return;
    }
    if (typeof matchMedia === "function" && matchMedia("(prefers-color-scheme: dark)").matches) {
      applyTheme({ dark: true });
    }
  }

  initTheme();

  addEventListener("message", (event) => {
    const message = event.data;
    if (!message || message[ENVELOPE] !== 1 || event.source !== parent) return;
    if (message.event === "theme") {
      bridge.theme = message.data;
      applyTheme(message.data);
      for (const fn of themed) {
        try { fn(message.data); } catch {}
      }
      return;
    }
    if (message.event === "visibility") {
      for (const fn of watched) {
        try { fn(!!message.data?.visible); } catch {}
      }
      return;
    }
    const wait = waiting.get(message.id);
    if (!wait) return;
    waiting.delete(message.id);
    if (message.error) wait.reject(new Error(message.error));
    else wait.resolve(message.result);
  });

  const bridge = {
    envelope: ENVELOPE,
    theme: null,
    context: {},
    service: "",
    onTheme(fn) { themed.push(fn); },
    onVisibility(fn) { watched.push(fn); },
    options: {
      get: () => callHost("options.get"),
      set: (options) => callHost("options.set", { options }),
    },
    ready: callHost("hello").then((hello = {}) => {
      if (!hello || typeof hello !== "object") return {};
      const { context, service, ...theme } = hello;
      bridge.theme = theme;
      bridge.context = context || {};
      if (service) {
        try { bridge.service = new URL(service, location.href).href; } catch {}
      }
      applyTheme(theme);
      for (const fn of themed) {
        try { fn(theme); } catch {}
      }
      return theme;
    }).catch(() => ({})),
  };

  window.devBrainBridge = bridge;
  window.devBrainTheme = {
    current() {
      return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
    },
    set(mode) {
      const dark = mode === "dark";
      setStoredTheme(dark ? "dark" : "light");
      applyTheme({ dark });
      for (const fn of themed) {
        try { fn({ dark }); } catch {}
      }
    },
    toggle() {
      const next = this.current() === "dark" ? "light" : "dark";
      this.set(next);
      return next;
    },
    onTheme(fn) { themed.push(fn); },
  };
})();
"""


def render_bridge_shim_js(envelope_key: str = "devBrain") -> str:
    clean = (envelope_key or "devBrain").strip()
    if not _SAFE_ENVELOPE_RE.match(clean):
        clean = "devBrain"
    return BRIDGE_SHIM_TEMPLATE.replace("__ENVELOPE__", clean)


BRIDGE_SHIM_JS = render_bridge_shim_js()

PANEL_CSS = r"""/* Dev Brain Web Console design tokens & layout baseline */
:root {
  --db-bg: #f5f6f8;
  --db-card: #ffffff;
  --db-fg: #23262e;
  --db-fg-2: #3a3f4a;
  --db-muted: #6b7280;
  --db-faint: #9aa0aa;
  --db-line: #e2e4e9;
  --db-accent: #5b5bd6;
  --db-accent-soft: #ececfb;
  --db-green: #1f7a4d;
  --db-red: #b3352f;
  --db-amber: #b45309;
  color-scheme: light;
}

html[data-theme="dark"] {
  --db-bg: #15171c;
  --db-card: #1c1f26;
  --db-fg: #e8e9ee;
  --db-fg-2: #c9ccd4;
  --db-muted: #9aa0aa;
  --db-faint: #70757f;
  --db-line: #2c3038;
  --db-accent: #8f8ff0;
  --db-accent-soft: #262a3a;
  --db-green: #5ac08a;
  --db-red: #e0716a;
  --db-amber: #f59e0b;
  color-scheme: dark;
}

* { box-sizing: border-box; }

html {
  background: var(--db-bg);
  color: var(--db-fg);
  font: 13px/1.48 var(--db-font, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Noto Sans SC", system-ui, sans-serif);
  -webkit-font-smoothing: antialiased;
  max-width: 100%;
  overflow-x: clip;
}

body {
  margin: 0;
  padding: 20px 24px 36px;
  max-width: 100%;
  overflow-x: clip;
}

h1, h2, h3 {
  margin: 0;
  font-weight: 600;
  letter-spacing: -0.01em;
}

h1 { font-size: 20px; }
h2 { font-size: 13px; }
p { margin: 0; }

button, input, select, textarea {
  font: inherit;
  color: inherit;
}

button {
  padding: 4px 10px;
  border: 1px solid var(--db-line);
  border-radius: 6px;
  background: var(--db-card);
  cursor: pointer;
  transition: border-color .12s, background .12s, color .12s;
}

button:hover:not(:disabled) {
  border-color: var(--db-muted);
}

button:disabled {
  opacity: .5;
  cursor: default;
}

button.primary {
  background: var(--db-accent);
  border-color: var(--db-accent);
  color: #fff;
  font-weight: 500;
}

html[data-theme="dark"] button.primary {
  color: #111318;
}

button.primary:hover:not(:disabled) {
  opacity: .92;
}

button.danger {
  color: var(--db-red);
  border-color: color-mix(in srgb, var(--db-red) 35%, var(--db-line));
}

button.danger:hover:not(:disabled) {
  background: color-mix(in srgb, var(--db-red) 10%, var(--db-card));
  border-color: var(--db-red);
}

button.danger-solid {
  background: var(--db-red);
  border-color: var(--db-red);
  color: #fff;
}

input, select, textarea {
  padding: 5px 9px;
  border: 1px solid var(--db-line);
  border-radius: 6px;
  background: var(--db-card);
  max-width: 100%;
  min-width: 0;
}

input:focus, select:focus, textarea:focus {
  outline: none;
  border-color: var(--db-accent);
}

code, pre, .mono {
  font-family: var(--db-code, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
}

.inline-code {
  padding: 1px 5px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--db-fg) 7%, transparent);
  font-size: 11.5px;
  overflow-wrap: anywhere;
  word-break: break-word;
}

.view {
  display: flex;
  flex-direction: column;
  gap: 12px;
  width: 100%;
  min-width: 0;
  max-width: 1240px;
  margin: 0 auto;
}

/* Header & Segmented Navigation */
.head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}

.head-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.head-text p {
  margin-top: 3px;
  color: var(--db-muted);
  font-size: 11.5px;
}

.head-tools {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}

.segs {
  display: inline-flex;
  gap: 2px;
  padding: 2px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--db-fg) 7%, transparent);
  max-width: 100%;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  scrollbar-width: none;
}

.segs::-webkit-scrollbar, .pills::-webkit-scrollbar {
  display: none;
}

.segs button {
  height: 26px;
  padding: 0 11px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--db-muted);
  font-size: 12px;
  font-weight: 500;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
  flex: 0 0 auto;
}

.segs button:hover {
  color: var(--db-fg-2);
}

.segs button[aria-selected="true"] {
  background: var(--db-card);
  color: var(--db-fg);
  box-shadow: 0 1px 2px color-mix(in srgb, var(--db-fg) 14%, transparent);
}

.seg-count {
  padding: 0 5px;
  border-radius: 999px;
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
  background: var(--db-accent-soft);
  color: var(--db-accent);
}

.icon-btn {
  display: grid;
  width: 28px;
  height: 28px;
  padding: 0;
  border-radius: 7px;
  place-items: center;
}

.icon-btn svg {
  width: 14px;
  height: 14px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.65;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.icon-btn.busy, .icon-btn.busy:disabled {
  opacity: 1;
  color: var(--db-accent);
  border-color: color-mix(in srgb, var(--db-accent) 40%, var(--db-line));
}

.subtle-btn {
  height: 28px;
  padding: 0 10px;
  border-radius: 7px;
  font-size: 11.5px;
  color: var(--db-muted);
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.subtle-btn:hover {
  color: var(--db-fg);
}

.progress {
  position: relative;
  height: 3px;
  margin: -4px 0 2px;
  overflow: hidden;
  border-radius: 2px;
  background: color-mix(in srgb, var(--db-line) 45%, transparent);
}

.progress::before {
  content: "";
  position: absolute;
  inset: 0 auto 0 0;
  width: 28%;
  border-radius: 2px;
  background: var(--db-accent);
  transform: translateX(-100%);
  animation: sweep .95s ease-in-out infinite;
}

@keyframes sweep {
  to { transform: translateX(360%); }
}

/* Chips & Pills */
.chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  line-height: 1.5;
  white-space: nowrap;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  background: color-mix(in srgb, var(--db-fg) 7%, transparent);
  color: var(--db-fg-2);
}

.chip.accent {
  background: var(--db-accent-soft);
  color: var(--db-accent);
}

.chip.ok {
  background: color-mix(in srgb, var(--db-green) 14%, transparent);
  color: var(--db-green);
}

.chip.danger {
  background: color-mix(in srgb, var(--db-red) 14%, transparent);
  color: var(--db-red);
}

.chip.warn {
  background: color-mix(in srgb, var(--db-amber) 15%, transparent);
  color: var(--db-amber);
}

.chip.work {
  background: color-mix(in srgb, #6366f1 15%, transparent);
  color: #4f46e5;
}

:root[data-theme="dark"] .chip.work {
  color: #a5b4fc;
}

.dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

/* Stats Strip */
.stats {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 1px;
  overflow: hidden;
  border: 1px solid var(--db-line);
  border-radius: 12px;
  background: var(--db-line);
}

.summary-card {
  display: flex;
  min-width: 0;
  flex-direction: column;
  padding: 12px 14px 11px;
  background: var(--db-card);
}

.summary-label {
  display: flex;
  align-items: center;
  gap: 5px;
  color: var(--db-muted);
  font-size: 11px;
  font-weight: 600;
  letter-spacing: .03em;
}

.summary-label svg {
  width: 12.5px;
  height: 12.5px;
  flex: none;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.summary-value {
  margin-top: 4px;
  font-size: 20px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.01em;
  line-height: 1.15;
}

.summary-sub {
  margin-top: 3px;
  color: var(--db-muted);
  font-size: 11px;
  overflow-wrap: anywhere;
}

/* Panels */
.panel {
  overflow: hidden;
  border: 1px solid var(--db-line);
  border-radius: 12px;
  background: var(--db-card);
}

.panel + .panel {
  margin-top: 12px;
}

.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border-bottom: 1px solid var(--db-line);
  min-width: 0;
}

.panel-title-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}

.panel-sub {
  color: var(--db-muted);
  font-size: 11.5px;
}

.tools {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  min-width: 0;
}

.tools > * {
  min-width: 0;
}

.search {
  display: flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 9px;
  border: 1px solid var(--db-line);
  border-radius: 6px;
  background: var(--db-card);
}

.search:focus-within {
  border-color: var(--db-accent);
}

.search svg {
  width: 13px;
  height: 13px;
  flex: none;
  fill: none;
  stroke: var(--db-muted);
  stroke-width: 1.7;
  stroke-linecap: round;
  stroke-linejoin: round;
}

.search input {
  width: 200px;
  min-width: 0;
  padding: 0;
  border: 0;
  outline: 0;
  background: transparent;
  font-size: 12px;
}

.search input::placeholder {
  color: var(--db-faint);
}

.pills {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border: 1px solid var(--db-line);
  border-radius: 6px;
  max-width: 100%;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  scrollbar-width: none;
}

.pills button {
  height: 22px;
  padding: 0 8px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: var(--db-muted);
  font-size: 11.5px;
  white-space: nowrap;
  flex: 0 0 auto;
}

.pills button[aria-selected="true"] {
  background: var(--db-accent-soft);
  color: var(--db-fg);
  font-weight: 500;
}

.composer {
  padding: 12px 14px;
  border-bottom: 1px solid var(--db-line);
  background: color-mix(in srgb, var(--db-fg) 2%, transparent);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.composer textarea, .inline-editor textarea {
  width: 100%;
  resize: vertical;
  min-height: 68px;
  line-height: 1.5;
}

.inline-editor {
  margin-top: 8px;
  padding: 10px 12px;
  border: 1px solid color-mix(in srgb, var(--db-accent) 40%, var(--db-line));
  border-radius: 8px;
  background: color-mix(in srgb, var(--db-accent-soft) 24%, var(--db-card));
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* Tables */
.table-wrap {
  width: 100%;
  overflow-x: auto;
}

table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}

th, td {
  padding: 9px 14px;
  text-align: left;
  border-bottom: 1px solid var(--db-line);
  vertical-align: middle;
}

tr:last-child td {
  border-bottom: 0;
}

tbody tr:hover td {
  background: color-mix(in srgb, var(--db-fg) 2.6%, transparent);
}

th {
  padding-top: 7px;
  padding-bottom: 7px;
  color: var(--db-faint);
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: .04em;
  text-transform: uppercase;
  white-space: nowrap;
}

.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.share-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 120px;
}

.share-bar {
  flex: 1;
  height: 5px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--db-fg) 8%, transparent);
  overflow: hidden;
}

.share-bar i {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--db-accent);
}

/* Memory cards */
.mem-list {
  display: flex;
  flex-direction: column;
}

.mem-item {
  padding: 11px 14px;
  border-bottom: 1px solid var(--db-line);
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 12px;
  align-items: flex-start;
}

.mem-item > div {
  min-width: 0;
}

.mem-item:last-child {
  border-bottom: 0;
}

.mem-item:hover {
  background: color-mix(in srgb, var(--db-fg) 2.2%, transparent);
}

.mem-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 5px;
}

.mem-body {
  color: var(--db-fg);
  font-size: 12.5px;
  line-height: 1.56;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.mem-foot {
  margin-top: 5px;
  color: var(--db-faint);
  font-size: 11px;
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}

.mem-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.mem-actions select {
  height: 26px;
  padding: 0 7px;
  font-size: 11.5px;
  color: var(--db-muted);
}

.mem-actions button {
  height: 26px;
  padding: 0 8px;
  font-size: 11.5px;
}

.pager-bar {
  padding: 10px 14px;
  border-top: 1px solid var(--db-line);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 12px;
  color: var(--db-muted);
}

/* KB Split Layout */
.kb-split {
  display: grid;
  grid-template-columns: 300px minmax(0, 1fr);
  min-height: 520px;
}

.kb-side {
  border-right: 1px solid var(--db-line);
  display: flex;
  flex-direction: column;
  max-height: 680px;
  min-width: 0;
}

.kb-side-head {
  padding: 10px;
  border-bottom: 1px solid var(--db-line);
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.kb-side-head .search { width: 100%; }
.kb-side-head .search input { width: 100%; }

.kb-items {
  overflow-y: auto;
  flex: 1;
}

.kb-row {
  width: 100%;
  text-align: left;
  border: 0;
  border-bottom: 1px solid color-mix(in srgb, var(--db-line) 65%, transparent);
  border-radius: 0;
  padding: 8px 12px;
  background: transparent;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.kb-row:hover { background: color-mix(in srgb, var(--db-fg) 3.5%, transparent); }
.kb-row.active { background: var(--db-accent-soft); }

.kb-row-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--db-fg);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.kb-row-sub {
  font-size: 11px;
  color: var(--db-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.kb-main {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.kb-doc-head {
  padding: 10px 14px;
  border-bottom: 1px solid var(--db-line);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.kb-doc-pre {
  margin: 0;
  padding: 14px 16px;
  font-size: 12px;
  line-height: 1.58;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  overflow-y: auto;
  max-height: 590px;
  background: transparent;
  color: var(--db-fg);
}

.kb-editor-box {
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  flex: 1;
}

.kb-editor-box textarea {
  width: 100%;
  min-height: 460px;
  font-family: var(--db-code, ui-monospace, Menlo, monospace);
  font-size: 12px;
  line-height: 1.55;
  resize: vertical;
}

.diff-box {
  margin: 8px 0 0;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid var(--db-line);
  background: color-mix(in srgb, var(--db-fg) 3%, transparent);
  font-family: var(--db-code, ui-monospace, Menlo, monospace);
  font-size: 11.5px;
  line-height: 1.5;
  overflow-x: auto;
  white-space: pre;
  max-height: 320px;
  overflow-y: auto;
}

.diff-add { color: var(--db-green); }
.diff-del { color: var(--db-red); }
.diff-hunk { color: var(--db-accent); }

/* Registry & CWD Sandbox */
.preset-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  padding: 8px 14px 0;
}

.preset-btn {
  height: 23px;
  padding: 0 8px;
  font-size: 11px;
  border-radius: 999px;
  color: var(--db-muted);
}

.sandbox-box {
  padding: 10px 14px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.sandbox-input-row {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.sandbox-input-row input { flex: 1; min-width: 260px; }

.sandbox-result {
  padding: 9px 12px;
  border-radius: 8px;
  border: 1px solid var(--db-line);
  background: color-mix(in srgb, var(--db-fg) 2.5%, transparent);
  font-size: 12px;
}

.reg-grid {
  display: grid;
  grid-template-columns: 320px minmax(0, 1fr);
  gap: 12px;
  padding: 12px 14px;
}

.reg-grid textarea {
  width: 100%;
  font-family: var(--db-code, ui-monospace, Menlo, monospace);
  font-size: 11.5px;
  line-height: 1.48;
}

/* Empty / Error state & Footer */
.state {
  margin: 12px 14px;
  padding: 20px 16px;
  border: 1px dashed var(--db-line);
  border-radius: 10px;
  color: var(--db-muted);
  font-size: 12px;
  text-align: center;
}

.state strong {
  display: block;
  margin-bottom: 4px;
  color: var(--db-fg);
  font-size: 13px;
}

.foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 2px 2px 0;
  color: var(--db-faint);
  font-size: 11px;
}

.toast {
  position: fixed;
  right: 20px;
  bottom: 20px;
  padding: 8px 14px;
  border-radius: 8px;
  background: var(--db-fg);
  color: var(--db-bg);
  font-size: 12px;
  font-weight: 500;
  box-shadow: 0 4px 14px rgba(0, 0, 0, .18);
  z-index: 99;
}

.muted { color: var(--db-muted); }
.faint { color: var(--db-faint); }
[hidden] { display: none !important; }

@media (max-width: 980px) {
  .head { flex-direction: column; align-items: stretch; gap: 10px; }
  .head-tools { width: 100%; justify-content: space-between; }
  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .summary-card:last-child:nth-child(odd) { grid-column: 1 / -1; }
  .kb-split { grid-template-columns: minmax(0, 1fr); }
  .kb-side { border-right: 0; border-bottom: 1px solid var(--db-line); max-height: 260px; width: 100%; }
  .reg-grid { grid-template-columns: minmax(0, 1fr); }
}

@media (max-width: 640px) {
  body { padding: 12px 12px 24px; }
  .head { gap: 8px; }
  .head-title-row h1 { font-size: 18px; }
  .head-text p { font-size: 11px; line-height: 1.4; }
  .head-tools { gap: 6px; }
  .segs {
    width: 100%;
    flex: 1 0 100%;
    padding: 3px;
    display: flex;
    flex-wrap: wrap;
    gap: 2px;
    overflow-x: visible;
  }
  .segs button { flex: 1 1 auto; justify-content: center; height: 30px; padding: 0 9px; font-size: 12px; }
  .subtle-btn { height: 30px; padding: 0 10px; font-size: 12px; }
  .icon-btn { width: 30px; height: 30px; margin-left: auto; }

  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .summary-card { padding: 10px 11px; }
  .summary-card:last-child:nth-child(odd) { grid-column: 1 / -1; }
  .summary-value { font-size: 17px; }
  .summary-sub { font-size: 10.5px; line-height: 1.38; }

  .panel-head { flex-direction: column; align-items: stretch; padding: 10px 12px; gap: 8px; }
  .panel-title-wrap { gap: 4px; }
  .panel-sub { font-size: 11px; line-height: 1.42; }
  .tools { width: 100%; gap: 6px; }
  .pills { width: 100%; }
  .pills button { flex: 1 0 auto; height: 28px; font-size: 11.5px; padding: 0 8px; }
  .tools select { flex: 1 1 calc(50% - 6px); min-width: 0; max-width: 100%; height: 32px; font-size: 12px; }
  .tools .search { flex: 1 1 100%; width: 100%; height: 32px; }
  .search input { width: 100%; flex: 1; }
  .tools button { min-height: 30px; }

  .composer, .inline-editor { padding: 10px 12px; }
  .composer input[type="text"],
  .inline-editor input[type="text"],
  .composer select,
  .inline-editor select,
  .sandbox-input-row input {
    min-width: 0 !important;
    width: 100% !important;
    flex: 1 1 100%;
    height: 32px;
  }
  .composer input[type="number"],
  .inline-editor input[type="number"] {
    width: 72px !important;
    flex: 0 0 auto;
    height: 30px;
  }
  #btn-test-cwd, #btn-save-registry, #btn-toggle-candidates { width: 100%; height: 32px; }

  .table-wrap:has(table.mobile-cards) { overflow-x: visible; }
  table.mobile-cards, table.mobile-cards tbody { display: block; width: 100%; }
  table.mobile-cards thead { display: none; }
  table.mobile-cards tr {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 11px 12px;
    border-bottom: 1px solid var(--db-line);
  }
  table.mobile-cards tr:last-child { border-bottom: 0; }
  table.mobile-cards td {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    flex-wrap: wrap;
    gap: 6px 8px;
    padding: 0;
    border: 0;
    text-align: left;
    width: auto !important;
    max-width: 100% !important;
    white-space: normal !important;
    overflow-wrap: anywhere;
  }
  table.mobile-cards td[data-label]::before {
    content: attr(data-label);
    color: var(--db-faint);
    font-size: 11px;
    font-weight: 500;
    flex: none;
    margin-right: auto;
  }
  table.mobile-cards td[colspan] { display: block; width: 100%; }
  table.mobile-cards td[colspan]::before { content: none; }

  table.mobile-cards-proj td.col-proj { justify-content: flex-start; font-size: 13.5px; }
  table.mobile-cards-proj td.col-share .share-wrap { flex: 1 1 140px; min-width: 0; }
  table.mobile-cards-proj td.col-act { padding-top: 4px; }
  table.mobile-cards-proj td.col-act button { width: 100%; height: 32px; }

  table.mobile-cards-logs td.col-log-detail {
    align-items: flex-start;
    text-align: right;
    overflow: visible !important;
    text-overflow: clip !important;
    word-break: break-word;
  }

  table.mobile-cards-notes td.col-note-body { display: block; padding: 2px 0; }
  table.mobile-cards-notes td.col-note-proj { justify-content: flex-end; }
  table.mobile-cards-notes td.col-note-act {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    justify-content: flex-end;
    padding-top: 4px;
  }
  table.mobile-cards-notes td.col-note-act button { margin-left: 0 !important; flex: 1 1 auto; min-height: 30px; }

  table.mobile-cards-revs td.col-rev-path button { text-align: right; overflow-wrap: anywhere; word-break: break-all; }
  table.mobile-cards-revs td.col-rev-act {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    padding-top: 4px;
  }
  table.mobile-cards-revs td.col-rev-act button { margin-left: 0 !important; flex: 1 1 auto; min-height: 30px; }

  table.mobile-cards-cands td.col-cand-body { display: block; padding: 2px 0; }
  table.mobile-cards-cands td.col-cand-act button { width: 100%; min-height: 30px; }

  .mem-item { grid-template-columns: 1fr; padding: 11px 12px; gap: 8px; }
  .mem-actions { width: 100%; gap: 6px; }
  .mem-actions button { height: 30px; padding: 0 10px; }
  .mem-actions select { height: 30px; flex: 1 1 130px; min-width: 0; max-width: 100%; }
  .pager-bar { flex-wrap: wrap; padding: 10px 12px; }

  .kb-side { max-height: 230px; }
  .kb-doc-head { padding: 10px 12px; }
  #kb-doc-title { overflow-wrap: anywhere; word-break: break-word; }
  .kb-doc-pre { padding: 12px; max-height: 60vh; font-size: 11.5px; }
  .kb-editor-box { padding: 10px 12px; }
  .kb-editor-box textarea { min-height: 260px; }

  .preset-row { padding: 8px 12px 0; }
  .preset-btn {
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    height: auto;
    min-height: 26px;
    padding: 3px 9px;
  }
  .sandbox-box { padding: 10px 12px 12px; }
  .reg-grid { padding: 10px 12px; gap: 10px; }
  .reg-grid textarea { height: 220px; }
  #unreg-cwds-box .tools { gap: 6px; }

  .toast { left: 12px; right: 12px; bottom: 14px; text-align: center; }
  .foot { gap: 4px; font-size: 10.5px; }
}

@media (max-width: 340px) {
  .summary-value { font-size: 15.5px; }
  .summary-card { padding: 9px 9px; }
}
"""

PANEL_JS = r"""(() => {
  const $ = (id) => document.getElementById(id);
  const meta = (name) => document.querySelector(`meta[name="dev-brain-${name}"]`)?.getAttribute("content") || "";
  const TOKEN = meta("token");
  const UI_CFG = (() => {
    try {
      const parsed = JSON.parse(meta("cfg") || "{}");
      if (parsed && typeof parsed === "object") return parsed;
    } catch {}
    return {};
  })();
  const SHARED_ID = String(UI_CFG.sharedId || "shared");
  const WORK_SHARED_ID = String(UI_CFG.workSharedId || "work/shared");
  const SHARED_ALIASES = new Set((UI_CFG.sharedAliases || [SHARED_ID, "shared", "shared-infra"]).map((s) => String(s).toLowerCase()));
  const WORK_SHARED_ALIASES = new Set((UI_CFG.workSharedAliases || [WORK_SHARED_ID, "work/shared", "work/work-shared", "work/global"]).map((s) => String(s).toLowerCase()));

  const store = (() => {
    const mem = new Map();
    return {
      get(k) {
        try { return localStorage.getItem(k); } catch { return mem.get(k) ?? null; }
      },
      set(k, v) {
        try { localStorage.setItem(k, String(v)); } catch { mem.set(k, String(v)); }
      },
    };
  })();

  const state = {
    tab: store.get("dev-brain.tab") || "overview",
    overview: null,
    overviewDomain: "",
    logKind: "",
    logCaller: "",
    memMode: "project", // "project" | "profile"
    memDomain: "",
    memProj: "__ALL__",
    memCat: "",
    memStatus: "active",
    memSort: "importance",
    memQuery: "",
    memItems: [],
    memTotal: 0,
    memHasMore: false,
    editingMemId: null,
    profileDomain: "all",
    profileStatus: "active",
    profileItems: [],
    editingProfileId: null,
    noteDomain: "",
    noteProj: "__ALL__",
    noteStatus: "open",
    noteItems: [],
    editingNoteId: null,
    kbScope: "",
    kbFilter: "",
    kbDocs: [],
    kbActivePath: "",
    kbActiveRaw: "",
    kbEditMode: false,
    kbDiffRevId: null,
    kbDiffData: null,
    candidatesOpen: false,
    candidates: [],
    unregisteredCwds: [],
    confirmKey: "",
    registeredIds: new Set(),
    projectDomainMap: {},
    knownProjects: [
      SHARED_ID,
      "global",
      WORK_SHARED_ID,
    ],
  };

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function richText(s) {
    return esc(s)
      .replace(/`([^`\n]{1,120})`/g, '<code class="inline-code">$1</code>')
      .replace(/\*\*([^*\n]{1,140})\*\*/g, '<strong>$1</strong>');
  }

  function fmtCount(n) {
    return Number(n || 0).toLocaleString("en-US");
  }

  function fmtBytes(n) {
    n = Number(n || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1048576).toFixed(2)} MB`;
  }

  function fmtRelTime(ms) {
    if (!ms) return "-";
    const num = Number(ms);
    const ts = num < 1e11 ? num * 1000 : num;
    const diff = Date.now() - ts;
    if (diff >= 0 && diff < 60_000) return "刚刚";
    if (diff >= 0 && diff < 3600_000) return `${Math.floor(diff / 60_000)} 分钟前`;
    if (diff >= 0 && diff < 86400_000) return `${Math.floor(diff / 3600_000)} 小时前`;
    const d = new Date(ts);
    if (isNaN(d)) return "-";
    return d.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
  }

  function isStaleNote(ms) {
    const num = Number(ms || 0);
    const ts = num < 1e11 ? num * 1000 : num;
    return ts > 0 && (Date.now() - ts) > 14 * 86400_000;
  }

  function toast(msg, isErr = false) {
    const el = $("toast");
    el.textContent = msg;
    el.style.background = isErr ? "var(--db-red)" : "var(--db-fg)";
    el.style.color = isErr ? "#fff" : "var(--db-bg)";
    el.hidden = false;
    clearTimeout(el._t);
    el._t = setTimeout(() => { el.hidden = true; }, 3200);
  }

  function setBusy(busy) {
    const btn = $("btn-refresh");
    const bar = $("progress");
    btn.classList.toggle("busy", busy);
    btn.disabled = busy;
    bar.hidden = !busy;
  }

  function showGlobalError(msg) {
    const box = $("global-error");
    if (!msg) {
      box.hidden = true;
      return;
    }
    box.innerHTML = `<strong>无法读取开发大脑服务数据</strong><div>${esc(msg)}</div><button type="button" id="btn-err-retry" style="margin-top:8px">重新加载</button>`;
    box.hidden = false;
    $("btn-err-retry")?.addEventListener("click", () => refreshCurrent());
  }

  async function api(path, opts = {}) {
    const baseHref = location.href.replace(/\/panel\/?(?=[?#]|$)/, "/");
    const url = new URL("api/panel/" + path, baseHref);
    url.searchParams.set("_t", TOKEN);
    const headers = opts.body ? { "Content-Type": "text/plain;charset=UTF-8", ...(opts.headers || {}) } : (opts.headers || {});
    const res = await fetch(url.href, {
      ...opts,
      headers,
      cache: "no-store",
      signal: AbortSignal.timeout(15000),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  function projectDomainOf(pid) {
    if (!pid) return "personal";
    if (state.projectDomainMap[pid]) return state.projectDomainMap[pid];
    return String(pid).toLowerCase().startsWith("work/") ? "work" : "personal";
  }

  function projectLabelOpt(pid) {
    if (!state.registeredIds.size || state.registeredIds.has(pid)) return esc(pid);
    return `${esc(pid)} (未登记)`;
  }

  function syncProjectSelects() {
    const memPool = state.memDomain
      ? state.knownProjects.filter((p) => projectDomainOf(p) === state.memDomain)
      : state.knownProjects;
    const memSel = $("mem-proj");
    const prevMem = memSel.value || state.memProj;
    memSel.innerHTML = `<option value="__ALL__">${state.memDomain === "work" ? "全部工作项目" : state.memDomain === "personal" ? "全部个人项目" : "全部项目域 (同域总览)"}</option>` +
      memPool.map((p) => `<option value="${esc(p)}">${projectLabelOpt(p)}</option>`).join("");
    memSel.value = memPool.includes(prevMem) || prevMem === "__ALL__" ? prevMem : "__ALL__";
    state.memProj = memSel.value;

    const notePool = state.noteDomain
      ? state.knownProjects.filter((p) => projectDomainOf(p) === state.noteDomain)
      : state.knownProjects;
    const noteSel = $("note-proj-sel");
    if (noteSel) {
      const prevNote = noteSel.value || state.noteProj;
      noteSel.innerHTML = `<option value="__ALL__">全部项目</option>` +
        notePool.map((p) => `<option value="${esc(p)}">${esc(p)}</option>`).join("");
      noteSel.value = notePool.includes(prevNote) || prevNote === "__ALL__" ? prevNote : "__ALL__";
      state.noteProj = noteSel.value;
    }

    const writeOpts = state.knownProjects.map((p) => `<option value="${esc(p)}">${esc(p)}</option>`).join("");
    $("new-mem-proj").innerHTML = writeOpts;
    $("new-note-proj").innerHTML = writeOpts;
  }

  function renderSummaryStrip(d) {
    const bd = d.by_domain || {};
    const pCnt = bd.personal?.memories_active ?? d.memories_active;
    const wCnt = bd.work?.memories_active ?? 0;
    const cards = [
      {
        label: "活跃项目记忆",
        icon: '<path d="M4 6c0 1.66 3.58 3 8 3s8-1.34 8-3-3.58-3-8-3-8 1.34-8 3Z"/><path d="M4 6v6c0 1.66 3.58 3 8 3s8-1.34 8-3V6"/><path d="M4 12v6c0 1.66 3.58 3 8 3s8-1.34 8-3v-6"/>',
        val: fmtCount(d.memories_active),
        sub: `个人 ${fmtCount(pCnt)} · 工作 ${fmtCount(wCnt)} · 归档 ${fmtCount(d.memories_archived)}`,
      },
      {
        label: "云端知识库与技能",
        icon: '<path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20"/>',
        val: `${fmtCount(d.cloud_skills)} 个技能`,
        sub: `文档 ${fmtCount(d.kb_docs)} 篇 · 修订 ${fmtCount(d.kb_revisions)} 次`,
      },
      {
        label: "网关无感查找",
        icon: '<path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z"/>',
        val: `${fmtCount(d.recall_stats?.hits ?? 0)} 次命中`,
        sub: `静默跳过 ${fmtCount(d.recall_stats?.skips ?? 0)} · 隔离拦截 ${fmtCount(d.recall_stats?.isolated ?? 0)}`,
      },
      {
        label: "跨端未结待办",
        icon: '<path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/>',
        val: fmtCount(d.notes_open),
        sub: `已登记隔离项目域 ${fmtCount(d.registered_projects_count)} 个`,
      },
      {
        label: "存储与常驻资源",
        icon: '<rect x="2" y="3" width="20" height="7" rx="2"/><rect x="2" y="14" width="20" height="7" rx="2"/><path d="M6 6.5h.01M6 17.5h.01"/>',
        val: fmtBytes(d.db_bytes_total),
        sub: `进程 RSS ${fmtBytes(d.rss_bytes)} · SQLite FTS5`,
      },
    ];
    $("summary-strip").innerHTML = cards.map((c) => `
      <div class="summary-card">
        <div class="summary-label"><svg viewBox="0 0 24 24" aria-hidden="true">${c.icon}</svg><span>${esc(c.label)}</span></div>
        <div class="summary-value">${esc(c.val)}</div>
        <div class="summary-sub">${esc(c.sub)}</div>
      </div>
    `).join("");

    const noteBadge = $("nav-notes-count");
    if (noteBadge) {
      noteBadge.textContent = String(d.notes_open || 0);
      noteBadge.hidden = !d.notes_open;
    }
    const profBadge = $("sub-profile-count");
    if (profBadge) {
      profBadge.textContent = String(d.user_memories_active || 0);
    }
    $("ver-chip").textContent = `v${d.version || "2.2"}`;
    $("foot-updated").textContent = `最后更新 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  }

  function domainBadge(pid, dom) {
    const d = dom || projectDomainOf(pid);
    const low = String(pid || "").toLowerCase();
    if (d === "work") {
      if (WORK_SHARED_ALIASES.has(low)) {
        return `<span class="chip warn">工作公共基线 work</span>`;
      }
      return `<span class="chip work">工作隔离域 work</span>`;
    }
    if (state.registeredIds.size && !state.registeredIds.has(pid)) {
      return `<span class="chip warn">未进注册表</span>`;
    }
    if (SHARED_ALIASES.has(low)) return `<span class="chip accent">公共基建 ${esc(SHARED_ID)}</span>`;
    if (low === "global") return `<span class="chip">全局偏好 global</span>`;
    return `<span class="chip ok">个人项目域 personal</span>`;
  }

  function callerBadge(caller, host) {
    const c = caller || "-";
    const cls = c !== "-" && c !== "anonymous" ? "accent" : "";
    const sub = host && host !== c ? ` <span class="faint">(${esc(host)})</span>` : "";
    return `<span class="chip ${cls} mono">${esc(c)}</span>${sub}`;
  }

  async function ensureOverview() {
    if (!state.overview) {
      const d = await api("overview");
      applyOverviewMeta(d);
    }
  }

  function applyOverviewMeta(d) {
    state.overview = d;
    state.registeredIds = new Set(d.registered_project_ids || []);
    if (d.project_domain_map && typeof d.project_domain_map === "object") {
      state.projectDomainMap = d.project_domain_map;
    }
    if (Array.isArray(d.project_ids) && d.project_ids.length) {
      state.knownProjects = d.project_ids;
      syncProjectSelects();
    }
    renderSummaryStrip(d);
  }

  async function loadOverview() {
    const qs = new URLSearchParams({ kind: state.logKind });
    if (state.overviewDomain) qs.set("domain", state.overviewDomain);
    const d = await api(`overview?${qs.toString()}`);
    applyOverviewMeta(d);

    const projs = d.projects || [];
    const maxActive = Math.max(1, ...projs.map((p) => Number(p.active_count) || 0));
    $("proj-tbody").innerHTML = projs.map((p) => {
      const pct = Math.max(2, Math.round(((Number(p.active_count) || 0) / maxActive) * 100));
      return `<tr>
        <td class="col-proj"><code class="mono" style="font-weight:600">${esc(p.project_id)}</code></td>
        <td data-label="隔离级别">${domainBadge(p.project_id, p.domain)}</td>
        <td class="num" data-label="活跃记忆"><strong>${fmtCount(p.active_count)}</strong></td>
        <td class="col-share" data-label="容量占比"><div class="share-wrap"><div class="share-bar"><i style="width:${pct}%"></i></div><span class="faint" style="font-size:11px;min-width:34px;text-align:right">${fmtCount(p.archived_count)} 归档</span></div></td>
        <td class="muted" data-label="最近写入">${fmtRelTime(p.last_updated_at)}</td>
        <td class="num col-act"><button type="button" data-jump-proj="${esc(p.project_id)}" data-jump-dom="${esc(p.domain || projectDomainOf(p.project_id))}">管理记忆 →</button></td>
      </tr>`;
    }).join("") || `<tr><td colspan="6" class="muted">暂无项目数据</td></tr>`;

    // Sync caller dropdown dynamically from real logs
    const logs = d.recent_logs || [];
    const sel = $("log-caller-sel");
    const prevCaller = state.logCaller;
    const callers = [...new Set(logs.map((r) => r.caller_name).filter(Boolean))].sort();
    sel.innerHTML = `<option value="">全部设备/来源</option>` + callers.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
    sel.value = callers.includes(prevCaller) ? prevCaller : "";
    state.logCaller = sel.value;
    renderAuditRows(logs);
  }

  function renderAuditRows(logs) {
    const filtered = state.logCaller ? logs.filter((r) => (r.caller_name || "") === state.logCaller) : logs;
    $("logs-tbody").innerHTML = filtered.map((r) => {
      const st = r.status || "-";
      const cls = (st === "ok" || st === "hit") ? "ok" : (st === "isolated" || st === "error") ? "danger" : (st === "skip" ? "warn" : "");
      return `<tr>
        <td class="muted" data-label="时间" style="white-space:nowrap">${fmtRelTime(r.ts)}</td>
        <td data-label="设备 / 来源">${callerBadge(r.caller_name, r.host_hint)}</td>
        <td data-label="动作"><code class="inline-code">${esc(r.action)}</code></td>
        <td data-label="命中项目域">${r.project_id ? `<code class="mono">${esc(r.project_id)}</code>` : `<span class="faint">-</span>`}</td>
        <td data-label="状态"><span class="chip ${cls}">${esc(st)}</span></td>
        <td class="num muted" data-label="耗时">${Number(r.duration_ms || 0)} ms</td>
        <td class="muted col-log-detail" data-label="详情" style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(r.detail || "")}">${esc(r.detail || "-")}</td>
      </tr>`;
    }).join("") || `<tr><td colspan="7" class="muted">当前筛选下暂无调用记录</td></tr>`;
  }

  async function loadMemories(append = false) {
    await ensureOverview();
    syncProjectSelects();
    const offset = append ? state.memItems.length : 0;
    const qs = new URLSearchParams({
      status: state.memStatus,
      query: state.memQuery,
      sort: state.memSort,
      limit: "50",
      offset: String(offset),
    });
    if (state.memDomain) qs.set("domain", state.memDomain);
    if (state.memCat) qs.set("category", state.memCat);
    if (state.memProj && state.memProj !== "__ALL__") qs.set("project_id", state.memProj);
    else qs.set("cross_project", "1");

    const d = await api("memories?" + qs.toString());
    const batch = d.items || [];
    state.memItems = append ? state.memItems.concat(batch) : batch;
    state.memTotal = Number(d.total ?? state.memItems.length);
    state.memHasMore = Boolean(d.has_more);
    renderMemoryList();
  }

  function renderMemoryList() {
    $("mem-count-hint").textContent = `已加载 ${fmtCount(state.memItems.length)} / 共 ${fmtCount(state.memTotal)} 条`;
    const list = $("mem-list");
    if (!state.memItems.length) {
      list.innerHTML = `<div class="state"><strong>没有匹配的记忆条目</strong><div>可切换项目域、状态筛选或更换搜索词。</div></div>`;
      $("mem-pager").hidden = true;
      return;
    }
    const cats = ["PROJECT_RULES", "ARCHITECTURE", "CONSTRAINTS", "CONFIG_VALUES", "TROUBLESHOOTING", "DECISION", "NAMING"];
    list.innerHTML = state.memItems.map((m) => {
      const isEditing = state.editingMemId === m.id;
      const moveOpts = state.knownProjects
        .filter((p) => p !== m.project_id)
        .map((p) => `<option value="${esc(p)}">迁移至 ${esc(p)}</option>`)
        .join("");
      const confirmKey = `arch:${m.id}`;
      const isConfirming = state.confirmKey === confirmKey;
      const archBtn = m.status === "active"
        ? (isConfirming
          ? `<button type="button" class="danger-solid" data-mem-archive-confirm="${m.id}">确认归档</button><button type="button" data-confirm-cancel="1">取消</button>`
          : `<button type="button" class="danger" data-mem-archive="${m.id}">归档</button>`)
        : `<button type="button" data-mem-restore="${m.id}">恢复活跃</button>`;

      const editorHtml = isEditing ? `
        <div class="inline-editor" data-mem-editor="${m.id}">
          <div class="tools">
            <select data-edit-proj="${m.id}">${state.knownProjects.map((p) => `<option value="${esc(p)}" ${p === m.project_id ? "selected" : ""}>${esc(p)}</option>`).join("")}</select>
            <select data-edit-cat="${m.id}">${cats.map((c) => `<option value="${c}" ${c === m.category ? "selected" : ""}>${c}</option>`).join("")}</select>
            <label class="muted" style="font-size:11.5px">权重 <input data-edit-imp="${m.id}" type="number" min="1" max="100" value="${Number(m.importance || 60)}" style="width:66px"></label>
            <input data-edit-tags="${m.id}" type="text" value="${esc(m.tags || "")}" placeholder="标签（逗号分隔）" style="min-width:170px;flex:1">
          </div>
          <textarea data-edit-content="${m.id}">${esc(m.content)}</textarea>
          <div class="tools">
            <button type="button" class="primary" data-mem-save="${m.id}">保存修改</button>
            <button type="button" data-mem-cancel="${m.id}">取消</button>
          </div>
        </div>
      ` : "";

      const mDom = m.domain || projectDomainOf(m.project_id);
      return `<div class="mem-item">
        <div>
          <div class="mem-meta">
            <code class="mono faint">#${m.id}</code>
            <span class="chip ${mDom === "work" ? "work" : ""}">${esc(mDom)}</span>
            <span class="chip accent mono">${esc(m.project_id)}</span>
            <span class="chip mono">${esc(m.category)}</span>
            <span class="chip">权重 ${Number(m.importance || 60)}</span>
            ${m.status === "archived" ? `<span class="chip warn">已归档</span>` : ""}
          </div>
          ${isEditing ? editorHtml : `<div class="mem-body">${richText(m.content)}</div>`}
          <div class="mem-foot">
            <span>来源: ${esc(m.source_host || "-")}</span>
            <span>更新: ${fmtRelTime(m.updated_at)}</span>
            ${Number(m.hit_count || 0) > 0 ? `<span>命中: ${Number(m.hit_count)} 次</span>` : ""}
            ${m.tags ? `<span>标签: ${esc(m.tags)}</span>` : ""}
          </div>
        </div>
        <div class="mem-actions">
          <button type="button" data-mem-edit="${m.id}">${isEditing ? "收起编辑" : "编辑"}</button>
          <select data-mem-move="${m.id}" aria-label="迁移项目域">
            <option value="">纠偏归属...</option>
            ${moveOpts}
          </select>
          ${archBtn}
        </div>
      </div>`;
    }).join("");

    const pager = $("mem-pager");
    pager.hidden = !state.memItems.length;
    $("mem-pager-info").textContent = `当前显示 ${fmtCount(state.memItems.length)} / 共 ${fmtCount(state.memTotal)} 条记忆`;
    $("btn-mem-more").hidden = !state.memHasMore;
  }

  async function loadUserProfiles() {
    await ensureOverview();
    const qs = new URLSearchParams({
      status: state.profileStatus,
      domain: state.profileDomain || "all",
    });
    const d = await api(`user-profile?${qs.toString()}`);
    state.profileItems = d.items || [];
    renderUserProfiles();
  }

  function renderUserProfiles() {
    const list = $("profile-list");
    if (!state.profileItems.length) {
      list.innerHTML = `<div class="state"><strong>暂无协作偏好记录</strong><div>点击右上角「+ 新增偏好」添加个人或工作域工作习惯。</div></div>`;
      return;
    }
    list.innerHTML = state.profileItems.map((u) => {
      const isEditing = state.editingProfileId === u.id;
      const uDom = u.domain === "work" ? "work" : "personal";
      const bodyHtml = isEditing ? `
        <div class="inline-editor">
          <div class="tools">
            <select data-prof-dom="${u.id}">
              <option value="personal" ${uDom === "personal" ? "selected" : ""}>personal (个人域)</option>
              <option value="work" ${uDom === "work" ? "selected" : ""}>work (工作域)</option>
            </select>
            <input data-prof-cat="${u.id}" type="text" value="${esc(u.category || "preference")}" placeholder="分类" style="width:160px">
          </div>
          <textarea data-prof-content="${u.id}">${esc(u.content)}</textarea>
          <div class="tools">
            <button type="button" class="primary" data-prof-save="${u.id}">保存</button>
            <button type="button" data-prof-cancel="${u.id}">取消</button>
          </div>
        </div>
      ` : `<div class="mem-body">${richText(u.content)}</div>`;

      return `<div class="mem-item">
        <div>
          <div class="mem-meta">
            <code class="mono faint">#${u.id}</code>
            <span class="chip ${uDom === "work" ? "work" : "ok"}">${esc(uDom)}</span>
            <span class="chip accent mono">${esc(u.category || "preference")}</span>
            ${u.status === "archived" ? `<span class="chip warn">已归档</span>` : `<span class="chip ok">生效中</span>`}
          </div>
          ${bodyHtml}
          <div class="mem-foot"><span>来源: ${esc(u.source_host || "-")}</span><span>更新: ${fmtRelTime(u.updated_at)}</span></div>
        </div>
        <div class="mem-actions">
          <button type="button" data-prof-edit="${u.id}">${isEditing ? "收起" : "编辑"}</button>
          ${u.status === "active"
            ? `<button type="button" class="danger" data-prof-archive="${u.id}">归档</button>`
            : `<button type="button" data-prof-restore="${u.id}">恢复</button>`}
        </div>
      </div>`;
    }).join("");
  }

  async function loadNotes() {
    await ensureOverview();
    syncProjectSelects();
    const qs = new URLSearchParams({ status: state.noteStatus });
    if (state.noteDomain) qs.set("domain", state.noteDomain);
    if (state.noteProj && state.noteProj !== "__ALL__") qs.set("project_id", state.noteProj);
    const d = await api(`notes?${qs.toString()}`);
    state.noteItems = d.items || [];
    renderNotes();
  }

  function renderNotes() {
    const tbody = $("notes-tbody");
    if (!state.noteItems.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="muted">当前筛选下暂无跨端待办事项</td></tr>`;
      return;
    }
    tbody.innerHTML = state.noteItems.map((n) => {
      const open = n.status === "pending" || n.status === "active";
      const isEditing = state.editingNoteId === n.id;
      const cls = n.status === "done" ? "ok" : (open ? "warn" : "");
      const staleChip = open && isStaleNote(n.updated_at) ? ` <span class="chip warn" title="超过 14 天未更新，请核查是否已完结以免持续占用上下文">陈旧 &gt;14d</span>` : "";

      if (isEditing) {
        return `<tr>
          <td><code class="mono faint">#${n.id}</code></td>
          <td colspan="5">
            <div class="inline-editor" style="margin:0">
              <div class="tools">
                <select data-note-edit-proj="${n.id}">${state.knownProjects.map((p) => `<option value="${esc(p)}" ${p === n.project_id ? "selected" : ""}>${esc(p)}</option>`).join("")}</select>
                <input data-note-edit-title="${n.id}" type="text" value="${esc(n.title || "")}" placeholder="标题" style="min-width:240px;flex:1">
                <select data-note-edit-st="${n.id}">
                  <option value="active" ${n.status === "active" ? "selected" : ""}>active</option>
                  <option value="pending" ${n.status === "pending" ? "selected" : ""}>pending</option>
                  <option value="done" ${n.status === "done" ? "selected" : ""}>done</option>
                  <option value="dismissed" ${n.status === "dismissed" ? "selected" : ""}>dismissed</option>
                </select>
              </div>
              <textarea data-note-edit-content="${n.id}">${esc(n.content)}</textarea>
              <div class="tools">
                <button type="button" class="primary" data-note-save="${n.id}">保存待办</button>
                <button type="button" data-note-cancel="${n.id}">取消</button>
              </div>
            </div>
          </td>
        </tr>`;
      }

      const nDom = n.domain || projectDomainOf(n.project_id);
      return `<tr>
        <td data-label="ID"><code class="mono faint">#${n.id}</code></td>
        <td class="col-note-proj" data-label="所属项目域"><span class="chip ${nDom === "work" ? "work" : ""}" style="margin-right:4px">${esc(nDom)}</span><span class="chip accent mono">${esc(n.project_id)}</span></td>
        <td data-label="状态"><span class="chip ${cls}">${esc(n.status)}</span>${staleChip}</td>
        <td class="col-note-body" style="line-height:1.5">${n.title ? `<strong style="display:block;margin-bottom:2px">${esc(n.title)}</strong>` : ""}${richText(n.content)}</td>
        <td class="muted" data-label="更新时间" style="white-space:nowrap">${fmtRelTime(n.updated_at)}</td>
        <td class="num col-note-act" style="white-space:nowrap">
          <button type="button" data-note-edit="${n.id}">编辑</button>
          ${open ? `
            <button type="button" data-note-done="${n.id}" style="margin-left:4px">完成</button>
            <button type="button" class="danger" data-note-dismiss="${n.id}" style="margin-left:4px">忽略</button>
          ` : `<button type="button" data-note-reopen="${n.id}" style="margin-left:4px">重新打开</button>`}
        </td>
      </tr>`;
    }).join("");
  }

  function renderDiffHtml(diffText) {
    return String(diffText || "").split("\n").map((line) => {
      if (line.startsWith("+") && !line.startsWith("+++")) return `<div class="diff-add">${esc(line)}</div>`;
      if (line.startsWith("-") && !line.startsWith("---")) return `<div class="diff-del">${esc(line)}</div>`;
      if (line.startsWith("@@") || line.startsWith("---") || line.startsWith("+++")) return `<div class="diff-hunk">${esc(line)}</div>`;
      return `<div>${esc(line)}</div>`;
    }).join("");
  }

  function renderKbDocPayload(doc) {
    if (!doc) return;
    state.kbActivePath = doc.rel_path;
    state.kbActiveRaw = doc.raw_content || doc.content || "";
    state.kbEditMode = false;
    renderKbList();
    $("kb-doc-title").textContent = doc.rel_path;
    $("kb-doc-meta").innerHTML = `<span class="chip accent mono">${esc(doc.owner_scope || doc.scope)}</span> <span class="muted">${fmtCount(doc.total_lines)} 行</span>`;
    $("kb-doc-body").textContent = state.kbActiveRaw;
    $("kb-doc-body").hidden = false;
    $("kb-editor-box").hidden = true;
    const editable = /^(rules|docs\/infrastructure|skills)\//.test(doc.rel_path) && /\.(md|txt)$/i.test(doc.rel_path);
    $("btn-kb-edit").hidden = !editable;
    $("btn-kb-edit").textContent = "编辑文档";
  }

  async function loadKb() {
    const d = await api("kb");
    state.kbDocs = d.docs || [];
    renderKbList();
    if (!state.kbActivePath && d.initial_doc) {
      renderKbDocPayload(d.initial_doc);
    } else if (!state.kbActivePath && state.kbDocs.length) {
      await openKbDoc(state.kbDocs[0].rel_path);
    }

    const revs = d.revisions || [];
    $("rev-tbody").innerHTML = revs.map((r) => {
      const cKey = `rb:${r.id}`;
      const confirming = state.confirmKey === cKey;
      const diffOpen = state.kbDiffRevId === r.id;
      const actHtml = confirming
        ? `<button type="button" class="danger-solid" data-rev-confirm="${r.id}" data-rev-path="${esc(r.rel_path)}">确认回滚</button> <button type="button" data-confirm-cancel="1">取消</button>`
        : `<button type="button" data-rev-diff="${r.id}">${diffOpen ? "收起 Diff" : "查看 Diff"}</button> <button type="button" class="danger" data-rev-ask="${r.id}" style="margin-left:4px">回滚至此版前</button>`;
      const mainRow = `<tr>
        <td data-label="版本号"><code class="mono">rev#${r.id}</code></td>
        <td class="col-rev-path" data-label="文档路径"><button type="button" style="border:0;padding:0;background:transparent;color:var(--db-accent)" class="mono" data-open-doc="${esc(r.rel_path)}">${esc(r.rel_path)}</button></td>
        <td data-label="来源端"><span class="chip mono">${esc(r.source_host || "-")}</span></td>
        <td class="muted" data-label="修订原因">${esc(r.reason || "-")}</td>
        <td class="muted" data-label="修订时间" style="white-space:nowrap">${fmtRelTime(r.created_at)}</td>
        <td class="num col-rev-act" style="white-space:nowrap">${actHtml}</td>
      </tr>`;
      if (diffOpen && state.kbDiffData) {
        return mainRow + `<tr><td colspan="6" style="padding:0 14px 12px"><div class="diff-box">${renderDiffHtml(state.kbDiffData.diff)}</div></td></tr>`;
      }
      return mainRow;
    }).join("") || `<tr><td colspan="6" class="muted">暂无云端在线修订记录</td></tr>`;

    if (state.candidatesOpen) {
      await loadCandidates();
    }
  }

  async function loadCandidates() {
    const d = await api("candidates");
    state.candidates = d.items || [];
    $("cand-tbody").innerHTML = state.candidates.map((c) => {
      const target = (c.suggested_kb_targets && c.suggested_kb_targets[0]) || "docs/infrastructure/getting-started.md";
      return `<tr>
        <td data-label="ID"><code class="mono faint">#${c.id}</code></td>
        <td data-label="项目域"><span class="chip accent mono">${esc(c.project_id)}</span></td>
        <td class="col-cand-body">${esc(c.content.slice(0, 120))}${c.content.length > 120 ? "..." : ""}</td>
        <td data-label="推荐文档"><code class="inline-code">${esc(target)}</code></td>
        <td class="num col-cand-act"><button type="button" data-cand-fill="${c.id}" data-cand-target="${esc(target)}">填入晋升</button></td>
      </tr>`;
    }).join("") || `<tr><td colspan="5" class="muted">暂无高权重要晋升候选</td></tr>`;
  }

  function renderKbList() {
    const q = state.kbFilter.toLowerCase();
    const list = state.kbDocs.filter((doc) => {
      if (state.kbScope && doc.scope !== state.kbScope) return false;
      if (!q) return true;
      return doc.rel_path.toLowerCase().includes(q) || String(doc.title || "").toLowerCase().includes(q);
    });
    $("kb-list").innerHTML = list.map((doc) => `
      <button type="button" class="kb-row ${doc.rel_path === state.kbActivePath ? "active" : ""}" data-open-doc="${esc(doc.rel_path)}">
        <span class="kb-row-title">${esc(doc.title || doc.rel_path)}</span>
        <span class="kb-row-sub mono">${esc(doc.rel_path)} · ${fmtBytes(doc.size_bytes)}</span>
      </button>
    `).join("") || `<div class="state" style="margin:10px">无匹配文档或技能</div>`;
  }

  async function openKbDoc(relPath) {
    state.kbActivePath = relPath;
    renderKbList();
    const doc = await api(`kb-doc?path=${encodeURIComponent(relPath)}`);
    renderKbDocPayload(doc);
  }

  async function loadRegistry() {
    const d = await api("registry");
    $("iso-patterns").value = (d.isolated_patterns || []).join("\n");
    $("proj-reg-json").value = JSON.stringify(d.projects || [], null, 2);
    state.unregisteredCwds = d.unregistered_cwds || [];
    $("unreg-cwds-box").innerHTML = state.unregisteredCwds.length
      ? state.unregisteredCwds.map((u) => `
        <div class="tools" style="justify-content:space-between;padding:5px 0;border-bottom:1px dashed var(--db-line)">
          <div>
            <code class="inline-code">${esc(u.cwd)}</code>
            <span class="faint" style="font-size:11px;margin-left:6px">${esc(u.caller_name || "")} · 跳过 ${u.hits} 次 · ${fmtRelTime(u.last_ts)}</span>
          </div>
          <div class="tools">
            <button type="button" style="height:24px;font-size:11px" data-add-proj-cwd="${esc(u.cwd)}">+ 登记为新项目</button>
            <button type="button" class="danger" style="height:24px;font-size:11px" data-add-iso-cwd="${esc(u.cwd)}">+ 加入隔离黑名单</button>
          </div>
        </div>
      `).join("")
      : `<div class="muted" style="font-size:12px">暂无最近被跳过的未登记非涉密目录。</div>`;
  }

  async function runCwdTest(cwdInput) {
    const cwd = (cwdInput ?? $("test-cwd").value).trim();
    if (!cwd) return;
    $("test-cwd").value = cwd;
    const r = await api(`resolve-cwd?cwd=${encodeURIComponent(cwd)}`);
    const box = $("test-cwd-res");
    if (r.isolated) {
      box.innerHTML = `<span class="chip danger">触发高敏目录硬熔断 (local-isolated)</span> 命中规则 <code class="inline-code">${esc(r.reason)}</code> — 网关 Hook 零注入、零上云，服务端物理拒绝读写。`;
    } else if (r.registered && r.domain === "work") {
      box.innerHTML = `<span class="chip work">命中工作隔离域 (work)</span> 归属标准域 <code class="inline-code">${esc(r.project_id)}</code>（${esc(r.label || "")}）— 仅检索 work 域同项目，严格隔离个人域及公网 KB/Git。`;
    } else if (r.registered) {
      box.innerHTML = `<span class="chip ok">命中个人项目隔离域 (personal)</span> 归属标准域 <code class="inline-code">${esc(r.project_id)}</code>（${esc(r.label || "")}）— 网关自动查找仅检索该域，严格隔离工作域及其他项目。`;
    } else {
      box.innerHTML = `<span class="chip warn">未登记目录 (保守静默)</span> 网关自动查找默认跳过，防止向未知临时目录误注入其他项目上下文。`;
    }
  }

  async function switchTab(tab) {
    state.tab = tab;
    state.confirmKey = "";
    store.set("dev-brain.tab", tab);
    for (const btn of document.querySelectorAll("#nav-tabs button[data-tab]")) {
      btn.setAttribute("aria-selected", String(btn.dataset.tab === tab));
    }
    for (const name of ["overview", "memories", "notes", "kb", "registry"]) {
      $(`sec-${name}`).hidden = name !== tab;
    }
    await refreshCurrent();
  }

  async function refreshCurrent() {
    setBusy(true);
    showGlobalError("");
    try {
      if (state.tab === "overview") await loadOverview();
      else if (state.tab === "memories") {
        if (state.memMode === "profile") await loadUserProfiles();
        else await loadMemories(false);
      }
      else if (state.tab === "notes") await loadNotes();
      else if (state.tab === "kb") await loadKb();
      else if (state.tab === "registry") await loadRegistry();
    } catch (err) {
      showGlobalError(err.message || String(err));
      toast(`读取失败: ${err.message || err}`, true);
    } finally {
      setBusy(false);
    }
  }

  function bindEvents() {
    $("nav-tabs").addEventListener("click", (ev) => {
      const tab = ev.target.closest("button[data-tab]")?.dataset.tab;
      if (tab) void switchTab(tab);
    });
    $("btn-refresh").addEventListener("click", () => void refreshCurrent());
    $("btn-theme")?.addEventListener("click", () => {
      const next = window.devBrainTheme?.toggle?.() || "light";
      toast(next === "dark" ? "已切换深色模式" : "已切换浅色模式");
    });
    $("btn-reindex").addEventListener("click", async () => {
      setBusy(true);
      try {
        const r = await api("reindex", { method: "POST", body: "{}" });
        toast(`云端知识库索引已同步：共 ${r.indexed_docs} 篇文档`);
        await refreshCurrent();
      } catch (e) {
        toast(`索引失败: ${e.message}`, true);
      } finally {
        setBusy(false);
      }
    });

    // Overview
    $("log-kind-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-kind]");
      if (!btn) return;
      state.logKind = btn.dataset.kind;
      for (const b of $("log-kind-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      void loadOverview();
    });
    $("log-caller-sel").addEventListener("change", (ev) => {
      state.logCaller = ev.target.value;
      if (state.overview) renderAuditRows(state.overview.recent_logs || []);
    });
    $("proj-tbody").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-jump-proj]");
      const pid = btn?.dataset.jumpProj;
      if (!pid) return;
      state.memMode = "project";
      state.memDomain = btn.dataset.jumpDom || "";
      for (const b of $("mem-domain-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b.dataset.mdom === state.memDomain));
      }
      $("mem-view-project").hidden = false;
      $("mem-view-profile").hidden = true;
      for (const b of $("mem-mode-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b.dataset.mode === "project"));
      }
      syncProjectSelects();
      state.memProj = pid;
      $("mem-proj").value = pid;
      void switchTab("memories");
    });

    $("overview-domain-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-odom]");
      if (!btn) return;
      state.overviewDomain = btn.dataset.odom;
      for (const b of $("overview-domain-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      void loadOverview();
    });

    // Memories vs Profile switch
    $("mem-mode-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-mode]");
      if (!btn) return;
      state.memMode = btn.dataset.mode;
      for (const b of $("mem-mode-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      $("mem-view-project").hidden = state.memMode !== "project";
      $("mem-view-profile").hidden = state.memMode !== "profile";
      void refreshCurrent();
    });

    $("mem-domain-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-mdom]");
      if (!btn) return;
      state.memDomain = btn.dataset.mdom;
      state.memProj = "__ALL__";
      for (const b of $("mem-domain-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      syncProjectSelects();
      void loadMemories(false);
    });

    // Memories filters & pagination
    $("mem-proj").addEventListener("change", (ev) => { state.memProj = ev.target.value; void loadMemories(false); });
    $("mem-cat").addEventListener("change", (ev) => { state.memCat = ev.target.value; void loadMemories(false); });
    $("mem-sort").addEventListener("change", (ev) => { state.memSort = ev.target.value; void loadMemories(false); });
    $("mem-status-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-status]");
      if (!btn) return;
      state.memStatus = btn.dataset.status;
      for (const b of $("mem-status-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      void loadMemories(false);
    });
    $("btn-mem-more").addEventListener("click", () => void loadMemories(true));

    let searchTimer = null;
    $("mem-q").addEventListener("input", (ev) => {
      state.memQuery = ev.target.value.trim();
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => void loadMemories(false), 240);
    });

    $("btn-toggle-new-mem").addEventListener("click", () => {
      const box = $("new-mem-box");
      box.hidden = !box.hidden;
      if (!box.hidden) $("new-mem-content").focus();
    });

    $("btn-save-mem").addEventListener("click", async () => {
      const project_id = $("new-mem-proj").value;
      const category = $("new-mem-cat").value;
      const importance = Number($("new-mem-imp").value || 75);
      const tags = $("new-mem-tags").value.trim();
      const content = $("new-mem-content").value.trim();
      if (!content) return toast("请输入记忆正文", true);
      try {
        await api("memories", {
          method: "POST",
          body: JSON.stringify({ action: "write", project_id, category, importance, tags, content }),
        });
        $("new-mem-content").value = "";
        $("new-mem-tags").value = "";
        $("new-mem-box").hidden = true;
        toast("记忆已安全入库");
        state.overview = null;
        await loadMemories(false);
      } catch (e) {
        toast(`写入失败: ${e.message}`, true);
      }
    });

    $("mem-list").addEventListener("change", async (ev) => {
      const sel = ev.target.closest("select[data-mem-move]");
      if (!sel || !sel.value) return;
      const id = Number(sel.dataset.memMove);
      const target_project_id = sel.value;
      sel.value = "";
      try {
        await api("memories", { method: "POST", body: JSON.stringify({ action: "move", ids: [id], target_project_id }) });
        toast(`记忆 #${id} 已迁移至 ${target_project_id}`);
        state.overview = null;
        await loadMemories(false);
      } catch (e) {
        toast(`迁移失败: ${e.message}`, true);
      }
    });

    $("mem-list").addEventListener("click", async (ev) => {
      if (ev.target.closest("[data-confirm-cancel]")) {
        state.confirmKey = "";
        renderMemoryList();
        return;
      }
      const editBtn = ev.target.closest("button[data-mem-edit]");
      if (editBtn) {
        const id = Number(editBtn.dataset.memEdit);
        state.editingMemId = state.editingMemId === id ? null : id;
        renderMemoryList();
        return;
      }
      const cancelBtn = ev.target.closest("button[data-mem-cancel]");
      if (cancelBtn) {
        state.editingMemId = null;
        renderMemoryList();
        return;
      }
      const saveBtn = ev.target.closest("button[data-mem-save]");
      if (saveBtn) {
        const id = Number(saveBtn.dataset.memSave);
        const box = $(`mem-list`).querySelector(`[data-mem-editor="${id}"]`);
        const project_id = box.querySelector(`[data-edit-proj="${id}"]`).value;
        const category = box.querySelector(`[data-edit-cat="${id}"]`).value;
        const importance = Number(box.querySelector(`[data-edit-imp="${id}"]`).value || 60);
        const tags = box.querySelector(`[data-edit-tags="${id}"]`).value.trim();
        const content = box.querySelector(`[data-edit-content="${id}"]`).value.trim();
        if (!content) return toast("记忆正文不能为空", true);
        try {
          await api("memories", {
            method: "POST",
            body: JSON.stringify({ action: "update", id, project_id, category, importance, tags, content }),
          });
          state.editingMemId = null;
          state.overview = null;
          toast(`记忆 #${id} 已原地更新`);
          await loadMemories(false);
        } catch (e) {
          toast(`更新失败: ${e.message}`, true);
        }
        return;
      }
      const restoreBtn = ev.target.closest("button[data-mem-restore]");
      if (restoreBtn) {
        const id = Number(restoreBtn.dataset.memRestore);
        try {
          await api("memories", { method: "POST", body: JSON.stringify({ action: "restore", ids: [id] }) });
          state.overview = null;
          toast(`已恢复记忆 #${id} 至活跃库`);
          await loadMemories(false);
        } catch (e) {
          toast(`恢复失败: ${e.message}`, true);
        }
        return;
      }
      const ask = ev.target.closest("button[data-mem-archive]");
      if (ask) {
        state.confirmKey = `arch:${ask.dataset.memArchive}`;
        renderMemoryList();
        return;
      }
      const conf = ev.target.closest("button[data-mem-archive-confirm]");
      if (conf) {
        const id = Number(conf.dataset.memArchiveConfirm);
        state.confirmKey = "";
        try {
          await api("memories", { method: "POST", body: JSON.stringify({ action: "archive", ids: [id], reason: "archived in Web panel" }) });
          toast(`已归档记忆 #${id}`);
          state.overview = null;
          await loadMemories(false);
        } catch (e) {
          toast(`归档失败: ${e.message}`, true);
        }
      }
    });

    // User Profiles
    $("profile-domain-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-pdom]");
      if (!btn) return;
      state.profileDomain = btn.dataset.pdom;
      for (const b of $("profile-domain-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      void loadUserProfiles();
    });
    $("profile-status-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-pstatus]");
      if (!btn) return;
      state.profileStatus = btn.dataset.pstatus;
      for (const b of $("profile-status-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      void loadUserProfiles();
    });
    $("btn-toggle-new-profile").addEventListener("click", () => {
      const box = $("new-profile-box");
      box.hidden = !box.hidden;
      if (!box.hidden) $("new-profile-content").focus();
    });
    $("btn-save-new-profile").addEventListener("click", async () => {
      const domain = $("new-profile-domain").value || "personal";
      const category = $("new-profile-cat").value.trim() || "preference";
      const content = $("new-profile-content").value.trim();
      if (!content) return toast("请输入偏好规则内容", true);
      try {
        await api("user-profile", { method: "POST", body: JSON.stringify({ action: "add", domain, category, content }) });
        $("new-profile-content").value = "";
        $("new-profile-box").hidden = true;
        state.overview = null;
        toast(`已新增 ${domain} 域协作偏好`);
        await loadUserProfiles();
      } catch (e) {
        toast(`写入失败: ${e.message}`, true);
      }
    });
    $("profile-list").addEventListener("click", async (ev) => {
      const ebtn = ev.target.closest("button[data-prof-edit]");
      if (ebtn) {
        const id = Number(ebtn.dataset.profEdit);
        state.editingProfileId = state.editingProfileId === id ? null : id;
        renderUserProfiles();
        return;
      }
      if (ev.target.closest("button[data-prof-cancel]")) {
        state.editingProfileId = null;
        renderUserProfiles();
        return;
      }
      const sbtn = ev.target.closest("button[data-prof-save]");
      if (sbtn) {
        const id = Number(sbtn.dataset.profSave);
        const domain = $("profile-list").querySelector(`[data-prof-dom="${id}"]`).value || "personal";
        const cat = $("profile-list").querySelector(`[data-prof-cat="${id}"]`).value.trim() || "preference";
        const content = $("profile-list").querySelector(`[data-prof-content="${id}"]`).value.trim();
        if (!content) return toast("偏好正文不能为空", true);
        try {
          await api("user-profile", { method: "POST", body: JSON.stringify({ action: "update", id, domain, category: cat, content }) });
          state.editingProfileId = null;
          toast(`偏好 #${id} 已更新`);
          await loadUserProfiles();
        } catch (e) {
          toast(`更新失败: ${e.message}`, true);
        }
        return;
      }
      const abtn = ev.target.closest("button[data-prof-archive]");
      const rbtn = ev.target.closest("button[data-prof-restore]");
      if (abtn || rbtn) {
        const action = abtn ? "archive" : "restore";
        const id = Number((abtn || rbtn).dataset[abtn ? "profArchive" : "profRestore"]);
        try {
          await api("user-profile", { method: "POST", body: JSON.stringify({ action, id }) });
          state.overview = null;
          toast(abtn ? `偏好 #${id} 已归档` : `偏好 #${id} 已恢复`);
          await loadUserProfiles();
        } catch (e) {
          toast(`操作失败: ${e.message}`, true);
        }
      }
    });

    // Notes
    $("note-domain-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-ndom]");
      if (!btn) return;
      state.noteDomain = btn.dataset.ndom;
      state.noteProj = "__ALL__";
      for (const b of $("note-domain-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      syncProjectSelects();
      void loadNotes();
    });
    $("note-proj-sel").addEventListener("change", (ev) => { state.noteProj = ev.target.value; void loadNotes(); });
    $("note-status-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-nstatus]");
      if (!btn) return;
      state.noteStatus = btn.dataset.nstatus;
      for (const b of $("note-status-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      void loadNotes();
    });
    $("btn-toggle-new-note").addEventListener("click", () => {
      const box = $("new-note-box");
      box.hidden = !box.hidden;
      if (!box.hidden) $("new-note-content").focus();
    });
    $("btn-save-note").addEventListener("click", async () => {
      const project_id = $("new-note-proj").value;
      const title = $("new-note-title").value.trim();
      const content = $("new-note-content").value.trim();
      if (!content) return toast("请输入待办内容", true);
      try {
        await api("notes", { method: "POST", body: JSON.stringify({ action: "upsert", project_id, title, content }) });
        $("new-note-title").value = "";
        $("new-note-content").value = "";
        $("new-note-box").hidden = true;
        toast("已创建跨端待办");
        state.overview = null;
        await loadNotes();
      } catch (e) {
        toast(`创建失败: ${e.message}`, true);
      }
    });
    $("notes-tbody").addEventListener("click", async (ev) => {
      const ebtn = ev.target.closest("button[data-note-edit]");
      if (ebtn) {
        state.editingNoteId = Number(ebtn.dataset.noteEdit);
        renderNotes();
        return;
      }
      if (ev.target.closest("button[data-note-cancel]")) {
        state.editingNoteId = null;
        renderNotes();
        return;
      }
      const sbtn = ev.target.closest("button[data-note-save]");
      if (sbtn) {
        const id = Number(sbtn.dataset.noteSave);
        const tbody = $("notes-tbody");
        const project_id = tbody.querySelector(`[data-note-edit-proj="${id}"]`).value;
        const title = tbody.querySelector(`[data-note-edit-title="${id}"]`).value.trim();
        const status = tbody.querySelector(`[data-note-edit-st="${id}"]`).value;
        const content = tbody.querySelector(`[data-note-edit-content="${id}"]`).value.trim();
        if (!content) return toast("待办正文不能为空", true);
        try {
          await api("notes", { method: "POST", body: JSON.stringify({ action: "upsert", id, project_id, title, status, content }) });
          state.editingNoteId = null;
          state.overview = null;
          toast(`待办 #${id} 已更新`);
          await loadNotes();
        } catch (e) {
          toast(`保存失败: ${e.message}`, true);
        }
        return;
      }
      const doneBtn = ev.target.closest("button[data-note-done]");
      const disBtn = ev.target.closest("button[data-note-dismiss]");
      const reopenBtn = ev.target.closest("button[data-note-reopen]");
      const id = Number(doneBtn?.dataset.noteDone || disBtn?.dataset.noteDismiss || reopenBtn?.dataset.noteReopen || 0);
      if (!id) return;
      const action = reopenBtn ? "restore" : "dismiss";
      const status = doneBtn ? "done" : (disBtn ? "dismissed" : "pending");
      try {
        await api("notes", { method: "POST", body: JSON.stringify({ action, ids: [id], status }) });
        toast(`待办 #${id} 已更新为 ${status}`);
        state.overview = null;
        await loadNotes();
      } catch (e) {
        toast(`操作失败: ${e.message}`, true);
      }
    });

    // KB & Revisions & Candidates
    $("kb-scope-pills").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-kscope]");
      if (!btn) return;
      state.kbScope = btn.dataset.kscope;
      for (const b of $("kb-scope-pills").querySelectorAll("button")) {
        b.setAttribute("aria-selected", String(b === btn));
      }
      renderKbList();
    });
    $("kb-filter").addEventListener("input", (ev) => {
      state.kbFilter = ev.target.value.trim();
      renderKbList();
    });

    $("btn-kb-edit").addEventListener("click", () => {
      if (!state.kbActivePath) return;
      state.kbEditMode = !state.kbEditMode;
      $("kb-doc-body").hidden = state.kbEditMode;
      $("kb-editor-box").hidden = !state.kbEditMode;
      $("btn-kb-edit").textContent = state.kbEditMode ? "返回阅读" : "编辑文档";
      if (state.kbEditMode) {
        $("kb-edit-textarea").value = state.kbActiveRaw;
        $("kb-edit-reason").value = "";
      }
    });
    $("btn-kb-cancel").addEventListener("click", () => {
      state.kbEditMode = false;
      $("kb-doc-body").hidden = false;
      $("kb-editor-box").hidden = true;
      $("btn-kb-edit").textContent = "编辑文档";
    });
    $("btn-kb-save").addEventListener("click", async () => {
      if (!state.kbActivePath) return;
      const content = $("kb-edit-textarea").value;
      const reason = $("kb-edit-reason").value.trim() || "面板在线编辑修订";
      try {
        const r = await api("kb-save", {
          method: "POST",
          body: JSON.stringify({ path: state.kbActivePath, content, reason }),
        });
        toast(r.action === "unchanged" ? "内容无变化" : `已保存 ${r.rel_path} (rev#${r.revision_id || "-"})`);
        await loadKb();
        await openKbDoc(state.kbActivePath);
      } catch (e) {
        toast(`保存失败: ${e.message}`, true);
      }
    });

    $("btn-toggle-candidates").addEventListener("click", async () => {
      state.candidatesOpen = !state.candidatesOpen;
      $("cand-box").hidden = !state.candidatesOpen;
      if (state.candidatesOpen) {
        try {
          await loadCandidates();
        } catch (e) {
          toast(`加载晋升候选失败: ${e.message}`, true);
        }
      }
    });

    $("btn-do-promote").addEventListener("click", async () => {
      const ids = $("prom-ids").value.split(",").map((x) => Number(x.trim())).filter(Boolean);
      const target_path = $("prom-target").value.trim();
      const section_heading = $("prom-heading").value.trim() || "## Live Project Memory Updates";
      const summary = $("prom-summary").value.trim();
      const archive_promoted = $("prom-archive").checked;
      if (!ids.length || !target_path) return toast("请填写记忆 ID 与目标文档路径", true);
      try {
        const r = await api("promote", {
          method: "POST",
          body: JSON.stringify({ memory_ids: ids, target_path, section_heading, summary, archive_promoted }),
        });
        toast(`已晋升至 ${target_path} (rev#${r.kb_update?.revision_id || "-"})`);
        $("prom-ids").value = "";
        $("prom-summary").value = "";
        state.overview = null;
        await loadKb();
      } catch (e) {
        toast(`晋升失败: ${e.message}`, true);
      }
    });

    $("sec-kb").addEventListener("click", async (ev) => {
      const fillBtn = ev.target.closest("button[data-cand-fill]");
      if (fillBtn) {
        $("prom-ids").value = fillBtn.dataset.candFill;
        $("prom-target").value = fillBtn.dataset.candTarget;
        $("prom-summary").focus();
        return;
      }
      const openBtn = ev.target.closest("[data-open-doc]");
      if (openBtn) {
        void openKbDoc(openBtn.dataset.openDoc);
        return;
      }
      if (ev.target.closest("[data-confirm-cancel]")) {
        state.confirmKey = "";
        void loadKb();
        return;
      }
      const diffBtn = ev.target.closest("button[data-rev-diff]");
      if (diffBtn) {
        const revId = Number(diffBtn.dataset.revDiff);
        if (state.kbDiffRevId === revId) {
          state.kbDiffRevId = null;
          state.kbDiffData = null;
          void loadKb();
          return;
        }
        try {
          state.kbDiffData = await api(`kb-diff?revision_id=${revId}`);
          state.kbDiffRevId = revId;
          void loadKb();
        } catch (e) {
          toast(`读取 Diff 失败: ${e.message}`, true);
        }
        return;
      }
      const askBtn = ev.target.closest("button[data-rev-ask]");
      if (askBtn) {
        state.confirmKey = `rb:${askBtn.dataset.revAsk}`;
        void loadKb();
        return;
      }
      const confBtn = ev.target.closest("button[data-rev-confirm]");
      if (confBtn) {
        const revId = Number(confBtn.dataset.revConfirm);
        const relPath = confBtn.dataset.revPath;
        state.confirmKey = "";
        try {
          await api("kb-rollback", { method: "POST", body: JSON.stringify({ revision_id: revId }) });
          toast(`已无损回滚 rev#${revId}`);
          state.kbDiffRevId = null;
          await loadKb();
          if (relPath) await openKbDoc(relPath);
        } catch (e) {
          toast(`回滚失败: ${e.message}`, true);
        }
      }
    });

    $("btn-copy-path").addEventListener("click", async () => {
      if (!state.kbActivePath) return;
      try {
        await navigator.clipboard.writeText(state.kbActivePath);
        toast(`已复制路径: ${state.kbActivePath}`);
      } catch {
        toast(state.kbActivePath);
      }
    });

    // Registry & Sandbox
    $("btn-test-cwd").addEventListener("click", () => void runCwdTest());
    $("test-cwd").addEventListener("keydown", (ev) => { if (ev.key === "Enter") void runCwdTest(); });
    $("cwd-presets").addEventListener("click", (ev) => {
      const p = ev.target.closest("button[data-preset]")?.dataset.preset;
      if (p) void runCwdTest(p);
    });

    $("unreg-cwds-box").addEventListener("click", (ev) => {
      const addProj = ev.target.closest("button[data-add-proj-cwd]")?.dataset.addProjCwd;
      if (addProj) {
        const seg = addProj.replace(/\/+$/, "").split("/").filter(Boolean).pop() || "new-project";
        try {
          const arr = JSON.parse($("proj-reg-json").value || "[]");
          if (!arr.some((p) => p.project_id === seg)) {
            arr.push({ project_id: seg, label: seg, patterns: [`/${seg}`], doc_patterns: [seg], inherits_infra: true });
            $("proj-reg-json").value = JSON.stringify(arr, null, 2);
            toast(`已预填项目 "${seg}"，请核对后点击「保存配置并立即生效」`);
          } else {
            toast(`项目 "${seg}" 已存在，可直接补充 patterns`, true);
          }
        } catch (e) {
          toast(`项目 JSON 解析失败: ${e.message}`, true);
        }
        return;
      }
      const addIso = ev.target.closest("button[data-add-iso-cwd]")?.dataset.addIsoCwd;
      if (addIso) {
        const cur = $("iso-patterns").value.trim();
        $("iso-patterns").value = (cur ? cur + "\n" : "") + addIso.toLowerCase();
        toast(`已追加 "${addIso.toLowerCase()}" 至黑名单，请点击「保存配置并立即生效」`);
      }
    });

    $("btn-save-registry").addEventListener("click", async () => {
      let projects;
      try {
        projects = JSON.parse($("proj-reg-json").value);
      } catch (e) {
        return toast(`项目注册表 JSON 语法错误: ${e.message}`, true);
      }
      const isolated_patterns = $("iso-patterns").value.split("\n").map((s) => s.trim()).filter(Boolean);
      try {
        await api("registry", { method: "POST", body: JSON.stringify({ isolated_patterns, projects }) });
        toast("隔离红线与项目路由注册表已生效");
        state.overview = null;
        await loadRegistry();
      } catch (e) {
        toast(`保存失败: ${e.message}`, true);
      }
    });
  }

  bindEvents();
  const validTabs = new Set(["overview", "memories", "notes", "kb", "registry"]);
  void switchTab(validTabs.has(state.tab) ? state.tab : "overview");
})();
"""

PANEL_TEMPLATE = """<!doctype html>
<html lang="zh-CN" data-theme="__THEME__">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="dev-brain-token" content="__TOKEN__">
  <meta name="dev-brain-cfg" content="__CFG_JSON__">
  <title>__BRAND_TITLE__ · Dev Brain</title>
  <link rel="icon" href="icon.svg" type="image/svg+xml">
  <link rel="stylesheet" href="panel.css?v=__CSS_V__">
  __INLINE_TOKENS_STYLE__
</head>
<body>
  <main class="view">
    <header class="head">
      <div class="head-text">
        <div class="head-title-row">
          <h1>__BRAND_TITLE__</h1>
          <span id="ver-chip" class="chip accent mono">v1.0</span>
          <span class="chip ok"><i class="dot"></i>服务在线</span>
        </div>
        <p>双域项目隔离记忆 · 知识库与按需技能 · 上下文自动召回</p>
      </div>
      <div class="head-tools">
        <nav class="segs" id="nav-tabs" role="tablist" aria-label="开发大脑功能分区">
          <button type="button" data-tab="overview" aria-selected="true">总览</button>
          <button type="button" data-tab="memories" aria-selected="false">记忆与偏好</button>
          <button type="button" data-tab="notes" aria-selected="false">跨端待办 <span id="nav-notes-count" class="seg-count" hidden>0</span></button>
          <button type="button" data-tab="kb" aria-selected="false">知识库与技能</button>
          <button type="button" data-tab="registry" aria-selected="false">隔离与路由</button>
        </nav>
        <button class="subtle-btn" id="btn-reindex" type="button" title="从磁盘增量同步并重建 FTS5 知识库索引">重建索引</button>
        <button class="subtle-btn" id="btn-theme" type="button" title="切换浅色/深色主题">主题</button>
        __LOGOUT_BTN__
        <button class="icon-btn" id="btn-refresh" type="button" title="刷新当前数据" aria-label="刷新当前数据">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1.02 6.74 2.74L21 8"/>
            <path d="M21 3v5h-5"/>
          </svg>
        </button>
      </div>
    </header>

    <div class="progress" id="progress" role="progressbar" hidden></div>
    <div class="state" id="global-error" hidden></div>

    <section class="stats" id="summary-strip" aria-label="核心指标汇总"></section>

    <!-- 1. OVERVIEW -->
    <section id="sec-overview">
      <div class="panel">
        <div class="panel-head">
          <div class="panel-title-wrap">
            <h2>双环境双域项目记忆隔离分布 (personal | work)</h2>
            <span class="panel-sub">个人域与工作域严格物理隔离，默认按 domain + project_id 精确检索，杜绝串台</span>
          </div>
          <div class="pills" id="overview-domain-pills" role="group">
            <button type="button" data-odom="" aria-selected="true">全部域</button>
            <button type="button" data-odom="personal" aria-selected="false">个人域 Personal</button>
            <button type="button" data-odom="work" aria-selected="false">公司域 Work</button>
          </div>
        </div>
        <div class="table-wrap">
          <table class="mobile-cards mobile-cards-proj">
            <thead>
              <tr>
                <th>标准项目域 (project_id)</th>
                <th>隔离级别</th>
                <th class="num">活跃记忆</th>
                <th>容量占比 / 已归档</th>
                <th>最近写入</th>
                <th class="num">操作</th>
              </tr>
            </thead>
            <tbody id="proj-tbody"></tbody>
          </table>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <div class="panel-title-wrap">
            <h2>多设备调用与自动查找审计流</h2>
            <span class="panel-sub">按 API Key 与请求头自动记录来源设备、项目上下文及耗时</span>
          </div>
          <div class="tools">
            <select id="log-caller-sel" aria-label="筛选调用来源">
              <option value="">全部设备/来源</option>
            </select>
            <div class="pills" id="log-kind-pills" role="group">
              <button type="button" data-kind="" aria-selected="true">全部</button>
              <button type="button" data-kind="auto-recall" aria-selected="false">网关召回</button>
              <button type="button" data-kind="mcp" aria-selected="false">MCP 工具</button>
            </div>
          </div>
        </div>
        <div class="table-wrap">
          <table class="mobile-cards mobile-cards-logs">
            <thead>
              <tr>
                <th>时间</th>
                <th>设备 / 来源</th>
                <th>动作</th>
                <th>命中项目域</th>
                <th>状态</th>
                <th class="num">耗时</th>
                <th>详情</th>
              </tr>
            </thead>
            <tbody id="logs-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- 2. MEMORIES & USER PROFILES -->
    <section id="sec-memories" hidden>
      <div class="tools" style="margin-bottom:10px">
        <div class="pills" id="mem-mode-pills" role="group">
          <button type="button" data-mode="project" aria-selected="true">项目记忆</button>
          <button type="button" data-mode="profile" aria-selected="false">个人偏好 (user) <span id="sub-profile-count" class="seg-count">0</span></button>
        </div>
      </div>

      <div id="mem-view-project" class="panel">
        <div class="panel-head">
          <div class="tools">
            <div class="pills" id="mem-domain-pills" role="group">
              <button type="button" data-mdom="" aria-selected="true">全部域</button>
              <button type="button" data-mdom="personal" aria-selected="false">个人域</button>
              <button type="button" data-mdom="work" aria-selected="false">公司域</button>
            </div>
            <select id="mem-proj" aria-label="选择项目域"></select>
            <select id="mem-cat" aria-label="选择记忆分类">
              <option value="">全部分类</option>
              <option value="PROJECT_RULES">PROJECT_RULES</option>
              <option value="ARCHITECTURE">ARCHITECTURE</option>
              <option value="CONSTRAINTS">CONSTRAINTS</option>
              <option value="CONFIG_VALUES">CONFIG_VALUES</option>
              <option value="TROUBLESHOOTING">TROUBLESHOOTING</option>
              <option value="DECISION">DECISION</option>
              <option value="NAMING">NAMING</option>
            </select>
            <select id="mem-sort" aria-label="排序方式">
              <option value="importance">按权重优先</option>
              <option value="updated">按最近更新</option>
            </select>
            <div class="pills" id="mem-status-pills" role="group">
              <button type="button" data-status="active" aria-selected="true">活跃</button>
              <button type="button" data-status="archived" aria-selected="false">已归档</button>
              <button type="button" data-status="all" aria-selected="false">全部</button>
            </div>
          </div>
          <div class="tools">
            <label class="search">
              <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="m16 16 4 4"/></svg>
              <input id="mem-q" type="search" placeholder="检索中英文关键词..." autocomplete="off">
            </label>
            <span id="mem-count-hint" class="faint" style="font-size:11.5px"></span>
            <button type="button" class="primary" id="btn-toggle-new-mem">+ 写入记忆</button>
          </div>
        </div>

        <div id="new-mem-box" class="composer" hidden>
          <div class="tools">
            <select id="new-mem-proj"></select>
            <select id="new-mem-cat">
              <option value="PROJECT_RULES">PROJECT_RULES (项目红线/规范)</option>
              <option value="ARCHITECTURE">ARCHITECTURE (架构事实)</option>
              <option value="CONSTRAINTS">CONSTRAINTS (边界约束)</option>
              <option value="CONFIG_VALUES">CONFIG_VALUES (非敏感配置参数)</option>
              <option value="TROUBLESHOOTING">TROUBLESHOOTING (排障结论)</option>
              <option value="DECISION">DECISION (技术决策)</option>
            </select>
            <label class="muted" style="font-size:11.5px">权重 <input id="new-mem-imp" type="number" value="75" min="1" max="100" style="width:66px"></label>
            <input id="new-mem-tags" type="text" placeholder="标签（可选，逗号分隔）" style="min-width:170px;flex:1">
            <button type="button" class="primary" id="btn-save-mem">保存至项目域</button>
          </div>
          <textarea id="new-mem-content" placeholder="输入经真实读回验证的技术事实或规则（服务端自动拦截 Token/密钥写入）..."></textarea>
        </div>

        <div id="mem-list" class="mem-list"></div>
        <div id="mem-pager" class="pager-bar" hidden>
          <span id="mem-pager-info"></span>
          <button type="button" id="btn-mem-more">加载更多</button>
        </div>
      </div>

      <div id="mem-view-profile" class="panel" hidden>
        <div class="panel-head">
          <div class="panel-title-wrap">
            <h2>协作偏好与习惯 (<code class="mono" style="font-size:12px">user_memories</code>)</h2>
            <span class="panel-sub">按 personal / work 双域严格隔离维护沟通风格、验收标准与开发约定</span>
          </div>
          <div class="tools">
            <div class="pills" id="profile-domain-pills" role="group">
              <button type="button" data-pdom="all" aria-selected="true">全部域</button>
              <button type="button" data-pdom="personal" aria-selected="false">个人域</button>
              <button type="button" data-pdom="work" aria-selected="false">公司域</button>
            </div>
            <div class="pills" id="profile-status-pills" role="group">
              <button type="button" data-pstatus="active" aria-selected="true">生效中</button>
              <button type="button" data-pstatus="archived" aria-selected="false">已归档</button>
              <button type="button" data-pstatus="all" aria-selected="false">全部</button>
            </div>
            <button type="button" class="primary" id="btn-toggle-new-profile">+ 新增偏好</button>
          </div>
        </div>
        <div id="new-profile-box" class="composer" hidden>
          <div class="tools">
            <select id="new-profile-domain">
              <option value="personal">personal (个人域)</option>
              <option value="work">work (工作域)</option>
            </select>
            <input id="new-profile-cat" type="text" value="preference" placeholder="分类（如 preference / workflow）" style="width:200px">
            <button type="button" class="primary" id="btn-save-new-profile">保存偏好</button>
          </div>
          <textarea id="new-profile-content" placeholder="输入跨设备生效的协作偏好规则..."></textarea>
        </div>
        <div id="profile-list" class="mem-list"></div>
      </div>
    </section>

    <!-- 3. NOTES -->
    <section id="sec-notes" hidden>
      <div class="panel">
        <div class="panel-head">
          <div class="panel-title-wrap">
            <h2>跨设备待办与交接备忘 (Notes)</h2>
            <span class="panel-sub">未结项待办会在对应项目会话启动与网关自动召回时带出（建议及时完结陈旧条目）</span>
          </div>
          <div class="tools">
            <div class="pills" id="note-domain-pills" role="group">
              <button type="button" data-ndom="" aria-selected="true">全部域</button>
              <button type="button" data-ndom="personal" aria-selected="false">个人域</button>
              <button type="button" data-ndom="work" aria-selected="false">公司域</button>
            </div>
            <select id="note-proj-sel" aria-label="按项目筛选待办"></select>
            <div class="pills" id="note-status-pills" role="group">
              <button type="button" data-nstatus="open" aria-selected="true">未结项</button>
              <button type="button" data-nstatus="done" aria-selected="false">已完成</button>
              <button type="button" data-nstatus="dismissed" aria-selected="false">已忽略</button>
              <button type="button" data-nstatus="all" aria-selected="false">全部</button>
            </div>
            <button type="button" class="primary" id="btn-toggle-new-note">+ 新建待办</button>
          </div>
        </div>

        <div id="new-note-box" class="composer" hidden>
          <div class="tools">
            <select id="new-note-proj"></select>
            <input id="new-note-title" type="text" placeholder="简短标题（可选）" style="min-width:220px">
            <button type="button" class="primary" id="btn-save-note">创建待办</button>
          </div>
          <textarea id="new-note-content" placeholder="跨设备接力事项、让路提醒或后续排期..."></textarea>
        </div>

        <div class="table-wrap">
          <table class="mobile-cards mobile-cards-notes">
            <thead>
              <tr>
                <th style="width:64px">ID</th>
                <th style="width:160px">所属项目域</th>
                <th style="width:120px">状态</th>
                <th>待办内容</th>
                <th style="width:105px">更新时间</th>
                <th class="num" style="width:170px">操作</th>
              </tr>
            </thead>
            <tbody id="notes-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- 4. KB & SKILLS -->
    <section id="sec-kb" hidden>
      <div class="panel">
        <div class="kb-split">
          <aside class="kb-side">
            <div class="kb-side-head">
              <div class="pills" id="kb-scope-pills" style="justify-content:space-between">
                <button type="button" data-kscope="" aria-selected="true">全部</button>
                <button type="button" data-kscope="skills" aria-selected="false">技能</button>
                <button type="button" data-kscope="infrastructure" aria-selected="false">基建</button>
                <button type="button" data-kscope="rules" aria-selected="false">规则</button>
              </div>
              <label class="search">
                <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="m16 16 4 4"/></svg>
                <input id="kb-filter" type="search" placeholder="筛选技能名或文档路径..." autocomplete="off">
              </label>
            </div>
            <div id="kb-list" class="kb-items"></div>
          </aside>
          <div class="kb-main">
            <div class="kb-doc-head">
              <div class="panel-title-wrap">
                <code id="kb-doc-title" class="mono" style="font-weight:600;font-size:12.5px">选择左侧技能或文档</code>
                <span id="kb-doc-meta"></span>
              </div>
              <div class="tools">
                <button type="button" id="btn-kb-edit" style="height:24px;font-size:11px" hidden>编辑文档</button>
                <button type="button" id="btn-copy-path" style="height:24px;font-size:11px">复制路径</button>
              </div>
            </div>
            <pre id="kb-doc-body" class="kb-doc-pre">从左侧选择任意 L0 全局规则、L2 基础设施拓扑或 L3 云端运维技能查看完整内容。</pre>
            <div id="kb-editor-box" class="kb-editor-box" hidden>
              <div class="tools">
                <input id="kb-edit-reason" type="text" placeholder="本次修订说明（必填/自动留痕到 kb_revisions）" style="flex:1">
                <button type="button" class="primary" id="btn-kb-save">保存并重建索引</button>
                <button type="button" id="btn-kb-cancel">取消</button>
              </div>
              <textarea id="kb-edit-textarea" spellcheck="false"></textarea>
            </div>
          </div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <div class="panel-title-wrap">
            <h2>云端中枢在线热更新修订流 (kb_revisions)</h2>
            <span class="panel-sub">支持预览每次修改的 Diff 对比并一键无损回滚；高分记忆可直接晋升固化至此</span>
          </div>
          <button type="button" id="btn-toggle-candidates">记忆晋升工作台</button>
        </div>
        <div id="cand-box" class="composer" hidden>
          <div class="tools">
            <input id="prom-ids" type="text" placeholder="记忆 ID（如 5602,5603）" style="width:160px">
            <input id="prom-target" type="text" placeholder="目标路径（如 docs/infrastructure/getting-started.md）" style="flex:1;min-width:240px">
            <input id="prom-heading" type="text" value="## Live Project Memory Updates" placeholder="目标标题" style="width:220px">
            <label class="muted" style="font-size:11.5px;display:inline-flex;align-items:center;gap:4px"><input id="prom-archive" type="checkbox" checked>晋升后自动归档原记忆</label>
            <button type="button" class="primary" id="btn-do-promote">执行晋升</button>
          </div>
          <input id="prom-summary" type="text" placeholder="可选：填入精炼汇总文本（留空则直接条目化追加选中记忆正文）">
          <div class="table-wrap" style="max-height:240px;overflow-y:auto">
            <table class="mobile-cards mobile-cards-cands">
              <thead><tr><th>ID</th><th>项目域</th><th>高权重记忆摘要</th><th>推荐目标文档</th><th class="num">快捷填入</th></tr></thead>
              <tbody id="cand-tbody"></tbody>
            </table>
          </div>
        </div>
        <div class="table-wrap">
          <table class="mobile-cards mobile-cards-revs">
            <thead>
              <tr>
                <th>版本号</th>
                <th>文档相对路径</th>
                <th>来源端</th>
                <th>修订原因</th>
                <th>修订时间</th>
                <th class="num">Diff 与回滚保护</th>
              </tr>
            </thead>
            <tbody id="rev-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- 5. REGISTRY & ISOLATION -->
    <section id="sec-registry" hidden>
      <div class="panel">
        <div class="panel-head">
          <div class="panel-title-wrap">
            <h2>实时工作目录双域路由与隔离沙盒测试</h2>
            <span class="panel-sub">模拟任意设备的 ctx.cwd，验证网关 Hook 精确路由到 personal / work 项目域或触发高敏路径硬熔断</span>
          </div>
        </div>
        <div class="preset-row" id="cwd-presets">
          <span class="faint" style="font-size:11px">一键代入示例：</span>
          <button type="button" class="preset-btn mono" data-preset="/Users/dev/projects/web-app">/Users/dev/projects/web-app</button>
          <button type="button" class="preset-btn mono" data-preset="/home/dev/code/api-service">/home/dev/code/api-service</button>
          <button type="button" class="preset-btn mono" data-preset="/Users/dev/Workspace/company-app">/Users/dev/Workspace/company-app</button>
          <button type="button" class="preset-btn mono" data-preset="/Users/dev/.secure/secrets">/Users/dev/.secure/secrets</button>
          <button type="button" class="preset-btn mono" data-preset="/tmp/scratch-demo">/tmp/scratch-demo</button>
        </div>
        <div class="sandbox-box">
          <div class="sandbox-input-row">
            <input id="test-cwd" type="text" class="mono" placeholder="输入工作目录绝对路径..." autocomplete="off">
            <button type="button" class="primary" id="btn-test-cwd">测试路由解析</button>
          </div>
          <div id="test-cwd-res" class="sandbox-result muted">点击上方示例路径或输入任意目录测试双域路由与隔离熔断结果。</div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <div class="panel-title-wrap">
            <h2>近期网关未登记目录线索</h2>
            <span class="panel-sub">仅展示非涉密普通目录的跳过记录（桌面与工作区路径自动脱敏），方便一键补齐新项目注册</span>
          </div>
        </div>
        <div id="unreg-cwds-box" style="padding:10px 14px"></div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <div class="panel-title-wrap">
            <h2>高敏目录熔断黑名单与权威项目注册表 (Schema v2)</h2>
            <span class="panel-sub">支持 domain（personal/work）、patterns（工作目录）与 doc_patterns（仅 personal 文档叠合），持久化于 project_registry.json</span>
          </div>
          <button type="button" class="primary" id="btn-save-registry">保存配置并立即生效</button>
        </div>
        <div class="reg-grid">
          <div>
            <div class="muted" style="font-size:11.5px;margin-bottom:6px;font-weight:600">高敏路径熔断黑名单 (local-isolated Denylist，每行一条)</div>
            <textarea id="iso-patterns" rows="18" spellcheck="false"></textarea>
          </div>
          <div>
            <div class="muted" style="font-size:11.5px;margin-bottom:6px;font-weight:600">标准项目域映射规则 JSON (projects)</div>
            <textarea id="proj-reg-json" rows="18" spellcheck="false"></textarea>
          </div>
        </div>
      </div>
    </section>

    <footer class="foot">
      <span>__FOOTER_NOTE__</span>
      <span id="foot-updated">正在读取...</span>
    </footer>
  </main>

  <div id="toast" class="toast" hidden></div>
  <script src="bridge.js?v=__BRIDGE_V__"></script>
  <script src="panel.js?v=__JS_V__"></script>
</body>
</html>
"""

_PANEL_CSS_V = hashlib.sha256(PANEL_CSS.encode("utf-8")).hexdigest()[:10]
_PANEL_JS_V = hashlib.sha256(PANEL_JS.encode("utf-8")).hexdigest()[:10]
_BRIDGE_JS_V = hashlib.sha256(BRIDGE_SHIM_TEMPLATE.encode("utf-8")).hexdigest()[:10]

_SAFE_TOKEN_KEY = re.compile(r"^[a-zA-Z0-9-]{1,40}$")
_SAFE_TOKEN_VAL = re.compile(r"^[^;{}<>\"'\\]{1,160}$")


def parse_theme_tokens_param(raw_b64: str) -> dict[str, str]:
    if not raw_b64:
        return {}
    try:
        padded = raw_b64 + "=" * (-len(raw_b64) % 4)
        decoded = base64.b64decode(padded.encode("ascii")).decode("utf-8", errors="ignore")
        obj = json.loads(decoded)
        if not isinstance(obj, dict):
            return {}
        out: dict[str, str] = {}
        for k, v in obj.items():
            ks = str(k).strip()
            vs = str(v).strip()
            if _SAFE_TOKEN_KEY.match(ks) and _SAFE_TOKEN_VAL.match(vs):
                out[ks] = vs
        return out
    except Exception:
        return {}


def render_panel_html(
    token: str,
    theme: str = "light",
    raw_tokens_b64: str = "",
    show_logout: bool = False,
    shared_project_id: str = "shared",
    work_shared_project_id: str = "work/shared",
    shared_aliases: list[str] | tuple[str, ...] = ("shared", "shared-infra", "default"),
    work_shared_aliases: list[str] | tuple[str, ...] = ("work/shared", "work/global", "work-shared"),
    brand_title: str = "开发大脑",
    footer_note: str = "",
) -> bytes:
    clean_theme = "dark" if theme == "dark" else "light"
    tokens = parse_theme_tokens_param(raw_tokens_b64)
    inline_style = ""
    if tokens:
        decls = ";".join(f"--db-{k}:{v}" for k, v in tokens.items())
        inline_style = f"<style>:root{{{decls}}}</style>"
    logout_html = (
        '<form method="post" action="/panel/logout" style="display:inline">'
        '<button class="subtle-btn" type="submit">退出登录</button></form>'
        if show_logout
        else ""
    )
    clean_shared = (shared_project_id or "shared").strip() or "shared"
    clean_work_shared = (work_shared_project_id or "work/shared").strip() or "work/shared"
    clean_brand = (brand_title or "开发大脑").strip() or "开发大脑"
    clean_footer = (
        footer_note.strip()
        if footer_note and footer_note.strip()
        else f"{clean_brand} · Dev Brain — 双环境双域强隔离架构 (personal [global / {clean_shared} / project] · work [work/*] · secret-denylist)"
    )
    ui_cfg_json = json.dumps(
        {
            "sharedId": clean_shared,
            "workSharedId": clean_work_shared,
            "sharedAliases": sorted({clean_shared, *(str(a).strip() for a in shared_aliases if str(a).strip())}),
            "workSharedAliases": sorted({clean_work_shared, *(str(a).strip() for a in work_shared_aliases if str(a).strip())}),
        },
        ensure_ascii=False,
    )
    doc = (
        PANEL_TEMPLATE.replace("__THEME__", clean_theme)
        .replace("__TOKEN__", html.escape(token, quote=True))
        .replace("__CFG_JSON__", html.escape(ui_cfg_json, quote=True))
        .replace("__BRAND_TITLE__", html.escape(clean_brand))
        .replace("__FOOTER_NOTE__", html.escape(clean_footer))
        .replace("__INLINE_TOKENS_STYLE__", inline_style)
        .replace("__LOGOUT_BTN__", logout_html)
        .replace("__CSS_V__", _PANEL_CSS_V)
        .replace("__JS_V__", _PANEL_JS_V)
        .replace("__BRIDGE_V__", _BRIDGE_JS_V)
    )
    return doc.encode("utf-8")


LOGIN_TEMPLATE = """<!doctype html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>开发大脑 · Dev Brain 登录</title>
  <link rel="icon" href="/icon.svg" type="image/svg+xml">
  <link rel="stylesheet" href="/panel.css?v=__CSS_V__">
  <style>
    body { min-height: 100vh; display: grid; place-items: center; padding: 24px; }
    .login-card {
      width: 100%; max-width: 390px; padding: 24px;
      border-radius: 12px; border: 1px solid var(--db-line);
      background: var(--db-card);
      box-shadow: 0 8px 24px color-mix(in srgb, var(--db-fg) 8%, transparent);
      display: flex; flex-direction: column; gap: 14px;
    }
    .login-head { display: flex; align-items: center; gap: 10px; }
    .login-head h1 { font-size: 18px; }
    .login-desc { color: var(--db-muted); font-size: 12.5px; line-height: 1.5; }
    .login-err {
      padding: 8px 10px; border-radius: 6px; font-size: 12px;
      color: var(--db-red);
      background: color-mix(in srgb, var(--db-red) 10%, var(--db-card));
      border: 1px solid color-mix(in srgb, var(--db-red) 35%, var(--db-line));
    }
    .login-form { display: flex; flex-direction: column; gap: 10px; }
    .login-form input { width: 100%; height: 34px; }
    .login-form button { width: 100%; height: 34px; }
  </style>
</head>
<body>
  <section class="login-card">
    <div class="login-head">
      <img src="/icon.svg" width="22" height="22" alt="Dev Brain">
      <h1>开发大脑 · Dev Brain</h1>
    </div>
    <p class="login-desc">当前控制台运行在 Token 鉴权模式（<code>DEV_BRAIN_PANEL_MODE=token</code>），请输入服务配置的 API Key 登录。</p>
    __ERROR_BLOCK__
    <form class="login-form" method="post" action="/panel/login">
      <input type="password" name="key" placeholder="输入 DEV_BRAIN_API_KEYS 中的 API Key..." autocomplete="current-password" required autofocus>
      <button type="submit" class="primary">登录控制台</button>
    </form>
  </section>
  <script src="/bridge.js?v=__BRIDGE_V__"></script>
</body>
</html>
"""


def render_panel_login_html(error: str = "") -> bytes:
    err_block = f'<div class="login-err">{html.escape(error)}</div>' if error.strip() else ""
    return (
        LOGIN_TEMPLATE.replace("__ERROR_BLOCK__", err_block)
        .replace("__CSS_V__", _PANEL_CSS_V)
        .replace("__BRIDGE_V__", _BRIDGE_JS_V)
        .encode("utf-8")
    )


# Backwards-compatible constant for simple imports
PANEL_HTML = render_panel_html("local-dev").decode("utf-8")
