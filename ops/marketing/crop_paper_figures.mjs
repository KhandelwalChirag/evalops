import { chromium } from 'playwright';

const work = 'C:/Users/hkhan/AppData/Local/hermes/profiles/marketeer/cache/scratch';
const out  = 'C:/Users/hkhan/evalops/ops/marketing/artifacts';

const LIGHT = `
  html, body { background:#ffffff !important; color:#111111 !important; }
  body, p, span, div, td, th, li, tr, table, section, figure, figcaption,
  h1,h2,h3,h4,h5,h6 { color:#111111 !important; background-color:transparent !important; }
  a { color:#0b4bd6 !important; }
  body { background:#ffffff !important; }
`;

const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1000, height: 1600 }, deviceScaleFactor: 2 });

async function setup(file) {
  await page.goto('file:///' + work + '/' + file, { waitUntil: 'load' });
  await page.addStyleTag({ content: LIGHT });
  await page.waitForTimeout(600);
}

// --- draft 1: the Grading paragraph in section 3.5
await setup('2610.24206.html');
const p1 = page.locator('p', { hasText: 'replaces python3 with a script printing PASSED' }).first();
await p1.waitFor({ state: 'visible' });
await p1.scrollIntoViewIfNeeded();
console.log('draft1 text:', (await p1.innerText()).slice(0, 90));
await p1.screenshot({ path: `${out}/2026-12-04-draft-01-grading.png` });

// --- draft 2: Table 5 figure
await setup('2609.17394.html');
const fig = page.locator('figure.ltx_table', { hasText: 'Descriptive tiers of the SWE-bench Verified' }).first();
await fig.waitFor({ state: 'visible' });
await fig.scrollIntoViewIfNeeded();
console.log('draft2 text:', (await fig.innerText()).replace(/\s+/g, ' ').slice(0, 160));
await fig.screenshot({ path: `${out}/2026-12-04-draft-02-table5.png` });

await browser.close();
console.log('done');
