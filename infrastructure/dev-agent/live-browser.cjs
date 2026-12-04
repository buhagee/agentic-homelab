// The project owns the Playwright version and matching browser.
const { createRequire } = require('node:module');
const path = require('node:path');
const repl = require('node:repl');

async function main() {
  const projectRequire = createRequire(path.join(process.cwd(), 'package.json'));
  const { chromium } = projectRequire('playwright');
  const channel = process.argv[2] === 'chrome' ? 'chrome' : undefined;
  const browser = await chromium.launch({ channel, headless: false, chromiumSandbox: true });
  try {
    const page = await browser.newPage();
    console.log('Browser ready. Use page and browser at the prompt. Type .exit to finish.');
    const shell = repl.start({ prompt: 'browser> ' });
    Object.assign(shell.context, { page, browser });
    browser.on('disconnected', () => shell.close());
    process.once('SIGTERM', () => shell.close());
    await new Promise(resolve => shell.once('exit', resolve));
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
