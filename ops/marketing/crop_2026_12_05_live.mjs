import { chromium } from 'playwright';

const out = 'C:/Users/hkhan/evalops/ops/marketing/artifacts';

const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1200, height: 1600 }, deviceScaleFactor: 2 });
await page.goto('https://arxiv.org/html/2612.05657v1', { waitUntil: 'load', timeout: 60000 });
await page.waitForTimeout(3000);

const fig = page.locator('figure', { hasText: 'No success-rate gap is statistically detectable' }).first();
await fig.waitFor({ state: 'visible', timeout: 20000 });
await fig.scrollIntoViewIfNeeded();
await page.waitForTimeout(2500);

const imgs = await fig.locator('img').count();
const loaded = await fig.locator('img').evaluateAll(els => els.map(e => ({ src: e.currentSrc || e.src, w: e.naturalWidth, h: e.naturalHeight })));
console.log('img count:', imgs, JSON.stringify(loaded).slice(0, 300));

const box = await fig.boundingBox();
console.log('box:', JSON.stringify(box));
await fig.screenshot({ path: `${out}/2026-12-05-draft-01-harnesstax-fig1.png` });
await browser.close();
console.log('done');
