// Final crop of §3's "Three changes ... 237 ... held up" sentences.
// Line boxes are flush, so any fractional padding slices a neighbouring line.
// Instead expand by whole line boxes: the clip edges then land on line-box
// boundaries and every visible line is complete.
import { chromium } from 'playwright';

const out = 'C:/Users/hkhan/evalops-wt/mkt-drafts-2026-12-08/ops/marketing/artifacts';
const CSS = `
  html, body { background:#ffffff !important; color:#111111 !important; }
  body, p, span, div, td, th, li, tr, table, section, figure, figcaption,
  h1,h2,h3,h4,h5,h6, cite { color:#111111 !important; background-color:transparent !important; }
  a { color:#0b4bd6 !important; }
`;

const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1000, height: 1600 }, deviceScaleFactor: 2 });
await page.goto('https://arxiv.org/html/2610.24206v2', { waitUntil: 'load', timeout: 60000 });
await page.addStyleTag({ content: CSS });
await page.waitForTimeout(1200);

await page.evaluate(() => {
  const p = [...document.querySelectorAll('p')].find(el =>
    el.textContent.includes('only 237 of which held up with GitHub blocked'));
  const walker = document.createTreeWalker(p, NodeFilter.SHOW_TEXT);
  let n; const nodes = [];
  while ((n = walker.nextNode())) nodes.push(n);
  const hit = nodes.find(node => node.nodeValue.includes('Three changes applied to every task'));
  const probe = document.createRange();
  probe.setStart(hit, hit.nodeValue.indexOf('Three changes applied to every task'));
  probe.setEnd(hit, probe.startOffset + 1);
  window.scrollTo(0, Math.max(0, probe.getBoundingClientRect().top + window.scrollY - 260));
});
await page.waitForTimeout(500);

const box = await page.evaluate(() => {
  const p = [...document.querySelectorAll('p')].find(el =>
    el.textContent.includes('only 237 of which held up with GitHub blocked'));
  const walker = document.createTreeWalker(p, NodeFilter.SHOW_TEXT);
  let n; const nodes = [];
  while ((n = walker.nextNode())) nodes.push(n);
  const locate = (needle) => nodes.map(node => ({ node, i: node.nodeValue.indexOf(needle) })).find(x => x.i >= 0);
  const a = locate('Three changes applied to every task');
  const b = locate('The result kept all 731 tasks.');
  if (!a || !b) return null;
  const range = document.createRange();
  range.setStart(a.node, a.i);
  range.setEnd(b.node, b.i + 'The result kept all 731 tasks.'.length);
  const rects = [...range.getClientRects()];
  const top = Math.min(...rects.map(r => r.top));
  const bottom = Math.max(...rects.map(r => r.bottom));
  const left = Math.min(...rects.map(r => r.left));
  const right = Math.max(...rects.map(r => r.right));
  const lineH = rects[0].height;
  // grow by one whole line each way so edges land on line-box boundaries
  return { x: left, y: top - lineH, w: right - left, h: (bottom - top) + 2 * lineH, lineH, lines: rects.length };
});

console.log('box:', JSON.stringify(box));
if (!box) { await browser.close(); throw new Error('range not found'); }

await page.screenshot({
  path: `${out}/2026-12-08-draft-01-network.png`,
  clip: { x: Math.max(0, box.x - 12), y: Math.max(0, box.y), width: box.w + 24, height: box.h },
});
await browser.close();
console.log('done');
