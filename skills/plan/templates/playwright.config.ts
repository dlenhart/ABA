// Acceptance runner configuration, written when the app was planned. Agents can't change it: it
// fixes how the acceptance tests run and report, whoever writes them.
// Run it with: npx playwright test -c tests/acceptance
import { defineConfig } from '@playwright/test';

// Set by ABA's final pass to the packaged app (docker compose). The tests then use it and this
// configuration starts no app of its own, so the packaged app is what gets tested.
const appUrl = process.env.ABA_APP_URL;
const localUrl = 'http://127.0.0.1:{{APP_PORT}}';

export default defineConfig({
  testDir: '.',
  // Playwright's default file names: QA's tests are `*.spec.ts` or `*.test.ts` in tests/acceptance/<item>/.
  testMatch: ['**/*.spec.ts', '**/*.test.ts'],
  // This folder is read-only in the workbench; results, traces, and screenshots go to /tmp.
  outputDir: '/tmp/aba-playwright',
  // ABA reads the JUnit report to decide whether each scenario passed; 'line' prints failures, which
  // is what the coder sees when a run fails.
  reporter: [['line'], ['junit', { outputFile: process.env.ABA_REPORT_PATH }]],
  use: { baseURL: appUrl ?? localUrl },
  webServer: appUrl ? undefined : {
    command: '{{START_COMMAND}}',
    // Ready when the port accepts connections: an API may answer 404 at `/`, which a `url` check
    // would wait on until it times out.
    port: {{APP_PORT}},
    // Plan commands run from the repo root, and so does the app.
    cwd: process.cwd(),
    reuseExistingServer: false,
    timeout: 120_000,
  },
});
