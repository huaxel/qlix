import test from "node:test";
import assert from "node:assert/strict";
import { buttonEnabled, countVisibleMatchingHeaders, countVisibleMatchingRows, decodeImageUrl, manifestDigest, opaqueHex, readOpaqueColor, runUiAcceptance, validateManifest, visibleBackgroundUrl, visibleButtonBackground, visibleSheetLogoUrl } from "../src/qlix/dsl/frontend_ui_acceptance.mjs";

// Advance fake browser time on observations instead of depending on CI scheduling.
let observedTime;
test.beforeEach(t => {
  observedTime = Date.now();
  t.mock.method(Date, "now", () => observedTime);
});

test("manifest digest matches the Python evidence checker for unicode and nested JSON", () => {
  assert.equal(manifestDigest({x: "É", z: [true, null, 1], foo: {b: "a", a: '"'}}),
    "5eb739453e38a9cbdd4ce4c06faa2f2f24c163f7afaed6f78085c8f5d10b45d9");
});

test("client-managed disabled buttons are detected even without disabled attribute", () => {
  assert.equal(buttonEnabled({disabled: false, aria: null, opacity: "0.4", cursor: "auto"}), false);
  assert.equal(buttonEnabled({disabled: false, aria: null, opacity: "1", cursor: "pointer"}), true);
  assert.equal(buttonEnabled({disabled: true, aria: null, opacity: "1", cursor: "pointer"}), false);
  assert.throws(() => buttonEnabled({disabled: false, aria: null, opacity: "0.6", cursor: "auto"}));
});

test("color comparison normalizes opaque RGB only", () => {
  assert.equal(opaqueHex("rgb(34, 85, 170)"), "#2255AA");
  assert.equal(opaqueHex("rgba(34, 85, 170, 1)"), "#2255AA");
  for (const css of ["rgba(34,85,170,0.4)", "rgb(999,0,0)", "transparent", "red"])
    assert.throws(() => opaqueHex(css));
});

test("title colors read visible text with opaque ancestors", () => {
  const previous = globalThis.getComputedStyle;
  globalThis.getComputedStyle = node => node.style;
  const style = {color: "rgb(35, 74, 125)", opacity: "1", filter: "none", visibility: "visible"};
  const header = {style: {...style, color: "rgb(0, 0, 0)"}, parentElement: null};
  const title = {style, parentElement: header, textContent: "Synthetic amount", getClientRects: () => [{}]};
  try {
    assert.equal(readOpaqueColor(title, "kpi_title"), "rgb(35, 74, 125)");
    header.style.opacity = "0.4";
    assert.equal(readOpaqueColor(title, "kpi_title"), null);
    header.style.opacity = "1";
    header.style.filter = "grayscale(1)";
    assert.equal(readOpaqueColor(title, "kpi_title"), null);
    header.style.filter = "none";
    assert.equal(readOpaqueColor({...title, textContent: "   "}, "kpi_title"), null);
    assert.equal(readOpaqueColor({...title, getClientRects: () => []}, "kpi_title"), null);
  } finally {
    if (previous === undefined) delete globalThis.getComputedStyle;
    else globalThis.getComputedStyle = previous;
  }
});

test("image decode detects invalid or zero-sized images", async () => {
  const oldImage = globalThis.Image;
  try {
    globalThis.Image = class { naturalWidth = 16; naturalHeight = 16; async decode() {} };
    assert.equal(await decodeImageUrl(null, "https://example.test/image.png"), true);
    globalThis.Image = class { naturalWidth = 0; naturalHeight = 16; async decode() {} };
    assert.equal(await decodeImageUrl(null, "https://example.test/image.png"), false);
    globalThis.Image = class { async decode() { throw new Error("invalid"); } };
    assert.equal(await decodeImageUrl(null, "https://example.test/image.png"), false);
  } finally {
    if (oldImage === undefined) delete globalThis.Image;
    else globalThis.Image = oldImage;
  }
});

test("rendered row matcher checks order, visibility, ancestors and ambiguity", () => {
  const previous = globalThis.getComputedStyle;
  globalThis.getComputedStyle = node => node.style;
  try {
    const style = {visibility: "visible", display: "block", opacity: "1"};
    const parent = {style, parentElement: null};
    const cell = (text, {rect = true, override = {}, ancestor = parent} = {}) => ({
      textContent: text, parentElement: ancestor, style: {...style, ...override},
      getClientRects: () => rect ? [{}] : [],
    });
    const row = (...cells) => {
      const node = {closest: () => null, querySelectorAll: selector => {
        assert.equal(selector, 'td:not([role="columnheader"]), th[scope="row"]:not([role="columnheader"]), [role="cell"], [role="gridcell"], [role="rowheader"]');
        return cells;
      }};
      for (const item of cells) item.closest = () => node;
      return node;
    };
    const table = (...rows) => ({querySelectorAll: selector => {
      assert.equal(selector, 'tr, [role="row"]');
      return rows;
    }});
    const expected = ["2024", "36,00 €"];
    const matching = row(cell(" 2024 "), cell("36,00 €"));
    assert.equal(countVisibleMatchingRows(table(matching), expected), 1);
    assert.equal(countVisibleMatchingRows(table(row(cell("36,00 €"), cell("2024"))), expected), 0);
    assert.equal(countVisibleMatchingRows(table(row(cell("2024", {rect: false}), cell("36,00 €"))), expected), 0);
    assert.equal(countVisibleMatchingRows(table(row(cell("2024", {override: {visibility: "hidden"}}), cell("36,00 €"))), expected), 0);
    const hiddenParent = {style: {...style, opacity: "0"}, parentElement: null};
    assert.equal(countVisibleMatchingRows(table(row(cell("2024", {ancestor: hiddenParent}), cell("36,00 €"))), expected), 0);
    assert.equal(countVisibleMatchingRows(table(matching, matching), expected), 2);
    assert.equal(countVisibleMatchingRows(table(row(cell("2024"), cell("36,00 €"), cell("extra"))), expected), 0);
    const nested = cell("extra");
    const containing = row(cell("Total"), cell("2"), nested);
    nested.closest = () => ({});
    assert.equal(countVisibleMatchingRows(table(containing), ["Total", "2"]), 1);
  } finally {
    if (previous === undefined) delete globalThis.getComputedStyle;
    else globalThis.getComputedStyle = previous;
  }
});

const start = "nav__sheet__start";
const id = key => `${start}__obj__${key}`;
const detail = "nav__sheet__detail";
const detailId = key => `${detail}__obj__${key}`;
const href = sheet => `https://example.test/azure/sense/app/physical/sheet/${sheet}/state/analysis`;
const enabled = {disabled: false, aria: null, opacity: "1", cursor: "pointer"};
const disabled = {disabled: false, aria: null, opacity: "0.4", cursor: "auto"};
function step(name, overrides = {}) {
  return {name, sheet: start, expectSheet: start, readyObject: id("go"), reload: false,
    click: null, buttons: [], values: [{id: id("amount"), text: "102"}], colors: [],
    texts: [], selectTab: null, expectTab: null, hiddenTabs: [], ...overrides};
}
function manifest(overrides = {}) {
  return {schemaVersion: 1, baseUrl: "https://example.test/azure", appId: "physical", logicalApp: "nav",
    specHash: "a".repeat(64), suiteHash: "b".repeat(64), startSheet: start,
    steps: [step("check")], cleanup: [step("cleanup", {click: {id: id("reset"), label: "Reset", enabled: true}})], ...overrides};
}

test("table row order manifests require two distinct well-formed rows", () => {
  const row = {id: id("table"), cells: ["2024", "1"], visible: true, beforeCells: ["Total", "2"]};
  assert.doesNotThrow(() => validateManifest(manifest({steps: [step("check", {tableRows: [row]})]})));
  assert.doesNotThrow(() => validateManifest(manifest({steps: [step("check", {
    tableRows: [{...row, cells: ["", "12"], beforeCells: ["", "2"]}],
  })]})));
  for (const beforeCells of [[], [""], ["2024", "1"], [" Total"], [" ", "12"]]) {
    assert.throws(() => validateManifest(manifest({steps: [step("check", {tableRows: [{...row, beforeCells}]})]})));
  }
});

test("hidden table rows are absence assertions and need a visible anchor", () => {
  const table = id("table");
  const hidden = {id: table, cells: ["2024", "1"], visible: false};
  assert.doesNotThrow(() => validateManifest(manifest({steps: [step("check", {tableRows: [hidden]})]})));
  assert.throws(() => validateManifest(manifest({steps: [step("check", {
    tableRows: [{...hidden, beforeCells: ["Total", "2"]}],
  })]})));
  assert.throws(() => validateManifest(manifest({steps: [step("check", {
    values: [], tableRows: [hidden],
  })]})));
  assert.throws(() => validateManifest(manifest({steps: [step("check", {
    tableRows: [{...hidden, visible: "no"}],
  })]})));
  assert.throws(() => validateManifest(manifest({steps: [step("check", {
    tableRows: [{id: table, cells: ["2024", "1"]}],
  })]})));
});

test("repeated assertion targets are rejected before browser access", async () => {
  for (const overrides of [
    {buttons: [{id: id("go"), label: "Go", enabled: true}, {id: id("go"), label: "Go", enabled: false}]},
    {values: [{id: id("amount"), text: "102"}, {id: id("amount"), text: "0"}]},
    {colors: [{id: id("amount"), part: "kpi_value", color: "#2255AA", label: null},
              {id: id("amount"), part: "kpi_value", color: "#000000", label: null}]},
  ]) {
    const tab = fakeTab();
    await assert.rejects(runUiAcceptance(tab, manifest({steps: [step("duplicate", overrides)]})));
    assert.deepEqual(tab.clicks, []);
  }
  assert.doesNotThrow(() => validateManifest(manifest({steps: [step("text", {
    texts: [{id: id("guide"), text: "2024"}, {id: id("guide"), text: "2025"}],
  })]})));
});

test("unmatchable KPI values and malformed colors fail before browser access", async () => {
  for (const overrides of [
    {values: [{id: id("amount"), text: " 102"}]},
    {values: [{id: id("amount"), text: "102\n"}]},
    {colors: [{id: id("amount"), part: "kpi_value", color: "#2255AA\n", label: null}]},
  ]) {
    const tab = fakeTab();
    await assert.rejects(runUiAcceptance(tab, manifest({steps: [step("bad", overrides)]})));
    assert.deepEqual(tab.clicks, []);
  }
});

test("whitespace-only rendered text assertions fail before browser access", async () => {
  for (const text of [" ", "\n\t", "\u00a0"]) {
    const tab = fakeTab();
    const input = manifest({steps: [step("blank_text", {values: [], texts: [{id: id("guide"), text}]})]});
    await assert.rejects(runUiAcceptance(tab, input));
    assert.deepEqual(tab.clicks, []);
  }
});

// Substitute only the public browser boundary. Real DOM behavior is covered by live suites.
function fakeTab({buttonState = enabled, delayedEffect = false, transientEffect = false, changeAppDuringRead = false, opaque = true, reloadLoading = false, initialLoading = false, headers = ["Year"], rows = [["2024", "36,00 €"]], backgroundImage = 'url("https://example.test/azure/content/Icons/reset.png")', imageDecodes = true, logs = [], beforeValues = null, revertAfter = null, visibleObjects = {}, kpiNavigationTarget = null, lateRow = null, lateRowAfterReads = 1} = {}) {
  let url = href(start), value = "102", observers = 0, pending = false, rowReads = 0;
  let loading = false, valueReads = 0;
  let bootObservations = 0;
  const clicks = [], rowOrderCalls = [];
  let kpiClicks = 0;
  function locator(selector, kind = "content") {
    return {
      getByRole: (role, opts) => role === "columnheader" ? locator(opts.name, "header") : locator(selector, "button"),
      locator: child => locator(child, "table"),
      count: async () => {
        if (kind === "header") return headers.filter(value => value === selector).length;
        const target = Object.entries(visibleObjects).find(([key]) => selector.includes(key));
        return target?.[1] === "absent" ? 0 : 1;
      },
      getByTestId: () => locator(selector, "value"),
      waitFor: async (opts) => {
        const {state} = opts;
        assert.equal(Object.hasOwn(opts, "timeoutMs"), false);
        assert.ok(Number.isInteger(opts.timeout) && opts.timeout > 0);
        if (kind === "button" && initialLoading) throw new Error("Initial DOM not yet available");
        if (selector === ".senseloader-block-ui" && state === "hidden" && loading) {
          observedTime += 10;
          loading = false;
        }
      },
      isVisible: async () => {
        if (kind === "header") return headers.includes(selector);
        if (selector === ".senseloader-block-ui") return loading;
        const target = Object.entries(visibleObjects).find(([key]) => selector.includes(key));
        return !initialLoading && target?.[1] !== false && target?.[1] !== "absent";
      },
      evaluate: async (callback, argument) => {
        if (callback === readOpaqueColor) return opaque ? "rgb(34, 85, 170)" : null;
        if (callback.name === "visibleBackgroundUrl") return backgroundImage.includes(argument);
        if (callback.name === "countVisibleMatchingHeaders") return headers.filter(value => value === argument).length;
        if (callback.name === "visibleButtonBackground") return backgroundImage;
        if (callback.name === "decodeImageUrl") return imageDecodes;
        if (callback.name === "visibleRowPrecedes") {
          rowOrderCalls.push(argument);
          const indexes = argument.map(expected => rows.flatMap((row, index) =>
            JSON.stringify(row) === JSON.stringify(expected) ? [index] : []));
          return indexes.every(items => items.length === 1) && indexes[0][0] < indexes[1][0];
        }
        if (kind === "content" && selector.includes(id("table")) && Array.isArray(argument)) {
          rowReads += 1;
          const counted = rows.filter(row => JSON.stringify(row) === JSON.stringify(argument)).length;
          return counted + (lateRow && rowReads >= lateRowAfterReads &&
            JSON.stringify(lateRow) === JSON.stringify(argument) ? 1 : 0);
        }
        if (changeAppDuringRead && selector.includes(id("go"))) url = url.replace("/physical/", "/other/");
        return kind === "button" ? (selector.includes(id("reset")) ? enabled : buttonState) : {color: "rgb(34, 85, 170)", opaque};
      },
      innerText: async (opts) => {
        assert.equal(Object.hasOwn(opts, "timeoutMs"), false);
        assert.ok(Number.isInteger(opts.timeout) && opts.timeout > 0);
        return beforeValues && !clicks.includes("go")
          ? beforeValues[valueReads++ % beforeValues.length] : value;
      },
      click: async (opts) => {
        assert.equal(Object.hasOwn(opts, "timeoutMs"), false);
        assert.ok(Number.isInteger(opts.timeout) && opts.timeout > 0);
        if (loading) throw new Error("client still loading");
        if (selector.includes(id("linked_kpi"))) {
          clicks.push("kpi_link");
          if (++kpiClicks === 2 && kpiNavigationTarget) url = href(kpiNavigationTarget);
          return;
        }
        clicks.push(selector.includes(id("reset")) ? "reset" : "go");
        if (selector.includes(id("reset"))) { value = "102"; pending = false; }
        else if (revertAfter !== null) {pending = true; value = "999 private value";}
        else if (delayedEffect) pending = true;
        else if (transientEffect) {pending = true; value = "999 private value";}
      },
    };
  }
  return {
    clicks, rowOrderCalls, get kpiClicks() { return kpiClicks; },
    dev: {logs: async () => logs},
    playwright: {evaluate: async () => url, locator,
      getByText: () => ({waitFor: async (opts) => {
        assert.equal(Object.hasOwn(opts, "timeoutMs"), false);
        assert.ok(Number.isInteger(opts.timeout) && opts.timeout > 0);
      }, isVisible: async () => false})},
    goto: async target => {url = target;},
    reload: async () => {loading = reloadLoading;},
    getAXState: async () => {
      if (++bootObservations >= 3) initialLoading = false;
      if (pending && ++observers >= 4) value = "999 private value";
      if (pending && transientEffect && observers >= 2) value = "102";
      if (pending && revertAfter !== null && observers >= revertAfter) value = "102";
      observedTime += 5;
      return "not included in reports";
    },
  };
}

test("conditional layout child visibility checks require the declared rendered state", async () => {
  const child = id("conditioned");
  const visible = manifest({steps: [step("shown", {
    objectVisibility: [{id: child, visible: true}],
  })]});
  const hidden = manifest({steps: [step("hidden", {
    objectVisibility: [{id: child, visible: false}],
  })]});
  assert.equal((await runUiAcceptance(fakeTab({visibleObjects: {[child]: true}}), visible, {timeoutMs: 100})).passed, true);
  assert.equal((await runUiAcceptance(fakeTab({visibleObjects: {[child]: false}}), hidden, {timeoutMs: 100})).passed, true);
  assert.equal((await runUiAcceptance(fakeTab({visibleObjects: {[child]: "absent"}}), hidden, {timeoutMs: 100})).passed, true);

  const visibleNegative = await runUiAcceptance(
    fakeTab({visibleObjects: {[child]: false}}), visible, {timeoutMs: 100},
  );
  assert.equal(visibleNegative.passed, false);
  assert.equal(visibleNegative.steps[0].error, "object_visibility_1");
  assert.equal(visibleNegative.cleanup[0].passed, true);
  const hiddenNegative = await runUiAcceptance(
    fakeTab({visibleObjects: {[child]: true}}), hidden, {timeoutMs: 100},
  );
  assert.equal(hiddenNegative.passed, false);
  assert.equal(hiddenNegative.steps[0].error, "object_visibility_1");
  assert.equal(hiddenNegative.cleanup[0].passed, true);
});

test("same-tab KPI links require two native clicks and the declared destination", async () => {
  const link = {id: id("linked_kpi"), targetSheet: detail, openInNewTab: false};
  const m = manifest({steps: [step("open_kpi_link", {
    expectSheet: detail,
    readyObject: detailId("detail_total"),
    clickKpiLink: link,
    values: [{id: detailId("detail_total"), text: "102"}],
  })]});
  const success = fakeTab({kpiNavigationTarget: detail});
  assert.equal((await runUiAcceptance(success, m, {timeoutMs: 100})).passed, true);
  assert.equal(success.kpiClicks, 2);
  assert.deepEqual(success.clicks, ["kpi_link", "kpi_link", "reset"]);

  const noNavigation = await runUiAcceptance(fakeTab(), m, {timeoutMs: 100});
  assert.equal(noNavigation.passed, false);
  assert.equal(noNavigation.steps[0].error, "navigation");
  assert.equal(noNavigation.cleanup[0].passed, true);
});
test("unusable or saturated client error logs cannot certify UI acceptance", async () => {
  const old = {timestamp: "2020-01-01T00:00:00.000Z", message: "PRIVATE"};
  assert.equal((await runUiAcceptance(fakeTab({logs: [old]}), manifest(), {timeoutMs: 100})).passed, true);
  for (const logs of [[{timestamp: "invalid", message: "PRIVATE"}], [{timestamp: "1"}], [{message: "PRIVATE"}],
    Array.from({length: 100}, () => old)]) {
    const report = await runUiAcceptance(fakeTab({logs}), manifest(), {timeoutMs: 100});
    assert.equal(report.passed, false);
    assert.equal(report.steps[0].error, "client_errors");
    assert.equal(JSON.stringify(report).includes("PRIVATE"), false);
  }
});

test("optional image decode fails acceptance when an image cannot be decoded", async () => {
  const images = [{id: id("reset"), label: "Reset", url: "/content/Icons/reset.png", decoded: true}];
  const input = manifest({steps: [step("decode", {buttonImages: images})]});
  assert.equal((await runUiAcceptance(fakeTab(), input, {timeoutMs: 100})).passed, true);
  assert.equal((await runUiAcceptance(fakeTab({imageDecodes: false}), input, {timeoutMs: 100})).passed, false);
  assert.throws(() => validateManifest(manifest({steps: [step("invalid", {
    buttonImages: [{...images[0], url: null}],
  })]})));
});

test("sheet logo assertions are package-scoped and verify the visible logo on refresh", async () => {
  const url = "/content/Icons/expected.png";
  const qualified = {packageHash: "c".repeat(64), deliveryPlanHash: "d".repeat(64), baselineHash: "e".repeat(64)};
  const steps = [step("start", {sheetLogo: url}), step("refresh", {sheetLogo: url, reload: true})];
  const checks = manifest({...qualified, steps});
  await assert.rejects(runUiAcceptance(null, manifest({steps})), /invalid_ui_manifest/);
  for (const invalid of [null, "https://elsewhere.test/content/Icons/expected.png", "/content/Icons/..",
    url + "\n", "/content/Icons/nested/expected.png"]) {
    await assert.rejects(runUiAcceptance(null, manifest({...qualified, steps: [step("bad", {sheetLogo: invalid})]})),
      /invalid_ui_manifest/);
  }

  for (const fault of [null, "missing", "duplicate", "hidden", "wrong", "broken"]) {
    const tab = fakeTab();
    let refreshed = false, decodes = 0;
    const reload = tab.reload;
    tab.reload = async () => { refreshed = true; await reload(); };
    const locate = tab.playwright.locator;
    tab.playwright.locator = selector => selector === '.qv-panel-sheet .sheet-title-container [id="sheet-title"]' ? {
      count: async () => refreshed && fault === "duplicate" ? 2 : refreshed && fault === "missing" ? 0 : 1,
      isVisible: async () => !refreshed || fault !== "hidden",
      evaluate: async (callback, expected) => {
        assert.equal(expected, "https://example.test/azure" + url);
        if (callback === visibleSheetLogoUrl) return !refreshed || fault !== "wrong";
        assert.equal(callback, decodeImageUrl);
        decodes++;
        return !refreshed || fault !== "broken";
      },
    } : locate(selector);

    const result = await runUiAcceptance(tab, checks, {timeoutMs: 100});
    assert.equal(result.passed, fault === null);
    assert.equal(result.steps[0].passed, true);
    assert.equal(result.cleanup[0].passed, true);
    assert.equal(decodes, fault === null || fault === "broken" ? 2 : 1);
    if (fault) assert.equal(result.steps[1].error, "sheet_logo");
    assert.ok(!JSON.stringify(result).includes(url));
  }
});

test("button image checks compare the computed URL and reject wrong or disabled images", async () => {
  const images = [{id: id("go"), label: "Go", url: "/content/Icons/reset.png"}];
  const m = manifest({steps: [step("image", {buttonImages: images})]});
  assert.equal((await runUiAcceptance(fakeTab(), m, {timeoutMs: 100})).passed, true);
  for (const backgroundImage of ["none", 'url("https://elsewhere.test/azure/content/Icons/reset.png")',
    'url("https://example.test/azure/content/Icons/wrong.png")']) {
    const result = await runUiAcceptance(fakeTab({backgroundImage}), m, {timeoutMs: 100});
    assert.equal(result.passed, false);
    assert.equal(result.cleanup[0].passed, true);
  }
  const off = manifest({steps: [step("image_off", {buttonImages: [{...images[0], url: null}]})]});
  assert.equal((await runUiAcceptance(fakeTab({backgroundImage: "none"}), off, {timeoutMs: 100})).passed, true);
  assert.throws(() => validateManifest(manifest({steps: [step("bad_image", {
    buttonImages: [{...images[0], url: "/content/Icons/.."}],
  })]})));
});
test("native headers match printed text exactly despite accessibility instructions", t => {
  const previous = globalThis.getComputedStyle;
  globalThis.getComputedStyle = node => node.style;
  t.after(() => {
    if (previous === undefined) delete globalThis.getComputedStyle;
    else globalThis.getComputedStyle = previous;
  });
  const visible = {visibility: "visible", display: "table-cell", opacity: "1"};
  const header = (innerText, parentElement = null, height = 10) => ({
    innerText, parentElement, style: visible, getClientRects: () => [{width: 50, height}],
    getAttribute: name => name === "aria-label" ? `${innerText}. Press space for column options.` : null,
  });
  const table = (...headers) => ({querySelectorAll: () => headers});
  const step = header("Step");
  const hidden = {style: {...visible, display: "none"}, parentElement: null, getAttribute: () => null};
  const ariaHidden = {style: visible, parentElement: null, getAttribute: name => name === "aria-hidden" ? "true" : null};
  const candidates = table(step, header("Next Step"), header("Step", hidden),
    header("Step", ariaHidden), header("Step", null, 0));
  assert.equal(countVisibleMatchingHeaders(candidates, "Step"), 1);
  assert.equal(countVisibleMatchingHeaders(table(step, header("Step")), "Step"), 2);
  assert.equal(countVisibleMatchingHeaders(table(step), "Steps"), 0);
  assert.equal(countVisibleMatchingHeaders(table(header("Synthetic\ntotal")), "Synthetic total"), 1);
});
test("table header checks reject unexpected and ambiguous visible columns", async () => {
  const checks = [{id: id("table"), text: "Year", visible: true},
    {id: id("table"), text: "Amount", visible: false}];
  const m = manifest({steps: [step("headers", {tableHeaders: checks})]});
  assert.throws(() => validateManifest(manifest({steps: [step("no_anchor", {
    tableHeaders: [{id: id("table"), text: "Amount", visible: false}],
  })]})));
  assert.equal((await runUiAcceptance(fakeTab(), m, {timeoutMs: 100})).passed, true);
  for (const headers of [["Year", "Amount"], ["Year", "Year"]]) {
    const report = await runUiAcceptance(fakeTab({headers}), m, {timeoutMs: 100});
    assert.equal(report.passed, false);
    assert.match(report.steps[0].error, /table_header/);
    assert.equal(report.cleanup[0].passed, true);
  }
});
test("table row checks require exactly one matching rendered row", async () => {
  const m = manifest({steps: [step("row", {tableRows: [{id: id("table"), cells: ["2024", "36,00 €"], visible: true}]})]});
  assert.equal((await runUiAcceptance(fakeTab(), m, {timeoutMs: 100})).passed, true);
  for (const rows of [[ ["2024", "37,00 €"] ], [["2024", "36,00 €"], ["2024", "36,00 €"]]]) {
    const report = await runUiAcceptance(fakeTab({rows}), m, {timeoutMs: 100});
    assert.equal(report.passed, false);
    assert.equal(report.steps[0].error, "table_row_1");
    assert.equal(report.cleanup[0].passed, true);
    assert.ok(!JSON.stringify(report).includes("37,00"));
  }
});
test("table row order uses both declared rows and rejects reversed, missing and duplicate rows", async () => {
  const first = ["2024", "1"], last = ["Total", "2"];
  const m = manifest({steps: [step("order", {tableRows: [{id: id("table"), cells: first, visible: true, beforeCells: last}]})]});
  const good = fakeTab({rows: [first, last]});
  assert.equal((await runUiAcceptance(good, m, {timeoutMs: 100})).passed, true);
  assert.ok(good.rowOrderCalls.length > 0);
  assert.ok(good.rowOrderCalls.every(argument => JSON.stringify(argument) === JSON.stringify([first, last])));
  for (const rows of [[last, first], [first], [first, last, last]]) {
    const report = await runUiAcceptance(fakeTab({rows}), m, {timeoutMs: 100});
    assert.equal(report.passed, false);
    assert.equal(report.steps[0].error, "table_row_1");
    assert.equal(report.cleanup[0].passed, true);
    assert.equal(JSON.stringify(report).includes("2024"), false);
  }
});
test("hidden table row passes only when the row is absent", async () => {
  const nullRow = ["", "12"];
  const m = manifest({steps: [step("absent", {
    tableRows: [{id: id("table"), cells: nullRow, visible: false}],
  })]});
  assert.equal((await runUiAcceptance(fakeTab({rows: [["2024", "36,00 €"]]}), m, {timeoutMs: 100})).passed, true);
  const present = await runUiAcceptance(fakeTab({rows: [["2024", "36,00 €"], nullRow]}), m, {timeoutMs: 100});
  assert.equal(present.passed, false);
  assert.equal(present.steps[0].error, "table_row_1");
});

test("a hidden row that renders during the absence window fails", async () => {
  const nullRow = ["", "12"];
  const rows = [["2024", "36,00 €"]];
  const m = manifest({steps: [step("absent", {
    tableRows: [{id: id("table"), cells: nullRow, visible: false}],
  })]});
  const report = await runUiAcceptance(
    fakeTab({rows, lateRow: nullRow, lateRowAfterReads: 3}),
    m, {timeoutMs: 600, absenceObservationMs: 400});
  assert.ok(report.steps[0].error, "the absence window must re-read the table");
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "table_row_1");
});
test("initial buttons wait through app startup before their first action", async () => {
  const m = manifest({steps: [step("click", {click: {id: id("go"), label: "Go", enabled: true}})]});
  const tab = fakeTab({initialLoading: true});
  assert.equal((await runUiAcceptance(tab, m, {timeoutMs: 100})).passed, true);
  const unsupported = fakeTab({buttonState: {...enabled, cursor: "default"}});
  const report = await runUiAcceptance(unsupported, m, {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "click_enabled_state");
  assert.deepEqual(unsupported.clicks, ["reset"]);
});

test("runner succeeds only after all checkpoints and cleanup", async () => {
  const tab = fakeTab();
  const report = await runUiAcceptance(tab, manifest(), {timeoutMs: 100});
  assert.equal(report.passed, true);
  assert.equal(report.cleanup[0].passed, true);
  assert.deepEqual(tab.clicks, ["reset"]);
  assert.equal(report.schemaVersion, 2);
  assert.equal(report.appId, "physical");
  assert.equal(report.baseUrl, "https://example.test/azure");
  assert.match(report.manifestHash, /^[a-f0-9]{64}$/);
});

test("report binds exact manifest, including target app and assertions", async () => {
  const original = manifest();
  const changed = structuredClone(original);
  changed.steps[0].values[0].text = "wrong";
  const first = await runUiAcceptance(fakeTab(), original, {timeoutMs: 100});
  const second = await runUiAcceptance(fakeTab(), changed, {timeoutMs: 100});
  assert.notEqual(first.manifestHash, second.manifestHash);
  assert.equal(second.passed, false);
});

test("package reports bind the delivery plan and baseline as well as the frontend", async () => {
  const first = {...manifest(), packageHash: "c".repeat(64), deliveryPlanHash: "d".repeat(64), baselineHash: "e".repeat(64)};
  const second = {...first, deliveryPlanHash: "f".repeat(64)};
  const a = await runUiAcceptance(fakeTab(), first, {timeoutMs: 100});
  const b = await runUiAcceptance(fakeTab(), second, {timeoutMs: 100});
  assert.equal(a.passed, true);
  assert.equal(b.passed, true);
  assert.notEqual(a.manifestHash, b.manifestHash);
  assert.throws(() => validateManifest({...manifest(), packageHash: "c".repeat(64)}));
});

test("session limit stops immediately without clicks or a cleanup navigation", async () => {
  const tab = fakeTab();
  tab.playwright.getByText = text => ({isVisible: async () => text.includes("too many sessions")});
  let navigations = 0;
  tab.goto = async () => { navigations++; };
  const report = await runUiAcceptance(tab, manifest(), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.error, "qlik_session_limit");
  assert.deepEqual(report.steps, []);
  assert.deepEqual(report.cleanup, []);
  assert.deepEqual(tab.clicks, []);
  assert.equal(navigations, 0);
});

test("session limit on a different route stops before navigating", async () => {
  const tab = fakeTab();
  tab.playwright.evaluate = async () => "https://example.test/azure/qps/logout";
  tab.playwright.getByText = text => ({isVisible: async () => text.includes("too many sessions")});
  let navigations = 0;
  tab.goto = async () => { navigations++; };
  const report = await runUiAcceptance(tab, manifest(), {timeoutMs: 100});
  assert.equal(report.error, "qlik_session_limit");
  assert.equal(navigations, 0);
  assert.deepEqual(tab.clicks, []);
  assert.deepEqual(report.cleanup, []);
});

test("a signed-out or unrelated starting route never opens the app", async () => {
  for (const url of ["https://example.test/azure/qps/logout", href("nav__sheet__start").replace("/physical/", "/other/")]) {
    const tab = fakeTab();
    tab.playwright.evaluate = async () => url;
    let navigations = 0;
    tab.goto = async () => { navigations++; };
    const report = await runUiAcceptance(tab, manifest(), {timeoutMs: 100});
    assert.equal(report.error, "unauthorized_start_route");
    assert.equal(navigations, 0);
    assert.deepEqual(tab.clicks, []);
    assert.deepEqual(report.cleanup, []);
  }
});

test("an existing sheet in the authorized app can navigate to the start sheet", async () => {
  const tab = fakeTab();
  await tab.goto(href("nav__sheet__other"));
  const report = await runUiAcceptance(tab, manifest(), {timeoutMs: 100});
  assert.equal(report.passed, true);
});

test("a session limit during a step stops the rest of the suite and cleanup", async () => {
  const tab = fakeTab();
  let checks = 0;
  tab.playwright.getByText = text => ({
    isVisible: async () => text.includes("too many sessions") && ++checks > 2,
    waitFor: async () => {},
  });
  const report = await runUiAcceptance(tab, manifest(), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.error, "qlik_session_limit");
  assert.equal(report.steps[0].error, "qlik_session_limit");
  assert.deepEqual(report.cleanup, []);
  assert.deepEqual(tab.clicks, []);
});

test("a refusal after the last cleanup assertion prevents a passing report", async () => {
  const tab = fakeTab();
  let refused = false;
  tab.playwright.getByText = text => ({
    isVisible: async () => refused && text.includes("too many sessions"),
    waitFor: async () => {},
  });
  const report = await runUiAcceptance(tab, manifest(), {
    timeoutMs: 100,
    onCheckpoint: checkpoint => { if (checkpoint.step === "cleanup") refused = true; },
  });
  assert.equal(report.passed, false);
  assert.equal(report.error, "qlik_session_limit");
  assert.deepEqual(tab.clicks, ["reset"]);
});

test("reload waits for the Qlik loader before the next single click", async () => {
  const tab = fakeTab({reloadLoading: true});
  const m = manifest({steps: [step("reload", {reload: true}),
    step("go", {click: {id: id("go"), label: "Go", enabled: true}})]});
  const report = await runUiAcceptance(tab, m, {timeoutMs: 100});
  assert.equal(report.passed, true);
  assert.deepEqual(tab.clicks, ["go", "reset"]);
});

test("a failed final cleanup callback cannot produce an overall pass", async () => {
  const report = await runUiAcceptance(fakeTab(), manifest(), {timeoutMs: 100,
    onCheckpoint: result => {if (result.step === "cleanup") throw new Error("sensitive raw failure");}});
  assert.equal(report.passed, false);
  assert.equal(report.error, "ui_cleanup_failed");
  assert.ok(!JSON.stringify(report).includes("sensitive"));
});

test("changed values must differ before the click and match afterward", async () => {
  const click = {id: id("go"), label: "Go", enabled: true};
  const changed = {id: id("amount"), text: "999 private value", changed: true};
  const valid = manifest({steps: [step("change", {click, values: [changed]})]});
  const result = await runUiAcceptance(fakeTab({delayedEffect: true}), valid, {timeoutMs: 200});
  assert.equal(result.passed, true);
  const transient = await runUiAcceptance(fakeTab({revertAfter: 12}), valid,
    {timeoutMs: 200, absenceObservationMs: 100});
  assert.equal(transient.passed, false);
  assert.equal(transient.steps[0].error, "value_stability");
  assert.equal(transient.cleanup[0].passed, true);
  const unchanged = manifest({steps: [step("unchanged", {click, values: [{...changed, text: "102"}]})]});
  const tab = fakeTab();
  const failed = await runUiAcceptance(tab, unchanged, {timeoutMs: 100});
  assert.equal(failed.passed, false);
  assert.equal(failed.steps[0].error, "value_before");
  assert.ok(!tab.clicks.includes("go"));
  assert.equal(failed.cleanup[0].passed, true);
  assert.ok(!JSON.stringify(failed).includes("102"));
  for (const beforeValues of [[""], ["101", "102"]]) {
    const unstableTab = fakeTab({beforeValues});
    const unstable = await runUiAcceptance(unstableTab, valid, {timeoutMs: 100});
    assert.equal(unstable.passed, false);
    assert.equal(unstable.steps[0].error, "value_before");
    assert.ok(!unstableTab.clicks.includes("go"));
  }
  for (const invalid of [
    step("no_click", {values: [changed]}),
    step("disabled", {click: {...click, enabled: false}, values: [changed]}),
    step("bad_flag", {click, values: [{...changed, changed: false}]}),
  ]) assert.throws(() => validateManifest(manifest({steps: [invalid]})));
});

test("delayed disabled-click side effects fail before cleanup can mask them", async () => {
  const tab = fakeTab({buttonState: disabled, delayedEffect: true});
  const m = manifest({steps: [step("disabled", {click: {id: id("go"), label: "Go", enabled: false}})]});
  const report = await runUiAcceptance(tab, m, {timeoutMs: 100, disabledObservationMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "value_1");
  assert.equal(report.cleanup[0].passed, true);
  assert.deepEqual(tab.clicks, ["go", "reset"]);
  assert.ok(!JSON.stringify(report).includes("999"));
});

test("a wrong-app route during readiness prevents the tested button click", async () => {
  const tab = fakeTab({changeAppDuringRead: true});
  let navigations = 0;
  tab.goto = async () => { navigations++; };
  const m = manifest({steps: [step("go", {click: {id: id("go"), label: "Go", enabled: true}})]});
  const report = await runUiAcceptance(tab, m, {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.ok(!tab.clicks.includes("go"));
  assert.equal(report.error, "unauthorized_cleanup_route");
  assert.equal(navigations, 0);
  assert.deepEqual(report.cleanup, []);
});

test("an immediate disabled-click side effect cannot recover into a false pass", async () => {
  const tab = fakeTab({buttonState: disabled, transientEffect: true});
  const m = manifest({steps: [step("disabled", {click: {id: id("go"), label: "Go", enabled: false}})]});
  const report = await runUiAcceptance(tab, m, {timeoutMs: 100, disabledObservationMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "value_1");
  assert.equal(report.cleanup[0].passed, true);
});

test("an incorrect color or a translucent ancestor fails, with cleanup still executed", async () => {
  for (const [color, opaque] of [["#CC3333", true], ["#2255AA", false]]) {
    const tab = fakeTab({opaque});
    const m = manifest({steps: [step("color", {colors: [{id: id("amount"), part: "kpi_value", color, label: null}]})]});
    const report = await runUiAcceptance(tab, m, {timeoutMs: 100});
    assert.equal(report.passed, false);
    assert.equal(report.steps[0].error, "color_1");
    assert.equal(report.cleanup[0].passed, true);
    assert.deepEqual(tab.clicks, ["reset"]);
  }
});

test("KPI title color is verified on the object header before and after refresh", async () => {
  const color = {id: id("amount"), part: "kpi_title", color: "#234A7D", label: null};
  const m = manifest({steps: [step("initial", {colors: [color]}),
    step("refresh", {reload: true, colors: [color]})]});
  assert.throws(() => validateManifest(manifest({steps: [step("label", {
    colors: [{...color, label: "Wrong surface"}],
  })]})));

  const expectedSelector = `[id="${id("amount")}_title"] .qv-object-title .qv-object-title-text`;
  for (const [count, visible, afterRefreshColor] of [
    [1, true, "rgb(35, 74, 125)"], [1, true, "rgb(165, 66, 24)"], [0, false, null],
    [2, true, "rgb(35, 74, 125)"], [1, false, "rgb(35, 74, 125)"], [1, true, null],
  ]) {
    const tab = fakeTab();
    const originalLocator = tab.playwright.locator;
    const reload = tab.reload;
    let refreshed = false, titleReads = 0;
    tab.reload = async () => {
      refreshed = true;
      await reload();
    };
    tab.playwright.locator = selector => selector === expectedSelector ? {
      count: async () => refreshed ? count : 1,
      isVisible: async () => !refreshed || visible,
      evaluate: async (callback, part) => {
        assert.equal(callback, readOpaqueColor);
        assert.equal(part, "kpi_title");
        titleReads++;
        return refreshed ? afterRefreshColor : "rgb(35, 74, 125)";
      },
    } : originalLocator(selector);

    const result = await runUiAcceptance(tab, m, {timeoutMs: 100});
    const passes = count === 1 && visible && afterRefreshColor === "rgb(35, 74, 125)";
    assert.equal(result.steps[0].passed, true);
    assert.equal(result.passed, passes);
    assert.ok(titleReads >= 2);
    if (!passes) assert.equal(result.steps[1].error, "color_1");
    assert.equal(result.cleanup[0].passed, true);
    assert.deepEqual(tab.clicks, ["reset"]);
  }
});

test("malformed or cross-sheet manifests are rejected before browser access", async () => {
  const m = manifest();
  m.steps[0].values[0].id = "another__sheet__x__obj__value";
  assert.throws(() => validateManifest(m));
  await assert.rejects(runUiAcceptance(null, m));
  for (const baseUrl of ["http://example.test", "https://user:secret@example.test", "https://@example.test", "https://example.test/%2e%2e", "https://example.test/?x=1", "https://example.test/azure\u0000", "https://example.test/azure\u007f", "https://example.test/azure\u200b"]) {
    assert.throws(() => validateManifest(manifest({baseUrl})));
  }
});

const panel = id("panels"), guide = id("guide"), bridge = id("bridge");
const tabTarget = active => ({id: panel, label: active === guide ? "Guide" : "Bridge",
  activeId: active, inactiveIds: [active === guide ? bridge : guide]});
function nativeManifest(texts = []) {
  return manifest({steps: [step("bridge", {readyObject: panel, values: [], texts,
    selectTab: tabTarget(bridge), expectTab: tabTarget(bridge)})],
  cleanup: [step("guide", {readyObject: panel, values: [],
    selectTab: tabTarget(guide), expectTab: tabTarget(guide)})]});
}
function fakeNativeTab({switches = true, inactiveVisible = false, duplicate = false, overflow = false, errorTime = null, hiddenTab = false, menuLeak = false, menuAvailable = true, startup = false, tabRowVisible = true, containerVisible = true, lateTabRow = false, limitOnOpen = false, limitAfterMenuChecks = 0, limitAfterOptionWait = false, optionWaitFails = false} = {}) {
  let active = guide, url = href(start), menuOpen = false, refused = false;
  let tablistReads = 0, menuLimitChecks = 0;
  const clicks = [];
  const locator = (selector, target = null, kind = "content") => ({
    getByRole: (role, {name} = {}) => role === "tablist" ? locator(selector, null, "tablist") :
      role === "button" ? locator(selector, null, "menu") :
      locator(selector, name === "Guide" ? guide : bridge, "tab"),
    getByText: name => locator(selector, name === "Guide" ? guide : bridge, "option"),
    locator: child => {
      assert.equal(child, '[role="tab"][aria-selected="true"]');
      return locator(selector, active, "dismiss");
    },
    waitFor: async (opts) => {
      assert.equal(Object.hasOwn(opts, "timeoutMs"), false);
      assert.ok(Number.isInteger(opts.timeout) && opts.timeout > 0);
      if (kind === "option" && limitAfterOptionWait) {
        refused = true;
        if (optionWaitFails) throw new Error("option did not render");
      }
    },
    count: async () => duplicate ? 2 :
      kind === "tablist" && lateTabRow ? (++tablistReads >= 5 ? 1 : 0) :
      kind === "tablist" && !tabRowVisible ? 0 :
      kind === "menu" && !menuAvailable ? 0 :
      kind === "tab" && hiddenTab && target === bridge ? 0 :
      kind === "tab" && overflow && target !== active ? 0 :
      kind === "option" && (!menuOpen || hiddenTab && !menuLeak && target === bridge) ? 0 : 1,
    press: async () => {throw new Error("Native menu Escape must not be used");},
    isVisible: async () => selector === ".senseloader-block-ui" ? false :
      kind === "tablist" ? (tabRowVisible || lateTabRow && tablistReads >= 5) :
      selector.includes(panel) ? containerVisible : target !== null || selector.includes(active) || inactiveVisible,
    getAttribute: async () => target === active ? "true" : "false",
    innerText: async (opts) => {
      assert.equal(Object.hasOwn(opts, "timeoutMs"), false);
      assert.ok(Number.isInteger(opts.timeout) && opts.timeout > 0);
      return "Synthetic bridge contains 115 PRIVATE_SENTINEL";
    },
    click: async (opts) => {
      assert.equal(Object.hasOwn(opts, "timeoutMs"), false);
      assert.ok(Number.isInteger(opts.timeout) && opts.timeout > 0);
      if (kind === "menu") {assert.equal(startup, false); menuOpen = true; clicks.push("menu"); return;}
      if (kind === "dismiss") {assert.equal(target, active); menuOpen = false; return;}
      clicks.push(target); if (switches) active = target; menuOpen = false;
    },
  });
  return {clicks, get menuOpen() { return menuOpen; },
    dev: {logs: async () => errorTime === null ? [] :
      [{timestamp: new Date(errorTime).toISOString(), message: "PRIVATE_ERROR_SENTINEL"}]},
    playwright: {evaluate: async () => url, locator, getByRole: () => locator("native-list", null, "list"),
      getByText: text => ({waitFor: async (opts) => {
        const {state} = opts;
        assert.equal(Object.hasOwn(opts, "timeoutMs"), false);
        assert.ok(Number.isInteger(opts.timeout) && opts.timeout > 0);
        assert.equal(state, "hidden"); startup = false;
      },
        isVisible: async () => (["Opening the sheet", "Loading..."].includes(text) && startup) ||
          (text.includes("too many sessions") && (refused ||
           menuOpen && (limitOnOpen || limitAfterMenuChecks > 0 && ++menuLimitChecks >= limitAfterMenuChecks)))})},
    goto: async value => {url = value;},
    getAXState: async () => { observedTime += 5; }};
}
test("tab-row visibility requires a visible container and detects incorrect expectations", async () => {
  const check = visible => step("row", {readyObject: panel, values: [], tabRows: [{id: panel, visible}]});
  const hidden = manifest({steps: [check(false)], cleanup: [step("cleanup", {readyObject: panel, values: [],
    tabRows: [{id: panel, visible: false}]})]});
  assert.equal((await runUiAcceptance(fakeNativeTab({tabRowVisible: false}), hidden, {timeoutMs: 100})).passed, true);
  const late = await runUiAcceptance(fakeNativeTab({tabRowVisible: false, lateTabRow: true}), hidden,
    {timeoutMs: 100, absenceObservationMs: 100});
  assert.equal(late.passed, false);
  assert.equal(late.steps[0].error, "tab_row_1");
  const mismatch = await runUiAcceptance(fakeNativeTab(), hidden, {timeoutMs: 100});
  assert.equal(mismatch.passed, false);
  assert.equal(mismatch.steps[0].error, "tab_row_1");
  const absent = await runUiAcceptance(fakeNativeTab({tabRowVisible: false, containerVisible: false}), hidden, {timeoutMs: 100});
  assert.equal(absent.passed, false);
  const duplicate = manifest({steps: [step("duplicate", {tabRows: [{id: panel, visible: false}, {id: panel, visible: true}]})]});
  assert.throws(() => validateManifest(duplicate));
});
test("tab actions require active ARIA state and exclusive chart visibility", async () => {
  const tab = fakeNativeTab();
  const report = await runUiAcceptance(tab, nativeManifest([{id: bridge, text: "contains 115"}]), {timeoutMs: 100});
  assert.equal(report.passed, true);
  assert.deepEqual(tab.clicks, [bridge, guide]);
});
test("a tab click without an actual switch fails and still cleans up", async () => {
  const tab = fakeNativeTab({switches: false});
  const report = await runUiAcceptance(tab, nativeManifest(), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "active_tab");
  assert.equal(report.cleanup[0].passed, true);
});
test("inactive panel leakage and ambiguous native tab labels fail closed", async () => {
  for (const options of [{inactiveVisible: true}, {duplicate: true}]) {
    const report = await runUiAcceptance(fakeNativeTab(options), nativeManifest(), {timeoutMs: 100});
    assert.equal(report.passed, false);
  }
});
test("rendered text mismatch is reported without leaking observed content", async () => {
  const report = await runUiAcceptance(fakeNativeTab(), nativeManifest([{id: bridge, text: "wrong"}]), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "text_1");
  assert.equal(report.cleanup[0].passed, true);
  assert.ok(!JSON.stringify(report).includes("PRIVATE_SENTINEL"));
});
test("conflicting tab actions and cross-sheet panel IDs are rejected before browser access", () => {
  const combined = nativeManifest();
  combined.steps[0].reload = true;
  assert.throws(() => validateManifest(combined));
  const wrongSheet = nativeManifest();
  wrongSheet.steps[0].expectTab.activeId = "nav__sheet__other__obj__bridge";
  assert.throws(() => validateManifest(wrongSheet));
});

test("pinned engine IDs are accepted through the explicit sheetObjects map", () => {
  const pinnedSheet = "sheet-live-id", pinnedObj = "kpi-live-id";
  const sheetObjects = {[pinnedSheet]: [pinnedObj], "other-sheet-id": ["other-object-id"]};
  const pinned = manifest({
    startSheet: pinnedSheet,
    sheetObjects,
    steps: [step("check", {sheet: pinnedSheet, expectSheet: pinnedSheet,
      readyObject: pinnedObj, values: [{id: pinnedObj, text: "1"}]})],
    cleanup: [step("cleanup", {sheet: pinnedSheet, expectSheet: pinnedSheet,
      readyObject: pinnedObj, values: [{id: pinnedObj, text: "1"}], click: null})],
  });
  assert.doesNotThrow(() => validateManifest(pinned));
  const crossSheet = structuredClone(pinned);
  crossSheet.steps[0].values[0].id = "other-object-id";
  assert.throws(() => validateManifest(crossSheet));
  const unknownSheet = structuredClone(pinned);
  unknownSheet.startSheet = "missing-sheet-id";
  assert.throws(() => validateManifest(unknownSheet));
  assert.throws(() => validateManifest({...manifest(), sheetObjects: null}));
  assert.throws(() => validateManifest({...manifest(), sheetObjects: []}));
});


test("overflow tabs use the native menu once and preserve active-panel checks", async () => {
  const tab = fakeNativeTab({overflow: true});
  const report = await runUiAcceptance(tab, nativeManifest(), {timeoutMs: 100});
  assert.equal(report.passed, true);
  assert.deepEqual(tab.clicks, ["menu", bridge, "menu", guide]);
});
test("session refusal after opening an overflow menu prevents option clicks and cleanup", async () => {
  const tab = fakeNativeTab({overflow: true, limitOnOpen: true});
  const report = await runUiAcceptance(tab, nativeManifest(), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.deepEqual(tab.clicks, ["menu"]);
  assert.equal(report.steps[0].error, "qlik_session_limit");
  assert.deepEqual(report.cleanup, []);
});
test("session refusal while waiting for an overflow option prevents further clicks", async () => {
  const tab = fakeNativeTab({overflow: true, limitAfterOptionWait: true});
  const report = await runUiAcceptance(tab, nativeManifest(), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "qlik_session_limit");
  assert.equal(report.error, "qlik_session_limit");
  assert.deepEqual(tab.clicks, ["menu"]);
  assert.deepEqual(report.cleanup, []);
});
test("a menu readiness timeout records a visible Qlik refusal in the step", async () => {
  const tab = fakeNativeTab({overflow: true, limitAfterOptionWait: true, optionWaitFails: true});
  const report = await runUiAcceptance(tab, nativeManifest(), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "qlik_session_limit");
  assert.deepEqual(tab.clicks, ["menu"]);
  assert.deepEqual(report.cleanup, []);
});
test("new client errors fail acceptance without exposing error text", async () => {
  const report = await runUiAcceptance(fakeNativeTab({errorTime: Date.now() + 1000}), nativeManifest(), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "client_errors");
  assert.ok(!JSON.stringify(report).includes("PRIVATE_ERROR_SENTINEL"));
  const historical = await runUiAcceptance(fakeNativeTab({errorTime: 0}), nativeManifest(), {timeoutMs: 100});
  assert.equal(historical.passed, true);
});
test("a failed cleanup assertion does not prevent later cleanup actions", async () => {
  const tab = fakeNativeTab();
  const m = nativeManifest();
  m.cleanup.unshift(step("cleanup_text_failure", {readyObject: panel, values: [],
    texts: [{id: bridge, text: "deliberately absent"}]}));
  const report = await runUiAcceptance(tab, m, {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.cleanup.length, 2);
  assert.equal(report.cleanup[0].passed, false);
  assert.equal(report.cleanup[1].passed, true);
  assert.deepEqual(tab.clicks, [bridge, guide]);
});

function hiddenManifest() {
  return manifest({steps: [step("hidden", {readyObject: panel, values: [],
    expectTab: tabTarget(guide), hiddenTabs: [tabTarget(bridge)]})],
    cleanup: [step("cleanup_guide", {readyObject: panel, values: [],
      selectTab: tabTarget(guide), expectTab: tabTarget(guide)})]});
}
test("hidden tabs must be absent from both native tabs and overflow entries", async () => {
  const report = await runUiAcceptance(fakeNativeTab({hiddenTab: true}), hiddenManifest(), {timeoutMs: 100});
  assert.equal(report.passed, true);
});
test("session refusal during a hidden-tab menu check does not dismiss or navigate", async () => {
  const tab = fakeNativeTab({hiddenTab: true, limitAfterMenuChecks: 3});
  let navigations = 0;
  tab.goto = async () => { navigations++; };
  const report = await runUiAcceptance(tab, hiddenManifest(), {timeoutMs: 100, absenceObservationMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "qlik_session_limit");
  assert.deepEqual(tab.clicks, ["menu"]);
  assert.equal(tab.menuOpen, true);
  assert.equal(navigations, 0);
  assert.deepEqual(report.cleanup, []);
});
test("overflow checks wait until Qlik's sheet-opening indicators clear", async () => {
  const report = await runUiAcceptance(fakeNativeTab({hiddenTab: true, startup: true}), hiddenManifest(), {timeoutMs: 100});
  assert.equal(report.passed, true);
});
test("a hidden tab leaking into the menu fails and still runs cleanup", async () => {
  const report = await runUiAcceptance(fakeNativeTab({hiddenTab: true, menuLeak: true}), hiddenManifest(), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "hidden_tab_menu_1");
  assert.equal(report.cleanup[0].passed, true);
});
test("an ordinary overflowed tab cannot pass as a conditionally hidden tab", async () => {
  const report = await runUiAcceptance(fakeNativeTab({overflow: true}), hiddenManifest(), {timeoutMs: 100});
  assert.equal(report.passed, false);
  assert.equal(report.steps[0].error, "hidden_tab_menu_1");
});
test("active and hidden expectations for the same tab are rejected", () => {
  const m = hiddenManifest();
  m.steps[0].hiddenTabs = [tabTarget(guide)];
  assert.throws(() => validateManifest(m));
});

test("a hidden tab passes when Qlik omits the unnecessary overflow menu", async () => {
  const tab = fakeNativeTab({hiddenTab: true, menuAvailable: false});
  const report = await runUiAcceptance(tab, hiddenManifest(), {timeoutMs: 100});
  assert.equal(report.passed, true);
  assert.deepEqual(tab.clicks, [guide]);
});


test("text image checks require a visible matching background URL", async () => {
  const expected = "https://example.test/azure/content/Icons/reset.png";
  const m = manifest({steps: [step("text_image", {textImages: [{id: id("guide"), url: "/content/Icons/reset.png"}]})]});
  assert.equal((await runUiAcceptance(fakeTab(), m, {timeoutMs: 100})).passed, true);
  assert.equal((await runUiAcceptance(fakeTab({backgroundImage: "none"}), m, {timeoutMs: 100})).passed, false);
  assert.throws(() => validateManifest(manifest({steps: [step("bad", {textImages: [{id: id("guide"), url: "/content/Icons/.."}]})]})));
  const old = globalThis.getComputedStyle;
  globalThis.getComputedStyle = node => node.style;
  try {
    const style = {visibility: "visible", display: "block", opacity: "1", backgroundImage: "none"};
    const root = {style, parentElement: null, getClientRects: () => [{}]};
    const child = {style: {...style, backgroundImage: `url("${expected}")`}, parentElement: root, getClientRects: () => [{}]};
    root.querySelectorAll = () => [child];
    assert.equal(visibleBackgroundUrl(root, expected), true);
    child.style.visibility = "hidden";
    assert.equal(visibleBackgroundUrl(root, expected), false);
    child.style.visibility = "visible";
    assert.equal(visibleBackgroundUrl(root, "https://elsewhere.test/azure/content/Icons/reset.png"), false);
    const parent = {style: {...style, opacity: "0"}, parentElement: null};
    root.parentElement = parent;
    assert.equal(visibleBackgroundUrl(root, expected), false);
    parent.style.opacity = "1";
    parent.style.visibility = "collapse";
    assert.equal(visibleBackgroundUrl(root, expected), false);
    parent.style.visibility = "visible";
    assert.equal(visibleBackgroundUrl(root, expected), true);
    assert.equal(visibleButtonBackground(child), `url("${expected}")`);
    parent.style.opacity = "0";
    assert.equal(visibleButtonBackground(child), null);
  } finally {
    if (old === undefined) delete globalThis.getComputedStyle;
    else globalThis.getComputedStyle = old;
  }
});
