// Trusted local driver for `qlix dsl ui-run`; never use a shared tab.
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { isAbsolute } from "node:path";

const require = createRequire(import.meta.url);
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;
const sheetRoute = /^[A-Za-z_][A-Za-z0-9_-]*\/state\/analysis$/;

export function bindDriver(target, config) {
  const { baseUrl, appId, cdpPort, targetId } = config;
  if (typeof baseUrl !== "string" || typeof appId !== "string" ||
      baseUrl !== target.baseUrl || appId !== target.appId || !uuid.test(appId) ||
      !Number.isInteger(cdpPort) || cdpPort < 1 || cdpPort > 65535 ||
      typeof targetId !== "string" || !/^[0-9A-Fa-f]{32}$/.test(targetId)) {
    throw new Error("Driver configuration does not match the manifest or local CDP target");
  }
  const endpoint = new URL(baseUrl);
  if (endpoint.protocol !== "https:" || endpoint.username || endpoint.password ||
      baseUrl !== `${endpoint.origin}${endpoint.pathname.replace(/\/$/, "")}`) {
    throw new Error("Use the canonical HTTPS proxy base URL");
  }
  const prefix = `${endpoint.pathname.replace(/\/$/, "")}/sense/app/${appId}/sheet/`;
  const requireSheet = value => {
    const url = new URL(value);
    if (url.origin !== endpoint.origin || url.username || url.password || url.search || url.hash ||
        !url.pathname.startsWith(prefix) || !sheetRoute.test(url.pathname.slice(prefix.length))) {
      throw new Error("Driver requires an analysis sheet on the configured app");
    }
  };
  const isSheet = value => {
    try { requireSheet(value); return true; }
    catch { return false; }
  };
  return { cdpUrl: `http://127.0.0.1:${cdpPort}`, targetId, requireSheet, isSheet };
}

async function selectTab(browser, targetId, isSheet) {
  const matches = [];
  for (const context of browser.contexts()) {
    for (const page of context.pages()) {
      if (!isSheet(page.url())) continue;
      const session = await context.newCDPSession(page);
      try {
        const { targetInfo } = await session.send("Target.getTargetInfo");
        if (targetInfo.targetId === targetId) matches.push(page);
      } finally {
        await session.detach();
      }
    }
  }
  if (matches.length !== 1) throw new Error("Expected exactly one configured CDP tab");
  return matches[0];
}

export async function runWithCdp(chromium, config, target, run) {
  const { cdpUrl, targetId, requireSheet, isSheet } = bindDriver(target, config);
  const browser = await chromium.connectOverCDP(cdpUrl, { timeout: 5000 });
  try {
    const page = await selectTab(browser, targetId, isSheet);
    requireSheet(page.url());
    // Only timestamps are retained; saturate at the runner's fail-closed limit.
    const errors = [];
    const record = () => {
      if (errors.length < 100) errors.push({ timestamp: new Date().toISOString() });
    };
    const onConsole = message => { if (message.type() === "error") record(); };
    page.on("console", onConsole);
    page.on("pageerror", record);
    try {
      await run({
        playwright: {
          evaluate: page.evaluate.bind(page),
          getByRole: page.getByRole.bind(page),
          getByText: page.getByText.bind(page),
          locator: page.locator.bind(page),
        },
        async goto(url) {
          requireSheet(page.url());
          requireSheet(url);
          await page.goto(url, { waitUntil: "domcontentloaded", timeout: 25000 });
          requireSheet(page.url());
        },
        async reload() {
          requireSheet(page.url());
          await page.reload({ waitUntil: "domcontentloaded", timeout: 25000 });
          requireSheet(page.url());
        },
        // qlix uses this hook only as a poll delay; no AX snapshot is collected.
        async getAXState() {
          requireSheet(page.url());
          await page.waitForTimeout(150);
        },
        dev: { logs: async () => errors.slice() },
      });
    } finally {
      page.off("console", onConsole);
      page.off("pageerror", record);
    }
  } finally {
    // Playwright disconnects this CDP client; don't close the existing tab/context.
    await browser.close();
  }
}

export async function withTab(target, run) {
  const configPath = process.env.QLIX_CDP_CONFIG;
  const modulePath = process.env.QLIX_PLAYWRIGHT_MODULE;
  if (!configPath || !isAbsolute(configPath) || !modulePath || !isAbsolute(modulePath)) {
    throw new Error("Set QLIX_CDP_CONFIG and QLIX_PLAYWRIGHT_MODULE to trusted absolute paths");
  }
  const config = JSON.parse(await readFile(configPath, "utf8"));
  bindDriver(target, config);
  await runWithCdp(require(modulePath).chromium, config, target, run);
}
