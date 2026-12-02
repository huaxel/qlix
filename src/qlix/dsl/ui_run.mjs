import { readFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";
import { runUiAcceptance, validateManifest } from "./frontend_ui_acceptance.mjs";

try {
  const [manifestPath, driverPath] = process.argv.slice(2);
  const manifest = validateManifest(JSON.parse(await readFile(manifestPath, "utf8")));
  const { withTab } = await import(pathToFileURL(driverPath).href);
  if (typeof withTab !== "function") throw new Error("Missing driver entry point");
  // The driver owns the authenticated tab and cleanup. It cannot supply the report.
  let run;
  await withTab(Object.freeze({baseUrl: manifest.baseUrl, appId: manifest.appId}), tab => {
    if (run) throw new Error("Driver attempted a second run");
    run = runUiAcceptance(tab, manifest);
    return run;
  });
  if (!run) throw new Error("Driver did not provide a tab");
  process.stdout.write(JSON.stringify(await run));
} catch {
  // Driver diagnostics may include page content or credentials; do not emit them.
  process.exitCode = 1;
}
