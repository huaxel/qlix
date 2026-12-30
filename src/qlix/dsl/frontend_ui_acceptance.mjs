/** Browser acceptance using an already authorized CUA tab; no Engine, auth, or hidden APIs. */
import {createHash} from "node:crypto";

function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value !== null && typeof value === "object")
    return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  return JSON.stringify(value);
}

export function manifestDigest(value) {
  return createHash("sha256").update(canonical(value), "utf8").digest("hex");
}

export function buttonEnabled(state) {
  if (state.disabled === true || state.aria === "true") return false;
  if (state.aria !== null && state.aria !== "false") throw new Error("unknown_button_state");
  // This client-managed action-button uses style instead of HTML disabled/ARIA.
  if (state.opacity === "0.4" && state.cursor !== "pointer") return false;
  if (state.opacity === "1" && state.cursor === "pointer") return true;
  throw new Error("unknown_button_state");
}

export function opaqueHex(css) {
  const match = /^rgba?\(\s*(\d+),\s*(\d+),\s*(\d+)(?:,\s*(1(?:\.0+)?))?\s*\)$/.exec(css);
  if (!match || match.slice(1, 4).some(n => Number(n) > 255)) throw new Error("unsupported_color");
  return "#" + match.slice(1, 4).map(n => Number(n).toString(16).padStart(2, "0")).join("").toUpperCase();
}

// Serialized into the page. Read the title text node rather than the header's inherited style.
export function readOpaqueColor(el, part) {
  if (part === "kpi_title" && (!el.getClientRects().length || !el.textContent.trim())) return null;
  for (let node = el; node; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (style.opacity !== "1" || style.filter !== "none" || style.visibility !== "visible") return null;
  }
  const style = getComputedStyle(el);
  return part === "button_background" ? style.backgroundColor : style.color;
}

const tableSurface = ':is(table, [role="table"], [role="grid"])';
// One visualization may have a grid wrapping separate Qlik header and body tables.
export const topLevelTableSelector = `:scope ${tableSurface}:not(:scope ${tableSurface} *)`;

// Native straight-table headers add accessibility instructions to their names.
// Compare the visible label inside the table, not the full accessible name.
export function countVisibleMatchingHeaders(el, expected) {
  let matches = 0;
  const normalize = text => text.replace(/\s+/gu, " ").trim();
  for (const header of el.querySelectorAll('thead th:not([scope="row"], [role]), th[scope="col"]:not([role]), [role="columnheader"]')) {
    if (typeof header.innerText !== "string" || normalize(header.innerText) !== normalize(expected) ||
        ![...header.getClientRects()].some(rect => rect.width > 0 && rect.height > 0)) continue;
    let visible = true;
    for (let node = header; node; node = node.parentElement) {
      const style = getComputedStyle(node);
      if (node.getAttribute("aria-hidden") === "true" || style.visibility !== "visible" ||
          style.display === "none" || Number(style.opacity) === 0) {
        visible = false;
        break;
      }
    }
    if (visible) matches++;
  }
  return matches;
}

// This function is serialized into the page by locator.evaluate; keep it self-contained.
export function countVisibleMatchingRows(el, expected) {
  let matches = 0;
  const visible = cell => {
    if (!cell.getClientRects().length) return false;
    for (let node = cell; node; node = node.parentElement) {
      const style = getComputedStyle(node);
      if (style.visibility !== "visible" || style.display === "none" || Number(style.opacity) === 0) return false;
    }
    return true;
  };
  for (const candidate of el.querySelectorAll('tr, [role="row"]')) {
    if (candidate.closest("thead")) continue;
    const cells = [...candidate.querySelectorAll(
      'td:not([role="columnheader"]), th[scope="row"]:not([role="columnheader"]), [role="cell"], [role="gridcell"], [role="rowheader"]'
    )].filter(cell => cell.closest('tr, [role="row"]') === candidate);
    // The native grid adds one empty trailing td without a data-value class.
    // The blank category has a dimension-value class and must still be matched.
    const last = cells.at(-1);
    if (last && !last.textContent.trim() &&
        last.matches('td.qv-st-data-cell:last-child:not(.qv-st-data-cell-dimension-value, .qv-st-data-cell-numeric)') &&
        cells.at(-2)?.matches('td.qv-st-data-cell-numeric')) cells.pop();
    if (cells.length !== expected.length || cells.some(cell => !visible(cell))) continue;
    if (cells.every((cell, index) => cell.textContent.trim() === expected[index])) matches++;
  }
  return matches;
}

// Both rows must be uniquely visible and physically ordered, not merely in DOM order.
export function visibleRowPrecedes(el, expected) {
  const matches = [[], []];
  for (const row of el.querySelectorAll('tr, [role="row"]')) {
    if (row.closest("thead")) continue;
    const cells = [...row.querySelectorAll(
      'td:not([role="columnheader"]), th[scope="row"]:not([role="columnheader"]), [role="cell"], [role="gridcell"], [role="rowheader"]'
    )].filter(cell => cell.closest('tr, [role="row"]') === row);
    // Keep the same native spacer rule as countVisibleMatchingRows; both run in page scope.
    const last = cells.at(-1);
    if (last && !last.textContent.trim() &&
        last.matches('td.qv-st-data-cell:last-child:not(.qv-st-data-cell-dimension-value, .qv-st-data-cell-numeric)') &&
        cells.at(-2)?.matches('td.qv-st-data-cell-numeric')) cells.pop();
    if (cells.some(cell => {
      if (!cell.getClientRects().length) return true;
      for (let node = cell; node; node = node.parentElement) {
        const style = getComputedStyle(node);
        if (style.visibility !== "visible" || style.display === "none" || Number(style.opacity) === 0) return true;
      }
      return false;
    })) continue;
    for (let i = 0; i < 2; i++) {
      if (cells.length === expected[i].length && cells.every((cell, j) => cell.textContent.trim() === expected[i][j]))
        matches[i].push(row);
    }
  }
  if (matches.some(rows => rows.length !== 1)) return false;
  const fullyVisible = row => {
    const rect = row.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0 || rect.top < 0 || rect.left < 0 ||
        rect.bottom > window.innerHeight || rect.right > window.innerWidth) return false;
    for (let node = row.parentElement; node; node = node.parentElement) {
      const style = getComputedStyle(node), bounds = node.getBoundingClientRect();
      if (/^(auto|scroll|hidden|clip)$/.test(style.overflowY) &&
          (rect.top < bounds.top || rect.bottom > bounds.bottom)) return false;
      if (/^(auto|scroll|hidden|clip)$/.test(style.overflowX) &&
          (rect.left < bounds.left || rect.right > bounds.right)) return false;
    }
    return true;
  };
  if (!matches.every(rows => fullyVisible(rows[0]))) return false;
  const first = matches[0][0].getBoundingClientRect();
  const second = matches[1][0].getBoundingClientRect();
  return first.height > 0 && second.height > 0 && first.bottom <= second.top;
}

function requireThat(value) {
  if (!value) throw new Error("invalid_ui_manifest");
}

function validTableCells(cells) {
  return Array.isArray(cells) && cells.length > 0 && cells.length <= 40 && cells.some(Boolean) &&
    cells.every(cell => typeof cell === "string" && cell.length <= 200 && cell === cell.trim());
}

function keys(value, expected) {
  requireThat(value && typeof value === "object" && !Array.isArray(value));
  requireThat(Object.keys(value).sort().join(",") === expected.sort().join(","));
}

// This checks a visible matching CSS URL only; it does not prove image pixels loaded.
export function visibleBackgroundUrl(el, expected) {
  const nodes = [el, ...el.querySelectorAll("*")];
  if (nodes.length > 5000) return false;
  return nodes.some(node => {
    if (!node.getClientRects().length) return false;
    for (let current = node; current; current = current.parentElement) {
      const style = getComputedStyle(current);
      if (style.display === "none" || style.visibility !== "visible" || Number(style.opacity) === 0) return false;
    }
    const css = getComputedStyle(node).backgroundImage;
    const match = /^url\(["']?([^"')]+)["']?\)$/.exec(css);
    if (!match) return false;
    try { return new URL(match[1], expected).href === expected; } catch { return false; }
  });
}

// Serialized into the page; search only the native sheet title, never chart content.
export function visibleSheetLogoUrl(header, expected) {
  const nodes = [header, ...header.querySelectorAll("*")];
  if (nodes.length > 500) return false;
  const isExpected = url => {
    if (!url) return false;
    try { return new URL(url, document.baseURI).href === expected; } catch { return false; }
  };
  let matches = 0;
  for (const node of nodes) {
    const style = getComputedStyle(node);
    const background = /^url\(["']?([^"')]+)["']?\)$/.exec(style.backgroundImage);
    const image = node.localName === "img" && node.complete && node.naturalWidth > 0
      ? node.currentSrc : null;
    if (![image, background?.[1]].some(isExpected)) continue;
    if (![...node.getClientRects()].some(rect => rect.width > 0 && rect.height > 0)) continue;
    let visible = true;
    for (let ancestor = node; ancestor; ancestor = ancestor.parentElement) {
      const css = getComputedStyle(ancestor);
      if (css.display === "none" || css.visibility !== "visible" || Number(css.opacity) === 0) {
        visible = false;
        break;
      }
    }
    if (visible && ++matches > 1) return false;
  }
  return matches === 1;
}

// One bounded decode in the existing page; proves decodability, not painted pixels.
export async function decodeImageUrl(_el, expected) {
  const image = new Image();
  let timer;
  try {
    image.src = expected;
    const decoded = await Promise.race([
      image.decode().then(() => true, () => false),
      new Promise(resolve => { timer = setTimeout(() => resolve(false), 10000); }),
    ]);
    return decoded && image.naturalWidth > 0 && image.naturalHeight > 0;
  } catch { return false; }
  finally { clearTimeout(timer); }
}

// Serialized into the page; return no CSS when the button or an ancestor is invisible.
export function visibleButtonBackground(el) {
  if (!el.getClientRects().length) return null;
  for (let node = el; node; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (style.display === "none" || style.visibility !== "visible" || Number(style.opacity) === 0) return null;
  }
  return getComputedStyle(el).backgroundImage;
}

export function validateManifest(m) {
  const packageKeys = ["packageHash", "deliveryPlanHash", "baselineHash"];
  const isPackage = packageKeys.some(key => Object.hasOwn(m, key));
  const hasSheetObjects = Object.hasOwn(m, "sheetObjects");
  keys(m, ["schemaVersion", "baseUrl", "appId", "logicalApp", "specHash", "suiteHash", "startSheet", "steps", "cleanup", ...(hasSheetObjects ? ["sheetObjects"] : []), ...(isPackage ? packageKeys : [])]);
  if (isPackage) requireThat(packageKeys.every(key => typeof m[key] === "string" && /^[0-9a-f]{64}$/.test(m[key])));
  requireThat(m.schemaVersion === 1 && typeof m.appId === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(m.appId));
  requireThat(/^[A-Za-z_][A-Za-z0-9_-]*$/.test(m.logicalApp));
  requireThat([m.specHash, m.suiteHash].every(h => typeof h === "string" && /^[0-9a-f]{64}$/.test(h)));
  requireThat(typeof m.baseUrl === "string");
  const base = new URL(m.baseUrl);
  requireThat(base.protocol === "https:" && !base.username && !base.password && !base.search && !base.hash);
  requireThat(!/[\s\\%\p{Cc}\p{Cf}]/u.test(m.baseUrl) && !m.baseUrl.endsWith("/") && !/^https:\/\/[^/]*@/i.test(m.baseUrl));
  requireThat(!m.baseUrl.split("/").some(part => part === "." || part === ".."));
  const engineId = id => typeof id === "string" && /^(?!__)[A-Za-z0-9_][A-Za-z0-9_-]{2,511}$/.test(id);
  const sheetMap = hasSheetObjects ? m.sheetObjects : null;
  if (hasSheetObjects) {
    requireThat(sheetMap !== null && typeof sheetMap === "object" && !Array.isArray(sheetMap));
    for (const [sheetId, ids] of Object.entries(sheetMap)) {
      requireThat(engineId(sheetId) && Array.isArray(ids) && ids.length <= 10000 && new Set(ids).size === ids.length);
      requireThat(ids.every(engineId));
    }
  }
  const sheet = id => engineId(id) && (hasSheetObjects
    ? Object.hasOwn(sheetMap, id)
    : id.startsWith(`${m.logicalApp}__sheet__`));
  const object = (id, parent) => engineId(id) && (hasSheetObjects
    ? Array.isArray(sheetMap[parent]) && sheetMap[parent].includes(id)
    : id.startsWith(`${parent}__obj__`));
  const button = (b, parent) => {
    keys(b, ["id", "label", "enabled"]);
    requireThat(object(b.id, parent) && typeof b.label === "string" && b.label.trim() && typeof b.enabled === "boolean");
  };
  const tabSelection = (t, parent) => {
    keys(t, ["id", "label", "activeId", "inactiveIds"]);
    requireThat(object(t.id, parent) && object(t.activeId, parent) && t.id !== t.activeId);
    requireThat(typeof t.label === "string" && t.label.trim().length > 0 && t.label.length <= 120);
    requireThat(Array.isArray(t.inactiveIds) && t.inactiveIds.length <= 11);
    requireThat(new Set(t.inactiveIds).size === t.inactiveIds.length);
    requireThat(t.inactiveIds.every(id => object(id, parent) && id !== t.id && id !== t.activeId));
  };
  requireThat(sheet(m.startSheet));
  const names = new Set();
  for (const [steps, maximum] of [[m.steps, 100], [m.cleanup, 20]]) {
    requireThat(Array.isArray(steps) && steps.length > 0 && steps.length <= maximum);
    let current = m.startSheet;
    for (const s of steps) {
      keys(s, ["name", "sheet", "expectSheet", "readyObject", "reload", "click", "buttons", "values", "colors", "texts", "selectTab", "expectTab", "hiddenTabs", ...(Object.hasOwn(s, "clickKpiLink") ? ["clickKpiLink"] : []), ...(Object.hasOwn(s, "objectVisibility") ? ["objectVisibility"] : []), ...(Object.hasOwn(s, "tableHeaders") ? ["tableHeaders"] : []), ...(Object.hasOwn(s, "tableRows") ? ["tableRows"] : []), ...(Object.hasOwn(s, "buttonImages") ? ["buttonImages"] : []), ...(Object.hasOwn(s, "textImages") ? ["textImages"] : []), ...(Object.hasOwn(s, "sheetLogo") ? ["sheetLogo"] : []), ...(Object.hasOwn(s, "tabRows") ? ["tabRows"] : [])]);
      requireThat(typeof s.name === "string" && /^[A-Za-z_][A-Za-z0-9_-]*$/.test(s.name) && !names.has(s.name));
      names.add(s.name);
      requireThat(sheet(s.sheet) && sheet(s.expectSheet) && s.sheet === current && typeof s.reload === "boolean");
      requireThat(object(s.readyObject, s.expectSheet));
      requireThat([s.buttons, s.values, s.colors, s.texts].every(a => Array.isArray(a) && a.length <= 20));
      if (Object.hasOwn(s, "objectVisibility"))
        requireThat(Array.isArray(s.objectVisibility) && s.objectVisibility.length > 0 && s.objectVisibility.length <= 20);
      requireThat([s.buttons, s.values].every(a => new Set(a.map(item => item.id)).size === a.length));
      requireThat(new Set(s.colors.map(item => `${item.id}\u0000${item.part}`)).size === s.colors.length);
      const objectVisibility = s.objectVisibility ?? [];
      requireThat(new Set(objectVisibility.map(item => item.id)).size === objectVisibility.length);
      for (const item of objectVisibility) {
        keys(item, ["id", "visible"]);
        requireThat(object(item.id, s.expectSheet) && typeof item.visible === "boolean");
      }
      requireThat(Number(s.click !== null) + Number(s.clickKpiLink !== undefined) + Number(s.reload) + Number(s.selectTab !== null) <= 1);
      if (Object.hasOwn(s, "clickKpiLink")) {
        keys(s.clickKpiLink, ["id", "targetSheet", "openInNewTab"]);
        requireThat(object(s.clickKpiLink.id, s.sheet) && sheet(s.clickKpiLink.targetSheet) &&
          s.clickKpiLink.targetSheet === s.expectSheet &&
          s.clickKpiLink.openInNewTab === false && s.expectSheet !== s.sheet);
      }
      if (s.selectTab !== null) {
        tabSelection(s.selectTab, s.sheet);
        requireThat(s.sheet === s.expectSheet && JSON.stringify(s.selectTab) === JSON.stringify(s.expectTab));
      }
      if (s.expectTab !== null) tabSelection(s.expectTab, s.expectSheet);
      requireThat(Array.isArray(s.hiddenTabs) && s.hiddenTabs.length <= 12);
      requireThat(new Set(s.hiddenTabs.map(item => `${item.id}\u0000${item.activeId}`)).size === s.hiddenTabs.length);
      for (const hidden of s.hiddenTabs) {
        tabSelection(hidden, s.expectSheet);
        requireThat(s.expectTab === null || hidden.id !== s.expectTab.id || hidden.activeId !== s.expectTab.activeId);
      }
      if (Object.hasOwn(s, "tabRows")) {
        requireThat(Array.isArray(s.tabRows) && s.tabRows.length > 0 && s.tabRows.length <= 20);
        requireThat(new Set(s.tabRows.map(item => item.id)).size === s.tabRows.length);
        for (const item of s.tabRows) {
          keys(item, ["id", "visible"]);
          requireThat(object(item.id, s.expectSheet) && typeof item.visible === "boolean");
          requireThat(s.expectTab === null || item.id !== s.expectTab.id || item.visible);
        }
      }
      if (s.click !== null) {
        button(s.click, s.sheet);
        requireThat(!s.reload && (s.click.enabled || s.values.length > 0));
        requireThat(s.click.enabled || s.sheet === s.expectSheet);
      }
      for (const b of s.buttons) button(b, s.expectSheet);
      if (Object.hasOwn(s, "buttonImages")) {
        requireThat(Array.isArray(s.buttonImages) && s.buttonImages.length > 0 && s.buttonImages.length <= 20);
        requireThat(new Set(s.buttonImages.map(item => item.id)).size === s.buttonImages.length);
        for (const item of s.buttonImages) {
          keys(item, ["id", "label", "url", ...(Object.hasOwn(item, "decoded") ? ["decoded"] : [])]);
          if (Object.hasOwn(item, "decoded")) requireThat(item.decoded === true && item.url !== null);
          requireThat(object(item.id, s.expectSheet) && typeof item.label === "string" && item.label.trim());
          requireThat(item.url === null || (typeof item.url === "string" && item.url.length <= 500 &&
            /^\/content\/[A-Za-z0-9_-]+\/[A-Za-z0-9_.-]+$/.test(item.url) &&
            ![".", ".."].includes(item.url.split("/").at(-1))));
        }
      }
      if (Object.hasOwn(s, "textImages")) {
        requireThat(Array.isArray(s.textImages) && s.textImages.length > 0 && s.textImages.length <= 20);
        requireThat(new Set(s.textImages.map(item => item.id)).size === s.textImages.length);
        for (const item of s.textImages) {
          keys(item, ["id", "url", ...(Object.hasOwn(item, "decoded") ? ["decoded"] : [])]);
          if (Object.hasOwn(item, "decoded")) requireThat(item.decoded === true);
          requireThat(object(item.id, s.expectSheet) && typeof item.url === "string" && item.url.length <= 500 &&
            /^\/content\/[A-Za-z0-9_-]+\/[A-Za-z0-9_.-]+$/.test(item.url) &&
            ![".", ".."].includes(item.url.split("/").at(-1)));
        }
      }
      if (Object.hasOwn(s, "sheetLogo")) {
        requireThat(isPackage && typeof s.sheetLogo === "string" && s.sheetLogo.length <= 500 &&
          /^\/content\/[A-Za-z0-9_-]+\/[A-Za-z0-9_.-]+$/.test(s.sheetLogo) &&
          !/[\r\n]/.test(s.sheetLogo) && ![".", ".."].includes(s.sheetLogo.split("/").at(-1)));
      }
      for (const v of s.values) {
        keys(v, ["id", "text", ...(Object.hasOwn(v, "changed") ? ["changed"] : [])]);
        requireThat(object(v.id, s.expectSheet) && typeof v.text === "string" && v.text.length > 0 && v.text.length <= 200);
        if (Object.hasOwn(v, "changed")) requireThat(v.changed === true && s.click !== null &&
          s.click.enabled && s.sheet === s.expectSheet);
        requireThat(v.text === v.text.trim());
      }
      for (const v of s.texts) {
        keys(v, ["id", "text"]);
        requireThat(object(v.id, s.expectSheet) && typeof v.text === "string" && v.text.length > 0 && v.text.length <= 200);
      }
      // Whitespace-only text is always present after normalization and proves no content.
      for (const t of s.texts) requireThat(/\S/u.test(t.text));
      if (Object.hasOwn(s, "tableHeaders")) {
        requireThat(Array.isArray(s.tableHeaders) && s.tableHeaders.length > 0 && s.tableHeaders.length <= 20);
        requireThat(new Set(s.tableHeaders.map(h => `${h.id}\u0000${h.text}`)).size === s.tableHeaders.length);
        for (const h of s.tableHeaders) {
          keys(h, ["id", "text", "visible"]);
          requireThat(object(h.id, s.expectSheet) && typeof h.text === "string" && h.text.length > 0 && h.text.length <= 200 && h.text === h.text.trim() && typeof h.visible === "boolean");
        }
        requireThat(s.tableHeaders.every(h => s.tableHeaders.some(anchor => anchor.id === h.id && anchor.visible)));
      }
      if (Object.hasOwn(s, "tableRows")) {
        requireThat(Array.isArray(s.tableRows) && s.tableRows.length > 0 && s.tableRows.length <= 20);
        requireThat(new Set(s.tableRows.map(row => JSON.stringify([row.id, row.cells]))).size === s.tableRows.length);
        for (const row of s.tableRows) {
          keys(row, ["id", "cells", "visible", ...(Object.hasOwn(row, "beforeCells") ? ["beforeCells"] : [])]);
          requireThat(object(row.id, s.expectSheet) && validTableCells(row.cells) && typeof row.visible === "boolean");
          if (Object.hasOwn(row, "beforeCells")) {
            requireThat(row.visible && validTableCells(row.beforeCells) &&
              JSON.stringify(row.cells) !== JSON.stringify(row.beforeCells));
          }
        }
        // A hidden row proves nothing on an unrendered table, so it needs an anchor that can
        // only pass on a rendered sheet. Keep this set identical to the compiler's
        // UiStep.meaningful_step check, or the manifest fails here after compiling.
        if (s.tableRows.some(row => !row.visible) && !
          (s.buttons.length || s.colors.length || s.values.length || s.texts.length ||
            s.sheetLogo || (s.tableHeaders ?? []).some(item => item.visible) ||
            s.tableRows.some(item => item.visible) || (s.tabRows ?? []).some(item => item.visible) ||
            (s.objectVisibility ?? []).some(item => item.visible)))
          throw new Error("hidden_table_row_without_anchor");
      }
      for (const c of s.colors) {
        keys(c, ["id", "part", "color", "label"]);
        requireThat(object(c.id, s.expectSheet) && ["kpi_value", "kpi_title", "button_background"].includes(c.part) && typeof c.color === "string" && c.color.length === 7 && /^#[0-9A-F]{6}$/.test(c.color));
        requireThat(c.part === "button_background" ? typeof c.label === "string" && c.label.trim() : c.label === null);
      }
      current = s.expectSheet;
    }
  }
  return m;
}

/** Never retries clicks. Every action is followed by an accessibility observation. */
export async function runUiAcceptance(tab, manifest, { timeoutMs = 10000, disabledObservationMs = 1200, absenceObservationMs = 300, onCheckpoint } = {}) {
  const m = validateManifest(manifest);
  requireThat(Number.isInteger(timeoutMs) && timeoutMs >= 100 && timeoutMs <= 30000);
  requireThat(Number.isInteger(disabledObservationMs) && disabledObservationMs >= 100 && disabledObservationMs <= 5000);
  requireThat(Number.isInteger(absenceObservationMs) && absenceObservationMs >= 100 && absenceObservationMs <= 5000);
  const report = {schemaVersion: 2, baseUrl: m.baseUrl, appId: m.appId,
    specHash: m.specHash, suiteHash: m.suiteHash,
    manifestHash: manifestDigest(m),
    passed: false, steps: [], cleanup: []};
  const route = sheet => `${m.baseUrl}/sense/app/${m.appId}/sheet/${sheet}/state/analysis`;
  const content = id => tab.playwright.locator(`[id="${id}_content"]`);
  const button = item => content(item.id).getByRole("button", {name: item.label, exact: true});
  const nativeTab = item => content(item.id).getByRole("tab", {name: item.label, exact: true});
  const loader = () => tab.playwright.locator(".senseloader-block-ui");
  const observe = () => tab.getAXState({emit: false});
  let stage = "readiness";
  let sessionLimited = false;
  async function checkSessionLimit() {
    const message = tab.playwright.getByText(
      "You cannot access Qlik Sense because you have too many sessions active in parallel.",
      {exact: true},
    );
    if (await message.isVisible()) {
      sessionLimited = true;
      throw new Error("qlik_session_limit");
    }
  }
  const startedAt = Date.now();
  async function poll(check) {
    const deadline = Date.now() + timeoutMs;
    let consecutive = 0;
    do {
      await checkSessionLimit();
      if (await check()) { if (++consecutive >= 2) return; } else consecutive = 0;
      await observe();
    } while (Date.now() < deadline);
    throw new Error("assertion_timeout");
  }
  async function atSheet(sheet) {
    const actual = new URL(await tab.playwright.evaluate(() => location.href));
    const expected = new URL(route(sheet));
    return actual.origin === expected.origin && actual.pathname === expected.pathname;
  }
  async function atAuthorizedAppSheet() {
    const actual = new URL(await tab.playwright.evaluate(() => location.href));
    const expected = new URL(route(m.startSheet));
    const prefix = `${new URL(m.baseUrl).pathname.replace(/\/$/, "")}/sense/app/${m.appId}/sheet/`;
    return actual.origin === expected.origin && actual.pathname.startsWith(prefix) &&
      /^[A-Za-z_][A-Za-z0-9_-]*\/state\/analysis$/.test(actual.pathname.slice(prefix.length));
  }
  async function requireActionSheet(sheet) {
    const onSheet = await atSheet(sheet);
    await checkSessionLimit();
    requireThat(onSheet);
  }
  async function moveToStartSheet() {
    if (!await atSheet(m.startSheet)) {
      const authorized = await atAuthorizedAppSheet();
      await checkSessionLimit();
      requireThat(authorized);
      await tab.goto(route(m.startSheet));
      await observe();
      await checkSessionLimit();
    }
  }
  async function startupHidden(immediate = false) {
    for (const label of ["Opening the sheet", "Loading..."]) {
      const startup = tab.playwright.getByText(label, {exact: true});
      if (immediate) requireThat(!await startup.isVisible());
      else await startup.waitFor({state: "hidden", timeout: timeoutMs});
    }
  }
  async function readButton(item, immediate = false) {
    const locator = button(item);
    if (immediate) requireThat(await locator.isVisible());
    else await poll(() => locator.isVisible());
    await startupHidden(immediate);
    return buttonEnabled(await locator.evaluate(el => {
      const style = getComputedStyle(el);
      return {disabled: el.disabled === true, aria: el.getAttribute("aria-disabled"), opacity: style.opacity, cursor: style.cursor};
    }));
  }
  async function checkpoint(s, unchanged = false, decodeSheetLogo = true) {
    const verify = async check => {
      if (unchanged) requireThat(await check());
      else await poll(check);
    };
    const verifyAbsent = async check => {
      await verify(check);
      if (unchanged) return; // The disabled-action loop performs repeated full checkpoints.
      const deadline = Date.now() + absenceObservationMs;
      do {
        await observe();
        await checkSessionLimit();
        requireThat(await check());
      } while (Date.now() < deadline);
    };
    stage = "navigation";
    await verify(() => atSheet(s.expectSheet));
    // A route alone can change before the destination sheet has rendered.
    stage = "destination_readiness";
    if (unchanged) requireThat(await content(s.readyObject).isVisible());
    else await poll(() => content(s.readyObject).isVisible());
    stage = "client_readiness";
    if (unchanged) requireThat(!await loader().isVisible());
    else await loader().waitFor({state: "hidden", timeout: timeoutMs});
    // Qlik renders container controls before the initial sheet-opening overlay clears.
    await startupHidden(unchanged);
    for (const [i, row] of (s.tabRows ?? []).entries()) {
      stage = `tab_row_${i + 1}`;
      const check = async () => {
        const container = content(row.id);
        const containers = await container.count();
        requireThat(containers <= 1);
        if (containers === 0) return false;
        if (!await container.isVisible()) return false;
        const tablist = container.getByRole("tablist");
        const count = await tablist.count();
        requireThat(count <= 1);
        return row.visible ? count === 1 && await tablist.isVisible()
          : count === 0 || !await tablist.isVisible();
      };
      if (row.visible) await verify(check);
      else await verifyAbsent(check);
    }
    for (const [i, item] of (s.objectVisibility ?? []).entries()) {
      stage = `object_visibility_${i + 1}`;
      const check = async () => {
        const target = content(item.id);
        const count = await target.count();
        requireThat(count <= 1);
        if (count === 0) return !item.visible;
        const visible = await target.isVisible();
        return item.visible ? visible : !visible;
      };
      if (item.visible) await verify(check);
      else await verifyAbsent(check);
    }
    if (s.expectTab !== null) {
      stage = "active_tab";
      const expected = s.expectTab;
      await verify(async () => {
        const selected = nativeTab(expected);
        const count = await selected.count();
        requireThat(count <= 1);
        if (count === 0) return false;
        return await selected.isVisible() && await selected.getAttribute("aria-selected") === "true"
          && await content(expected.activeId).isVisible()
          && (await Promise.all(expected.inactiveIds.map(id => content(id).isVisible()))).every(visible => !visible);
      });
    }
    for (const [i, hidden] of s.hiddenTabs.entries()) {
      stage = `hidden_tab_${i + 1}`;
      await verifyAbsent(async () => await nativeTab(hidden).count() === 0 &&
        !await content(hidden.activeId).isVisible());
      const menu = content(hidden.id).getByRole("button", {name: "Open list of tabs button", exact: true});
      stage = `hidden_tab_menu_${i + 1}`;
      const menuCount = await menu.count();
      requireThat(menuCount <= 1);
      if (menuCount === 0) continue; // Qlik omits overflow controls when only one tab is visible.
      await requireActionSheet(s.expectSheet);
      await menu.click({timeout: timeoutMs});
      await observe();
      await checkSessionLimit();
      const list = tab.playwright.getByRole("list");
      try {
        stage = `hidden_tab_menu_readiness_${i + 1}`;
        await list.waitFor({state: "visible", timeout: timeoutMs});
        stage = `hidden_tab_menu_${i + 1}`;
        await verifyAbsent(async () => await list.getByText(hidden.label, {exact: true}).count() === 0);
      } finally {
        if (!sessionLimited) await checkSessionLimit();
        if (!sessionLimited) {
          const assertionStage = stage;
          stage = `hidden_tab_menu_dismiss_${i + 1}`;
          // Retain the active tab. Escape triggers an error in this native Qlik menu.
          const active = content(hidden.id).locator('[role="tab"][aria-selected="true"]');
          requireThat(await active.count() === 1);
          await requireActionSheet(s.expectSheet);
          await active.click({timeout: timeoutMs});
          await observe();
          await list.waitFor({state: "hidden", timeout: timeoutMs});
          stage = assertionStage;
        }
      }
    }
    for (const [i, t] of s.texts.entries()) {
      stage = `text_${i + 1}`;
      const target = content(t.id);
      await verify(async () => await target.isVisible() &&
        (await target.innerText({timeout: timeoutMs})).replace(/\s+/g, " ").includes(t.text.replace(/\s+/g, " ")));
    }
    for (const [i, h] of (s.tableHeaders || []).entries()) {
      stage = `table_header_${i + 1}`;
      const table = content(h.id);
      await verify(async () => {
        if (!await table.isVisible() || await table.locator(topLevelTableSelector).count() !== 1) return false;
        const count = await table.evaluate(countVisibleMatchingHeaders, h.text);
        if (count > 1) throw new Error("ambiguous_table_header");
        return h.visible ? count === 1 : count === 0;
      });
    }
    for (const [i, row] of (s.tableRows || []).entries()) {
      stage = `table_row_${i + 1}`;
      const table = content(row.id);
      const check = async () => {
        if (!await table.isVisible() || await table.locator(topLevelTableSelector).count() !== 1) return false;
        if (Object.hasOwn(row, "beforeCells"))
          return await table.evaluate(visibleRowPrecedes, [row.cells, row.beforeCells]);
        const matching = await table.evaluate(countVisibleMatchingRows, row.cells);
        return row.visible ? matching === 1 : matching === 0;
      };
      // An absent row is satisfied at once by a table that has not rendered yet; hold the
      // absence stable over the observed window like the other negative checks.
      if (row.visible) await verify(check);
      else await verifyAbsent(check);
    }
    for (const [i, b] of s.buttons.entries()) {
      stage = `button_${i + 1}`;
      await verify(async () => await readButton(b, unchanged) === b.enabled);
    }
    for (const [i, image] of (s.buttonImages || []).entries()) {
      stage = `button_image_${i + 1}`;
      const locator = button(image);
      await verify(async () => {
        if (!await locator.isVisible()) return false;
        const css = await locator.evaluate(visibleButtonBackground);
        if (image.url === null) return css === "none";
        const match = typeof css === "string" && /^url\(["']?([^"')]+)["']?\)$/.exec(css);
        if (!match) return false;
        try {
          return new URL(match[1], `${m.baseUrl}/`).href === new URL(`${m.baseUrl}${image.url}`).href;
        } catch { return false; }
      });
      if (image.decoded) {
        const expected = new URL(`${m.baseUrl}${image.url}`).href;
        if (!await locator.evaluate(decodeImageUrl, expected)) throw new Error("image_decode_failed");
      }
    }
    for (const [i, image] of (s.textImages || []).entries()) {
      stage = `text_image_${i + 1}`;
      const locator = content(image.id);
      const expected = new URL(`${m.baseUrl}${image.url}`).href;
      await verify(async () => await locator.isVisible() && await locator.evaluate(visibleBackgroundUrl, expected));
      if (image.decoded && !await locator.evaluate(decodeImageUrl, expected)) throw new Error("image_decode_failed");
    }
    if (s.sheetLogo !== undefined) {
      stage = "sheet_logo";
      const logoHeader = tab.playwright.locator('.qv-panel-sheet .sheet-title-container [id="sheet-title"]');
      const expected = new URL(`${m.baseUrl}${s.sheetLogo}`).href;
      const matches = async () => await logoHeader.count() === 1 && await logoHeader.isVisible() &&
        await logoHeader.evaluate(visibleSheetLogoUrl, expected);
      await verify(matches);
      if (decodeSheetLogo) {
        await requireActionSheet(s.expectSheet);
        if (!await logoHeader.evaluate(decodeImageUrl, expected)) throw new Error("image_decode_failed");
        await verify(matches);
      }
    }
    for (const [i, v] of s.values.entries()) {
      stage = `value_${i + 1}`;
      const value = content(v.id).getByTestId("kpi-value");
      if (unchanged) requireThat(await value.isVisible());
      else await value.waitFor({state: "visible", timeout: timeoutMs});
      await verify(async () => (await value.innerText({timeout: timeoutMs})).trim() === v.text);
    }
    for (const [i, c] of s.colors.entries()) {
      stage = `color_${i + 1}`;
      let locator;
      switch (c.part) {
        case "kpi_title":
          locator = tab.playwright.locator(`[id="${c.id}_title"] .qv-object-title .qv-object-title-text`);
          break;
        case "kpi_value":
          locator = content(c.id).getByTestId("kpi-value");
          break;
        case "button_background":
          locator = button(c);
          break;
      }
      await verify(async () => {
        if (await locator.count() !== 1 || !await locator.isVisible()) return false;
        const rendered = await locator.evaluate(readOpaqueColor, c.part);
        return rendered !== null && opaqueHex(rendered) === c.color;
      });
    }
    stage = "client_errors";
    const errors = await tab.dev.logs({levels: ["error"], limit: 100});
    // A malformed timestamp or saturated result cannot prove that all errors predate the run.
    requireThat(Array.isArray(errors) && errors.length < 100 && errors.every(entry =>
      entry !== null && typeof entry === "object" && typeof entry.timestamp === "string" &&
      /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(entry.timestamp) &&
      Number.isFinite(Date.parse(entry.timestamp))));
    requireThat(!errors.some(entry => Date.parse(entry.timestamp) >= startedAt));
    // Also protect against delayed navigation while checking values/colors.
    stage = "final_navigation";
    requireThat(await atSheet(s.expectSheet));
  }
  async function runStep(s, list) {
    const result = {step: s.name, passed: false};
    list.push(result);
    let disabledUntil = 0;
    try {
      stage = "source_sheet";
      await poll(() => atSheet(s.sheet));
      if (s.click !== null) {
        stage = "click_enabled_state";
        await poll(async () => {
          requireThat(await atSheet(s.sheet));
          const correctState = await readButton(s.click) === s.click.enabled;
          return correctState && !await loader().isVisible();
        });
        // Check all before-values together so a stale or changing KPI cannot certify a click.
        const changedValues = s.values.filter(value => value.changed);
        if (changedValues.length) {
          stage = "value_before";
          let previous = null;
          await poll(async () => {
            if (!await atSheet(s.sheet) || await loader().isVisible()) { previous = null; return false; }
            const observed = [];
            for (const v of changedValues) {
              const value = content(v.id).getByTestId("kpi-value");
              if (!await value.isVisible()) { previous = null; return false; }
              const text = (await value.innerText({timeout: timeoutMs})).trim();
              if (!text || text === v.text) { previous = null; return false; }
              observed.push(text);
            }
            const same = previous !== null && observed.every((text, i) => text === previous[i]);
            previous = observed;
            return same;
          });
        }
        // Prove disabled-click expectations already hold before dispatching the click.
        if (!s.click.enabled) await checkpoint(s, true, false);
        // Native HTML disabled controls do not emit events; custom Qlik controls do.
        // force bypasses Playwright's disabled wait, not the browser's event semantics.
        stage = "click";
        await requireActionSheet(s.sheet);
        if (!s.click.enabled) disabledUntil = Date.now() + disabledObservationMs;
        await button(s.click).click({force: !s.click.enabled, timeout: timeoutMs});
        await observe();
      } else if (s.clickKpiLink !== undefined) {
        stage = "kpi_link_readiness";
        requireThat(await atSheet(s.sheet));
        const target = content(s.clickKpiLink.id);
        await poll(() => target.isVisible());
        await loader().waitFor({state: "hidden", timeout: timeoutMs});
        await startupHidden();
        stage = "kpi_link_first_click";
        await requireActionSheet(s.sheet);
        await target.click({timeout: timeoutMs});
        await observe();
        stage = "kpi_link_second_click";
        await requireActionSheet(s.sheet);
        await target.click({timeout: timeoutMs});
        await observe();
      } else if (s.selectTab !== null) {
        stage = "tab_action";
        requireThat(await atSheet(s.sheet));
        await poll(() => content(s.selectTab.id).isVisible());
        await loader().waitFor({state: "hidden", timeout: timeoutMs});
        await poll(() => content(s.selectTab.id).getByRole("tablist").isVisible());
        await startupHidden();
        const target = nativeTab(s.selectTab);
        const count = await target.count();
        requireThat(count <= 1);
        if (count === 1) {
          await requireActionSheet(s.sheet);
          await target.click({timeout: timeoutMs});
          await observe();
        } else {
          const menu = content(s.selectTab.id).getByRole("button", {name: "Open list of tabs button", exact: true});
          requireThat(await menu.count() === 1);
          await requireActionSheet(s.sheet);
          await menu.click({timeout: timeoutMs});
          await observe();
          await checkSessionLimit();
          const option = tab.playwright.getByRole("list").getByText(s.selectTab.label, {exact: true});
          await option.waitFor({state: "visible", timeout: timeoutMs});
          requireThat(await option.count() === 1);
          await requireActionSheet(s.sheet);
          await option.click({timeout: timeoutMs});
          await observe();
        }
      } else if (s.reload) {
        stage = "reload";
        await requireActionSheet(s.sheet);
        await tab.reload();
        await observe();
      }
      await checkpoint(s, disabledUntil !== 0);
      const changedValues = s.values.filter(value => value.changed);
      if (changedValues.length) {
        stage = "value_stability";
        const deadline = Date.now() + absenceObservationMs;
        do {
          await observe();
          await checkSessionLimit();
          requireThat(await atSheet(s.expectSheet) && !await loader().isVisible());
          for (const v of changedValues) {
            const value = content(v.id).getByTestId("kpi-value");
            requireThat(await value.isVisible() && (await value.innerText({timeout: timeoutMs})).trim() === v.text);
          }
        } while (Date.now() < deadline);
      }
      if (s.click !== null && !s.click.enabled) {
        do { await observe(); await checkpoint(s, true, false); } while (Date.now() < disabledUntil);
      }
      await checkSessionLimit();
      result.passed = true;
    } catch {
      if (!sessionLimited) {
        // A readiness operation may time out because the refusal replaced the sheet.
        // Preserve the original stage if the dialog cannot be observed on this page.
        try { await checkSessionLimit(); } catch { /* classified by sessionLimited */ }
      }
      result.error = sessionLimited ? "qlik_session_limit" : stage; // Never expose raw errors.
    }
    if (onCheckpoint) await onCheckpoint({...result});
    return result.passed;
  }
  let mainPassed = false;
  let authorizedStart = false;
  try {
    await checkSessionLimit();
    if (!await atAuthorizedAppSheet()) {
      report.error = "unauthorized_start_route";
      throw new Error("unauthorized_start_route");
    }
    authorizedStart = true;
    await moveToStartSheet();
    await checkSessionLimit();
    mainPassed = true;
    for (const s of m.steps) if (!await runStep(s, report.steps)) { mainPassed = false; break; }
  } catch {
    report.error = sessionLimited ? "qlik_session_limit" : (report.error || "ui_run_failed");
    mainPassed = false;
  } finally {
    try {
      if (sessionLimited) throw new Error("qlik_session_limit");
      if (!authorizedStart) throw new Error("unauthorized_start_route");
      await checkSessionLimit();
      if (!await atAuthorizedAppSheet()) {
        report.error ||= "unauthorized_cleanup_route";
        throw new Error("unauthorized_cleanup_route");
      }
      await moveToStartSheet();
      for (const s of m.cleanup) {
        await runStep(s, report.cleanup);
        if (sessionLimited) break;
      }
      if (sessionLimited) throw new Error("qlik_session_limit");
      await checkSessionLimit();
    } catch { report.error = sessionLimited ? "qlik_session_limit" : (report.error || "ui_cleanup_failed"); }
  }
  report.passed = !report.error && mainPassed && report.cleanup.length === m.cleanup.length && report.cleanup.every(s => s.passed);
  return report;
}
