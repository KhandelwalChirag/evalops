"""Static dashboard for evalops runs — zero dependencies.

`evalops site` turns a runs directory into a self-contained website:

    site/
      index.html                  # aggregate dashboard + run table
      style.css
      site.json                   # machine-readable index
      runs/<run_id>/index.html    # score, trials, audit, evidence
      runs/<run_id>/events.html   # full event log, rendered
      runs/<run_id>/artifact-*.html
      runs/<run_id>/raw/<sha>     # downloadable text/binary artifacts
      runs/<run_id>/report.md
      runs/<run_id>/manifest.json

`evalops serve` builds the site and serves it locally for viewing.

Everything is escaped; no JavaScript beyond a local run filter; no network.
"""

from __future__ import annotations

import html
import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from evalops.core.hashing import sha256_file
from evalops.report.compare import load_test_results

STYLE = """
@property --p { syntax: "<number>"; inherits: false; initial-value: 0; }
:root {
  color-scheme: dark;
  --bg:#050607; --bg-2:#080b09; --panel:rgba(255,255,255,.028);
  --panel-2:rgba(255,255,255,.045); --text:#f1f5f2; --muted:#98a39c;
  --dim:#626d66; --line:rgba(255,255,255,.085); --line-2:rgba(255,255,255,.15);
  --mint:#7cf5c7; --mint-2:#34d399; --mint-soft:rgba(124,245,199,.10);
  --ice:#9cc7ff; --amber:#ffc66d; --red:#ff8491;
  --font:"Inter",system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  --serif:"Instrument Serif","Times New Roman",Times,serif;
  --mono:ui-monospace,"SFMono-Regular","Cascadia Code",Menlo,Consolas,monospace;
  --ease:cubic-bezier(.16,1,.3,1);
}
@font-face { font-family:"Inter"; font-style:normal; font-weight:100 900;
  font-display:swap; src:url("fonts/inter.woff2") format("woff2"); }
@font-face { font-family:"Instrument Serif"; font-style:italic; font-weight:400;
  font-display:swap; src:url("fonts/instrument-serif-italic.woff2") format("woff2"); }
*,*::before,*::after { box-sizing:border-box; margin:0; padding:0; }
html { scroll-behavior:smooth; -webkit-text-size-adjust:100%; }
body {
  margin:0; min-height:100vh; background:var(--bg); color:var(--text);
  font-family:var(--font); font-size:14.5px; line-height:1.65;
  -webkit-font-smoothing:antialiased; -moz-osx-font-smoothing:grayscale;
}
body::before {
  content:""; position:fixed; inset:0; z-index:-1; pointer-events:none;
  background:
    radial-gradient(52% 40% at 12% -2%, rgba(52,211,153,.09), transparent 62%),
    radial-gradient(46% 38% at 92% 4%, rgba(90,130,200,.08), transparent 60%),
    radial-gradient(60% 46% at 50% 110%, rgba(24,58,46,.16), transparent 68%);
}
body::after {
  content:""; position:fixed; inset:0; z-index:-1; pointer-events:none;
  background-image:linear-gradient(rgba(255,255,255,.02) 1px,transparent 1px),
    linear-gradient(90deg,rgba(255,255,255,.02) 1px,transparent 1px);
  background-size:72px 72px;
  mask-image:radial-gradient(75% 58% at 50% 0%,#000,transparent 78%);
  -webkit-mask-image:radial-gradient(75% 58% at 50% 0%,#000,transparent 78%);
}
a { color:inherit; text-decoration:none; }
button { font:inherit; color:inherit; background:none; border:0; cursor:pointer; }
::selection { background:rgba(124,245,199,.22); color:#fff; }
:focus-visible { outline:2px solid var(--mint); outline-offset:3px; border-radius:4px; }
.mono,code,pre { font-family:var(--mono); }
code { color:var(--mint); font-size:.92em; }
main.site-main { position:relative; max-width:1280px; margin:0 auto; padding:44px 24px 80px; }
h1,h2,h3 { font-weight:550; letter-spacing:-.04em; line-height:1.1; }
h1 { font-size:clamp(32px,3.2vw,46px); }
h2 { font-size:18px; letter-spacing:-.02em; }
h3 { font-size:15px; letter-spacing:-.02em; }
p { color:var(--muted); }
.muted { color:var(--dim); }
.pass,.ok { color:var(--mint); }
.fail,.bad { color:var(--red); }
.warn-line { color:var(--amber); }
.eyebrow {
  display:inline-flex; align-items:center; gap:8px;
  font-family:var(--mono); font-size:11px; letter-spacing:.12em;
  text-transform:uppercase; color:var(--mint);
}
.eyebrow::before { content:""; width:5px; height:5px; border-radius:50%;
  background:var(--mint); box-shadow:0 0 9px var(--mint); }
.kicker { display:inline-flex; align-items:center; gap:9px; font-family:var(--mono);
  font-size:11px; letter-spacing:.11em; text-transform:uppercase; color:var(--muted); }
.kicker::before { content:""; width:24px; height:1px; background:var(--line-2); }

/* ---------------------------------------------------------------- top nav */
.topnav {
  position:sticky; top:0; z-index:50; display:flex; align-items:center;
  justify-content:space-between; gap:24px; height:60px; padding:0 24px;
  border-bottom:1px solid var(--line);
  background:rgba(5,6,7,.72); backdrop-filter:blur(18px) saturate(1.4);
  -webkit-backdrop-filter:blur(18px) saturate(1.4);
}
.brand { display:inline-flex; align-items:center; gap:9px; color:var(--text);
  font-size:15px; font-weight:650; letter-spacing:-.035em; white-space:nowrap; }
.brand-mark { display:grid; place-items:center; width:23px; height:23px;
  border:1px solid rgba(124,245,199,.36); border-radius:6px;
  background:rgba(124,245,199,.07); color:var(--mint); }
.brand-mark svg { width:12px; height:12px; }
.brand-suffix { color:var(--dim); font-weight:450; }
.nav-links { display:flex; align-items:center; gap:4px; }
.nav-links a { position:relative; padding:7px 11px; border-radius:6px;
  font-size:13px; color:var(--muted); transition:color .25s ease,background .25s ease; }
.nav-links a:hover { color:var(--text); background:rgba(255,255,255,.04); }
.nav-links a.active { color:var(--text); }
.nav-links a.active::after { content:""; position:absolute; left:11px; right:11px;
  bottom:1px; height:1px; background:var(--mint); }
.nav-tag { display:inline-flex; align-items:center; gap:6px; font-family:var(--mono);
  font-size:10px; letter-spacing:.08em; text-transform:uppercase; color:var(--dim); }
.nav-tag i { width:5px; height:5px; border-radius:50%; background:var(--mint);
  box-shadow:0 0 0 0 rgba(124,245,199,.45); animation:ping 2.4s ease-out infinite; }
@keyframes ping { 0%{box-shadow:0 0 0 0 rgba(124,245,199,.4)} 70%{box-shadow:0 0 0 6px rgba(124,245,199,0)} 100%{box-shadow:0 0 0 0 rgba(124,245,199,0)} }

/* ---------------------------------------------------------------- page head */
.page-head { display:flex; align-items:flex-end; justify-content:space-between;
  gap:32px; margin-bottom:28px; animation:rise .8s var(--ease) both; }
.page-head h1 { margin:10px 0 8px; }
.page-sub { max-width:74ch; font-size:15.5px; line-height:1.65; color:var(--muted); }
.page-sub .sep { color:var(--dim); padding:0 6px; }
.page-actions { display:flex; gap:8px; flex:none; padding-bottom:4px; }
@keyframes rise { from{opacity:0;transform:translateY(18px)} to{opacity:1;transform:none} }

/* ---------------------------------------------------------------- buttons */
.btn { display:inline-flex; align-items:center; justify-content:center; gap:7px;
  height:36px; padding:0 15px; border-radius:7px; font-size:13px; font-weight:550;
  letter-spacing:-.01em; white-space:nowrap; border:1px solid transparent;
  transition:transform .3s var(--ease),border-color .3s ease,background .3s ease,box-shadow .3s ease; }
.btn svg { width:12px; height:12px; }
.btn-solid { background:linear-gradient(180deg,#fff,#dcefe6); color:#06110b;
  border-color:rgba(255,255,255,.9); box-shadow:inset 0 1px 0 #fff; }
.btn-solid:hover { transform:translateY(-1px); box-shadow:inset 0 1px 0 #fff,0 10px 28px rgba(124,245,199,.2); }
.btn-ghost { border-color:var(--line-2); color:var(--text); background:rgba(255,255,255,.025); }
.btn-ghost:hover { border-color:rgba(255,255,255,.3); background:rgba(255,255,255,.055); transform:translateY(-1px); }
.btn-sm { height:31px; padding:0 11px; font-size:11.5px; }

/* ---------------------------------------------------------------- KPI cards */
.kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(148px,1fr));
  gap:9px; margin:0 0 24px; }
.kpi { position:relative; overflow:hidden; padding:14px 15px 13px;
  border:1px solid var(--line); border-radius:10px;
  background:linear-gradient(160deg,rgba(255,255,255,.04),rgba(255,255,255,.012));
  animation:rise .8s var(--ease) both; animation-delay:calc(var(--i,0)*40ms); }
.kpi::after { content:""; position:absolute; right:-20px; top:-30px; width:80px; height:80px;
  border-radius:50%; background:radial-gradient(circle,rgba(124,245,199,.08),transparent 70%); pointer-events:none; }
.kpi-top { display:flex; align-items:center; justify-content:space-between; gap:8px; }
.kpi-label { font-family:var(--mono); font-size:10px; letter-spacing:.07em;
  text-transform:uppercase; color:var(--muted); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.kpi-icon { display:grid; place-items:center; width:21px; height:21px; border:1px solid var(--line);
  border-radius:5px; color:var(--mint); background:rgba(124,245,199,.045); flex:none; }
.kpi-icon svg { width:11px; height:11px; }
.kpi-value { margin-top:8px; font-size:25px; font-weight:550; line-height:1;
  letter-spacing:-.045em; color:var(--text); font-variant-numeric:tabular-nums; }
.kpi-hint { margin-top:5px; font-size:11.5px; color:var(--muted); line-height:1.45; }

/* ---------------------------------------------------------------- panels */
.panel { position:relative; margin:16px 0; border:1px solid var(--line);
  border-radius:12px; background:rgba(255,255,255,.018); overflow:hidden; }
.panel-head { display:flex; align-items:center; justify-content:space-between;
  gap:18px; padding:15px 17px; border-bottom:1px solid var(--line); }
.panel-head h2 { color:var(--text); }
.panel-head p { margin-top:3px; font-size:13px; color:var(--muted); }
.panel-head .count { display:inline-flex; align-items:center; gap:5px; flex:none;
  padding:3px 8px; border:1px solid var(--line); border-radius:999px;
  font-family:var(--mono); font-size:10.5px; color:var(--muted); }
.panel-body { padding:16px 17px; }
.toolbar { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between;
  gap:10px; padding:12px 17px; border-bottom:1px solid var(--line); background:rgba(0,0,0,.12); }
.search { display:flex; align-items:center; gap:8px; flex:1; max-width:390px;
  padding:0 10px; height:32px; border:1px solid var(--line); border-radius:7px;
  background:rgba(0,0,0,.24); transition:border-color .25s ease; }
.search:focus-within { border-color:rgba(124,245,199,.4); }
.search svg { width:12px; height:12px; color:var(--dim); flex:none; }
.search input { width:100%; border:0; outline:0; background:transparent;
  color:var(--text); font:12.5px var(--mono); }
.search input::placeholder { color:var(--dim); }
.toolbar .hint { font-family:var(--mono); font-size:10.5px; color:var(--muted); }
.table-wrap { overflow-x:auto; }
table { width:100%; border-collapse:collapse; }
thead th { padding:10px 13px; text-align:left; font-family:var(--mono);
  font-size:10px; letter-spacing:.07em; text-transform:uppercase; color:var(--muted);
  font-weight:500; border-bottom:1px solid var(--line); white-space:nowrap;
  background:rgba(0,0,0,.12); }
tbody td { padding:12px 13px; border-bottom:1px solid rgba(255,255,255,.045);
  vertical-align:middle; color:var(--muted); font-size:13px; line-height:1.55; }
tbody tr:last-child td { border-bottom:0; }
tbody tr { transition:background .25s ease; }
tbody tr:hover { background:rgba(255,255,255,.026); }
thead th[data-sort] { cursor:pointer; user-select:none; }
thead th[data-sort]:hover { color:var(--muted); }
thead th[data-sort]::after { content:"↕"; margin-left:5px; opacity:.35; font-size:8px; }
thead th[data-sort][data-order="asc"]::after { content:"↑"; opacity:.9; color:var(--mint); }
thead th[data-sort][data-order="desc"]::after { content:"↓"; opacity:.9; color:var(--mint); }
.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
th.num { text-align:right; }
tbody td a { color:var(--text); }
tbody td a:hover { color:var(--mint); }
.cell-main { display:flex; flex-direction:column; gap:2px; min-width:0; }
.cell-main b, .cell-main strong { font-family:var(--mono); font-size:12.5px;
  font-weight:500; color:var(--text); letter-spacing:-.01em; line-height:1.45; }
.cell-main small { font-family:var(--mono); font-size:10.5px; color:var(--muted); }
.cell-muted { font-family:var(--mono); font-size:11px; color:var(--muted); white-space:nowrap; }
.chip { display:inline-flex; align-items:center; gap:5px; padding:2px 6px;
  border-radius:4px; font-family:var(--mono); font-size:9.5px; letter-spacing:.04em;
  text-transform:uppercase; border:1px solid var(--line); color:var(--muted);
  white-space:nowrap; }
.chip.pass { color:var(--mint); border-color:rgba(124,245,199,.26); background:rgba(124,245,199,.07); }
.chip.fail { color:var(--red); border-color:rgba(255,132,145,.24); background:rgba(255,132,145,.06); }
.chip.warn { color:var(--amber); border-color:rgba(255,198,109,.24); background:rgba(255,198,109,.06); }
.chip.info { color:var(--ice); border-color:rgba(156,199,255,.22); background:rgba(156,199,255,.06); }
.badge { display:inline-flex; align-items:center; gap:5px; padding:2px 7px;
  border-radius:999px; font-family:var(--mono); font-size:9.5px; letter-spacing:.04em;
  text-transform:uppercase; border:1px solid var(--line); white-space:nowrap; }
.badge::before { content:""; width:4px; height:4px; border-radius:50%; background:currentColor; }
.badge.ok { color:var(--mint); border-color:rgba(124,245,199,.28); background:rgba(124,245,199,.07); }
.badge.bad { color:var(--red); border-color:rgba(255,132,145,.25); background:rgba(255,132,145,.06); }
.badge.info { color:var(--ice); border-color:rgba(156,199,255,.22); background:rgba(156,199,255,.06); }
.scorebar { width:82px; height:3px; border-radius:3px; background:rgba(255,255,255,.08); overflow:hidden; }
.scorebar i { display:block; height:100%; width:0; border-radius:3px;
  background:linear-gradient(90deg,rgba(124,245,199,.5),var(--mint));
  transition:width 1s var(--ease); }
.score-cell { display:flex; align-items:center; gap:7px; }
.score-cell span { font-family:var(--mono); font-size:11px; color:var(--muted); white-space:nowrap; }
.rank { font-family:var(--serif); font-style:italic; font-size:16px; color:var(--dim); }

/* ---------------------------------------------------------------- callout */
.callout { display:flex; gap:11px; padding:13px 15px; margin:16px 0;
  border:1px solid rgba(255,198,109,.18); border-radius:9px;
  background:linear-gradient(120deg,rgba(255,198,109,.055),rgba(255,198,109,.015)); }
.callout svg { flex:none; width:14px; height:14px; margin-top:2px; color:var(--amber); }
.callout p { font-size:13.5px; line-height:1.65; color:var(--muted); }
.callout strong { color:var(--text); font-weight:550; }
.callout.good { border-color:rgba(124,245,199,.18);
  background:linear-gradient(120deg,rgba(124,245,199,.055),rgba(124,245,199,.015)); }
.callout.good svg { color:var(--mint); }

/* ---------------------------------------------------------------- run page */
.breadcrumb { display:flex; align-items:center; gap:7px; font-family:var(--mono);
  font-size:10.5px; letter-spacing:.06em; text-transform:uppercase; color:var(--muted); }
.breadcrumb a { color:var(--muted); }
.breadcrumb a:hover { color:var(--mint); }
.breadcrumb span { color:var(--dim); }
.run-title { display:flex; flex-wrap:wrap; align-items:center; gap:10px; margin:9px 0 7px; }
.run-title h1 { font-size:clamp(26px,2.8vw,36px); }
.run-meta { display:flex; flex-wrap:wrap; gap:6px 14px; font-family:var(--mono);
  font-size:11px; color:var(--muted); }
.run-meta b { color:var(--muted); font-weight:450; }
.run-links { display:flex; flex-wrap:wrap; gap:6px; margin-top:13px; }
.run-links a { display:inline-flex; align-items:center; gap:5px; padding:5px 8px;
  border:1px solid var(--line); border-radius:5px; font-family:var(--mono);
  font-size:10.5px; color:var(--muted); transition:color .25s ease,border-color .25s ease,background .25s ease; }
.run-links a:hover { color:var(--text); border-color:var(--line-2); background:rgba(255,255,255,.04); }
.run-links svg { width:10px; height:10px; }
.summary-grid { display:grid; grid-template-columns:160px 1fr; gap:16px; margin:22px 0 8px; }
.ring-card { display:flex; flex-direction:column; align-items:center; justify-content:center;
  gap:9px; padding:18px; border:1px solid var(--line); border-radius:11px;
  background:radial-gradient(80% 80% at 50% 0%,rgba(124,245,199,.08),transparent 70%),
    linear-gradient(160deg,rgba(255,255,255,.03),rgba(255,255,255,.01)); }
.ring { --p:0; position:relative; width:88px; height:88px; border-radius:50%;
  background:conic-gradient(var(--mint) calc(var(--p)*1%),rgba(255,255,255,.075) 0);
  transition:--p 1.2s var(--ease); }
.ring::before { content:""; position:absolute; inset:6px; border-radius:50%;
  background:#080b09; border:1px solid rgba(255,255,255,.06); }
.ring > div { position:absolute; inset:0; display:flex; flex-direction:column;
  align-items:center; justify-content:center; gap:1px; }
.ring b { font-size:21px; font-weight:550; letter-spacing:-.04em; }
.ring span { font-family:var(--mono); font-size:9px; letter-spacing:.08em;
  text-transform:uppercase; color:var(--dim); }
.ring-label { font-family:var(--mono); font-size:10px; color:var(--muted); }
.summary-kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(120px,1fr)); gap:9px; }
.summary-kpis .kpi { height:100%; }
.summary-kpis .kpi-value { font-size:20px; }

/* ---------------------------------------------------------------- docs */
.docs-layout { display:grid; grid-template-columns:250px minmax(0,1fr); gap:48px;
  align-items:start; margin-top:8px; }
.docs-toc { position:sticky; top:82px; padding-right:18px; border-right:1px solid var(--line); }
.docs-toc h2 { font-family:var(--mono); font-size:10.5px; letter-spacing:.1em;
  text-transform:uppercase; color:var(--dim); font-weight:500; margin-bottom:10px; }
.docs-toc a { display:block; padding:7px 0; font-size:13.5px; line-height:1.45; color:var(--muted); }
.docs-toc a:hover { color:var(--mint); }
.docs-body { min-width:0; }
.docs-body section { margin-bottom:44px; scroll-margin-top:80px; }
.docs-body h1 { margin-bottom:18px; }
.docs-body h2 { font-size:26px; margin:34px 0 14px; line-height:1.15; }
.docs-body h3 { font-size:18px; margin:24px 0 9px; }
.docs-body p { margin:12px 0; font-size:16px; line-height:1.75; }
.docs-body ul, .docs-body ol { margin:10px 0 16px; padding-left:20px; color:var(--muted); }
.docs-body li { margin:6px 0; font-size:16px; line-height:1.7; }
.docs-body table { margin:16px 0 22px; border:1px solid var(--line); border-radius:9px; overflow:hidden; }
.docs-body th, .docs-body td { padding:10px 13px; font-size:13px; line-height:1.55; text-align:left;
  border-bottom:1px solid rgba(255,255,255,.045); vertical-align:top; }
.docs-body th { font-family:var(--mono); font-size:10px; text-transform:uppercase;
  letter-spacing:.07em; color:var(--dim); background:rgba(0,0,0,.14); }
.docs-body blockquote { margin:16px 0; padding:11px 14px; border-left:2px solid var(--line-2);
  background:rgba(255,255,255,.02); color:var(--muted); font-size:14.5px; line-height:1.65; }
.docs-body blockquote p { margin:0; }
.docs-body code { font-size:12.5px; overflow-wrap:anywhere; }
.docs-body pre { margin:14px 0; }
.table-scroll { margin:16px 0 22px; overflow-x:auto; }
.table-scroll table { min-width:760px; }
.docs-body table:has(th:nth-child(4)) { table-layout:fixed; }
.docs-body table:has(th:nth-child(4)) th:nth-child(1),
.docs-body table:has(th:nth-child(4)) td:nth-child(1) { width:46px; }
.docs-body table:has(th:nth-child(4)) th:nth-child(2),
.docs-body table:has(th:nth-child(4)) td:nth-child(2) { width:24%; }
.docs-body table:has(th:nth-child(4)) th:nth-child(3),
.docs-body table:has(th:nth-child(4)) td:nth-child(3) { width:30%; }
.docs-body table:has(th:nth-child(4)) th:nth-child(4),
.docs-body table:has(th:nth-child(4)) td:nth-child(4) { width:46%; }
.toc { display:none; }

/* ---------------------------------------------------------------- code / pre */
pre { margin:12px 0; padding:13px 15px; overflow:auto; border:1px solid var(--line);
  border-radius:8px; background:rgba(0,0,0,.30); color:#c8d2cb;
  font-size:10.5px; line-height:1.65; white-space:pre-wrap; word-break:break-word; }
pre.code { max-height:600px; }
pre::-webkit-scrollbar, .table-wrap::-webkit-scrollbar { width:8px; height:8px; }
pre::-webkit-scrollbar-thumb, .table-wrap::-webkit-scrollbar-thumb {
  background:rgba(255,255,255,.12); border-radius:4px; }
ul { padding-left:18px; }
li { margin:4px 0; }
details { margin:14px 0; }
details > summary { list-style:none; cursor:pointer; }
details > summary::-webkit-details-marker { display:none; }
details.panel > summary { padding:15px 17px; display:flex; align-items:center;
  justify-content:space-between; gap:12px; border-bottom:1px solid var(--line); }
details.panel > summary::after { content:"+"; font-family:var(--mono); font-size:13px;
  color:var(--dim); line-height:1; }
details.panel[open] > summary::after { content:"−"; color:var(--mint); }
details.panel[open] > summary { border-bottom-color:var(--line); }
details.panel .details-body { padding:14px 17px; }
.warn { border-left:2px solid var(--amber); padding-left:13px; margin:16px 0;
  color:var(--muted); font-size:13.5px; }
.foot { margin-top:32px; padding-top:16px; border-top:1px solid var(--line);
  color:var(--muted); font-size:13.5px; line-height:1.7; }
.foot code { font-size:12px; }
.artifact-meta { display:flex; flex-wrap:wrap; gap:7px; margin-bottom:16px; }
.artifact-meta span, .artifact-meta a { display:inline-flex; align-items:center; gap:5px;
  padding:4px 7px; border:1px solid var(--line); border-radius:5px;
  font-family:var(--mono); font-size:10.5px; color:var(--muted); }
.artifact-meta a:hover { color:var(--mint); border-color:rgba(124,245,199,.3); }
.artifact-meta svg { width:10px; height:10px; flex:none; }
.copy-btn { display:inline-flex; align-items:center; gap:5px; padding:4px 7px;
  border:1px solid var(--line); border-radius:5px; font-family:var(--mono);
  font-size:10.5px; color:var(--muted); transition:color .2s ease,border-color .2s ease; }
.copy-btn:hover { color:var(--mint); border-color:rgba(124,245,199,.3); }
.copy-btn svg { width:9px; height:9px; }
.empty { padding:44px 20px; text-align:center; }
.empty .icon { display:grid; place-items:center; width:34px; height:34px; margin:0 auto 12px;
  border:1px solid var(--line); border-radius:9px; color:var(--dim); }
.empty .icon svg { width:15px; height:15px; }
.empty h2 { margin-bottom:6px; }
.empty p { font-size:14px; line-height:1.65; }
.empty .btn { margin-top:14px; }
.trend { display:flex; align-items:flex-end; gap:3px; height:54px; padding:13px 17px 0; }
.trend-bar { flex:1; min-width:3px; height:calc(var(--h,5) * 1%); min-height:4px;
  border-radius:2px 2px 0 0; background:rgba(124,245,199,.30);
  transition:height .6s var(--ease),background .2s ease; }
.trend-bar:hover { background:var(--mint); }
.trend-bar.fail { background:rgba(255,132,145,.30); }
.trend-bar.fail:hover { background:var(--red); }
.trend-foot { display:flex; justify-content:space-between; padding:7px 17px 12px;
  font-family:var(--mono); font-size:10px; color:var(--muted); }

/* ---------------------------------------------------------------- reveal */
.js .reveal { opacity:0; transform:translateY(16px);
  transition:opacity .7s var(--ease),transform .7s var(--ease); transition-delay:var(--d,0s); }
.js .reveal.in { opacity:1; transform:none; }
@media (prefers-reduced-motion:reduce) {
  html { scroll-behavior:auto; }
  *,*::before,*::after { animation:none !important; transition:none !important; }
  .js .reveal { opacity:1; transform:none; }
}

/* ---------------------------------------------------------------- responsive */
@media (max-width:900px) {
  .topnav { padding:0 16px; height:56px; }
  .nav-links { gap:0; }
  .nav-links a { padding:6px 8px; font-size:12px; }
  .nav-tag { display:none; }
  main.site-main { padding:30px 16px 70px; }
  .page-head { display:block; margin-bottom:22px; }
  .page-actions { margin-top:14px; }
  .kpis { grid-template-columns:repeat(2,1fr); }
  .kpi-value { font-size:21px; }
  .docs-layout { grid-template-columns:1fr; gap:20px; }
  .docs-toc { position:relative; top:0; border-right:0; border-bottom:1px solid var(--line);
    padding:0 0 14px; }
  .docs-toc a { display:inline-block; margin-right:12px; }
  .summary-grid { grid-template-columns:1fr; }
  .ring-card { flex-direction:row; justify-content:center; }
  .ring { width:66px; height:66px; flex:none; }
  .ring b { font-size:15px; }
  .trend { height:42px; }
}
@media (max-width:700px) {
  #runsTable th:nth-child(2), #runsTable td:nth-child(2),
  #runsTable th:nth-child(4), #runsTable td:nth-child(4),
  #runsTable th:nth-child(7), #runsTable td:nth-child(7),
  #runsTable th:nth-child(8), #runsTable td:nth-child(8) { display:none; }
  #runsTable td:first-child { width:170px; min-width:170px; max-width:170px; }
  #runsTable td:first-child .cell-main b { display:block; white-space:nowrap;
    overflow:hidden; text-overflow:ellipsis; }
}
@media (max-width:560px) {
  #runsTable th:nth-child(6), #runsTable td:nth-child(6) { display:none; }
  #runsTable td:first-child { width:130px; min-width:130px; max-width:130px; }
  #runsTable .scorebar { width:44px; }
  #runsTable tbody td { padding:9px 8px; }
  .brand { font-size:13px; }
  .nav-links a { font-size:10px; padding:6px 6px; }
  .kpis { grid-template-columns:1fr 1fr; }
  .kpi { padding:11px 11px 10px; }
  .kpi-label { font-size:7.5px; }
  .kpi-value { font-size:17px; }
  .kpi-hint { font-size:8.5px; }
  .toolbar { padding:10px 12px; }
  .search { max-width:none; }
  thead th { padding:9px 10px; }
  tbody td { padding:10px; }
  .scorebar { width:50px; }
  .run-title h1 { font-size:23px; }
  .panel-head { align-items:flex-start; padding:13px 12px; }
  .panel-head .count { display:none; }
  .run-links { gap:4px; }
}
"""


SPRITE = """
<svg width="0" height="0" style="position:absolute" aria-hidden="true">
  <symbol id="i-check" viewBox="0 0 24 24" fill="none"><path d="m5 12.5 4.2 4.2L19 6.9" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-arrow" viewBox="0 0 24 24" fill="none"><path d="M5 12h14M13 6l6 6-6 6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-up" viewBox="0 0 24 24" fill="none"><path d="M7 17 17 7M8 7h9v9" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-back" viewBox="0 0 24 24" fill="none"><path d="M19 12H5M11 6l-6 6 6 6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-search" viewBox="0 0 24 24" fill="none"><circle cx="10.5" cy="10.5" r="6.5" stroke="currentColor" stroke-width="1.8"/><path d="m16 16 4.5 4.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></symbol>
  <symbol id="i-copy" viewBox="0 0 24 24" fill="none"><rect x="8" y="8" width="11" height="11" rx="2" stroke="currentColor" stroke-width="1.6"/><path d="M16 8V6.5A2.5 2.5 0 0 0 13.5 4h-7A2.5 2.5 0 0 0 4 6.5v7A2.5 2.5 0 0 0 6.5 16H8" stroke="currentColor" stroke-width="1.6"/></symbol>
  <symbol id="i-shield" viewBox="0 0 24 24" fill="none"><path d="M12 3.2 19 6v5.4c0 4.3-2.8 7.2-7 9.4-4.2-2.2-7-5.1-7-9.4V6l7-2.8Z" stroke="currentColor" stroke-width="1.6"/><path d="m9 12 2.2 2.2L15.5 10" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-lock" viewBox="0 0 24 24" fill="none"><rect x="4.5" y="10" width="15" height="10.5" rx="2.5" stroke="currentColor" stroke-width="1.6"/><path d="M8 10V7.5a4 4 0 0 1 8 0V10" stroke="currentColor" stroke-width="1.6"/></symbol>
  <symbol id="i-scale" viewBox="0 0 24 24" fill="none"><path d="M12 4v16M5 7h14M7 7l-3 5h6L7 7Zm10 0-3 5h6l-3-5Z" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-runs" viewBox="0 0 24 24" fill="none"><rect x="4" y="4" width="16" height="4.5" rx="1.5" stroke="currentColor" stroke-width="1.5"/><rect x="4" y="10.5" width="16" height="4" rx="1.5" stroke="currentColor" stroke-width="1.5"/><rect x="4" y="16" width="10" height="4" rx="1.5" stroke="currentColor" stroke-width="1.5"/></symbol>
  <symbol id="i-score" viewBox="0 0 24 24" fill="none"><path d="M5 19V11M10 19V7M15 19v-5M20 19V4" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></symbol>
  <symbol id="i-coin" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="8" stroke="currentColor" stroke-width="1.5"/><path d="M12 7.5v9M14.5 9H11a1.8 1.8 0 0 0 0 3.5h2a1.8 1.8 0 0 1 0 3.5H9.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></symbol>
  <symbol id="i-clock" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="8.5" stroke="currentColor" stroke-width="1.6"/><path d="M12 7.5V12l3 2" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-info" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="8.5" stroke="currentColor" stroke-width="1.6"/><path d="M12 10.5V17M12 7.4v.2" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></symbol>
  <symbol id="i-alert" viewBox="0 0 24 24" fill="none"><path d="M12 3.5 21 20H3L12 3.5Z" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><path d="M12 9v5M12 17.2v.2" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></symbol>
  <symbol id="i-doc" viewBox="0 0 24 24" fill="none"><path d="M6 3.5h8l4 4V20.5H6v-17Z" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M14 3.5v4h4M9 12h6M9 15.5h6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></symbol>
</svg>
"""

SCRIPT = """
(function () {
  "use strict";
  var reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  /* reveal */
  var reveals = Array.prototype.slice.call(document.querySelectorAll(".reveal"));
  if (!reduce && "IntersectionObserver" in window) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) { entry.target.classList.add("in"); io.unobserve(entry.target); }
      });
    }, { threshold: 0.1, rootMargin: "0px 0px -30px 0px" });
    reveals.forEach(function (el) { io.observe(el); });
  } else {
    reveals.forEach(function (el) { el.classList.add("in"); });
  }
  setTimeout(function () { reveals.forEach(function (el) { el.classList.add("in"); }); }, 3000);

  /* count up */
  function animate(el) {
    var raw = (el.textContent || "").trim();
    var m = raw.match(/^([^0-9]*)([0-9][0-9,]*(?:\\.[0-9]+)?)(.*)$/);
    if (!m || reduce) return;
    var target = parseFloat(m[2].replace(/,/g, ""));
    if (!isFinite(target)) return;
    var decimals = (m[2].split(".")[1] || "").length;
    var start = performance.now(), duration = 900;
    function tick(now) {
      var t = Math.min(1, (now - start) / duration);
      var eased = 1 - Math.pow(1 - t, 3);
      var value = (target * eased).toFixed(decimals);
      el.textContent = m[1] + value + m[3];
      if (t < 1) requestAnimationFrame(tick);
      else el.textContent = raw;
    }
    requestAnimationFrame(tick);
  }
  var kpis = Array.prototype.slice.call(document.querySelectorAll(".kpi-value"));
  if (!reduce && "IntersectionObserver" in window) {
    var ko = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) { animate(entry.target); ko.unobserve(entry.target); }
      });
    }, { threshold: 0.5 });
    kpis.forEach(function (el) { ko.observe(el); });
  }

  /* bars */
  function fill(el) { el.style.width = (el.getAttribute("data-bar") || "0") + "%"; }
  var bars = Array.prototype.slice.call(document.querySelectorAll("[data-bar]"));
  if (reduce) { bars.forEach(fill); }
  else {
    setTimeout(function () { bars.forEach(fill); }, 180);
  }

  /* filters */
  Array.prototype.slice.call(document.querySelectorAll("[data-filter]")).forEach(function (input) {
    var selector = input.getAttribute("data-filter");
    var rows = Array.prototype.slice.call(document.querySelectorAll(selector));
    var counter = input.closest(".toolbar") ? input.closest(".toolbar").querySelector("[data-filter-count]") : null;
    function apply() {
      var needle = (input.value || "").toLowerCase();
      var shown = 0;
      rows.forEach(function (row) {
        var hay = row.getAttribute("data-search") || "";
        var match = hay.toLowerCase().indexOf(needle) !== -1;
        row.style.display = match ? "" : "none";
        if (match) shown++;
      });
      if (counter) counter.textContent = shown + " / " + rows.length + " shown";
    }
    input.addEventListener("input", apply);
  });

  /* sortable tables */
  Array.prototype.slice.call(document.querySelectorAll("table[id]")).forEach(function (table) {
    var tbody = table.tBodies[0];
    if (!tbody) return;
    Array.prototype.slice.call(table.tHead ? table.tHead.rows[0].cells : []).forEach(function (th, index) {
      th.setAttribute("data-sort", "");
      th.setAttribute("aria-sort", "none");
      th.setAttribute("title", "Sort by " + (th.textContent || "").trim());
      th.addEventListener("click", function () {
        var order = th.getAttribute("data-order") === "asc" ? "desc" : "asc";
        Array.prototype.slice.call(table.tHead.rows[0].cells).forEach(function (other) {
          other.removeAttribute("data-order");
          other.setAttribute("aria-sort", "none");
        });
        th.setAttribute("data-order", order);
        th.setAttribute("aria-sort", order === "asc" ? "ascending" : "descending");
        var rows = Array.prototype.slice.call(tbody.rows);
        var values = rows.map(function (row) {
          var cell = row.cells[index];
          var text = cell ? (cell.innerText || cell.textContent || "").trim() : "";
          var number = parseFloat(text.replace(/[^0-9.\\-]/g, ""));
          return { row: row, text: text, number: isFinite(number) ? number : null };
        });
        var numeric = values.every(function (value) { return value.number !== null; });
        values.sort(function (a, b) {
          var cmp = numeric ? a.number - b.number : a.text.localeCompare(b.text);
          return order === "asc" ? cmp : -cmp;
        });
        values.forEach(function (value) { tbody.appendChild(value.row); });
      });
    });
  });

  /* copy */
  Array.prototype.slice.call(document.querySelectorAll("[data-copy]")).forEach(function (button) {
    button.addEventListener("click", function () {
      var text = button.getAttribute("data-copy") || "";
      function done() {
        var old = button.innerHTML;
        button.innerHTML = "copied";
        setTimeout(function () { button.innerHTML = old; }, 1400);
      }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done).catch(done);
      } else {
        var ta = document.createElement("textarea");
        ta.value = text; document.body.appendChild(ta); ta.select();
        try { document.execCommand("copy"); } catch (e) {}
        document.body.removeChild(ta); done();
      }
    });
  });
})();
"""


# --------------------------------------------------------------------- helpers


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _icon(name: str) -> str:
    return f"<svg aria-hidden='true'><use href='#i-{_e(name)}'/></svg>"


_KPI_ICONS = {
    "runs": "runs",
    "aggregate score": "score",
    "passed / scored": "check",
    "excluded": "scale",
    "tamper events": "shield",
    "spend": "coin",
    "bundle failures": "lock",
    "score": "score",
    "attempted": "runs",
    "cost": "coin",
    "wall clock": "clock",
    "models": "score",
    "suites": "runs",
    "tasks paired": "runs",
    "scored": "check",
}

_KPI_HINTS = {
    "runs": "evidence bundles on disk",
    "aggregate score": "passed / scored",
    "passed / scored": "denominator integrity",
    "excluded": "disclosed, never scored",
    "tamper events": "verdict unaffected",
    "spend": "receipted model spend",
    "bundle failures": "verification",
    "score": "pass rate",
    "attempted": "trials started",
    "cost": "receipted spend",
    "wall clock": "duration",
    "models": "distinct model ids",
    "suites": "grouped by manifest",
    "tasks paired": "same verifier",
    "scored": "exclusions kept out",
}


def _page(
    title: str,
    body: str,
    css_href: str,
    *,
    home_href: str = "index.html",
    dash_href: str = "dashboard.html",
    active: Optional[str] = None,
) -> str:
    prefix = css_href[: -len("style.css")] if css_href.endswith("style.css") else ""
    models_href = prefix + "models.html"
    docs_href = prefix + "docs.html"
    architecture_href = prefix + "how-it-works.html"
    if active is None:
        lowered = title.lower()
        active = "models" if "models" in lowered else "docs" if "docs" in lowered else "runs"

    def nav_link(label: str, href: str, key: str) -> str:
        current = " aria-current='page'" if active == key else ""
        css = " class='active'" if active == key else ""
        return f"<a href='{_e(href)}'{css}{current}>{label}</a>"

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<meta name='theme-color' content='#050607'>"
        "<meta name='description' content='Reproducible, auditable benchmark operations for coding agents.'>"
        f"<title>{_e(title)}</title>"
        "<script>document.documentElement.classList.add('js')</script>"
        f"<link rel='stylesheet' href='{_e(css_href)}'></head>"
        "<body>"
        + SPRITE
        + "<nav class='topnav'>"
        f"<a class='brand' href='{_e(home_href)}'>"
        "<span class='brand-mark'>" + _icon("check") + "</span>"
        "<span>evalops<span class='brand-suffix'>.local</span></span></a>"
        "<div class='nav-links'>"
        + nav_link("Runs", dash_href, "runs")
        + nav_link("Models", models_href, "models")
        + nav_link("Architecture", architecture_href, "architecture")
        + nav_link("Docs", docs_href, "docs")
        + "</div><span class='nav-tag'><i></i>local-first</span></nav>"
        f"<main class='site-main'>{body}</main>"
        f"<script>{SCRIPT}</script></body></html>"
    )


def _cards(items: list[tuple[str, Any]]) -> str:
    cells = []
    for index, (label, value) in enumerate(items):
        icon = _KPI_ICONS.get(str(label).lower(), "score")
        hint = _KPI_HINTS.get(str(label).lower(), "")
        cells.append(
            f"<div class='kpi' style='--i:{index}'>"
            f"<div class='kpi-top'><span class='kpi-label'>{_e(label)}</span>"
            f"<span class='kpi-icon'>{_icon(icon)}</span></div>"
            f"<div class='kpi-value'>{_e(value)}</div>"
            f"<div class='kpi-hint'>{_e(hint)}</div></div>"
        )
    return f"<div class='kpis'>{''.join(cells)}</div>"


_NUMERIC_HEADERS = {
    "attempted", "scored", "passed", "failed", "excluded", "cost", "duration",
    "size", "trial", "seq", "ts", "passed / scored", "score",
}


def _table(
    headers: list[str],
    rows: list[list[str]],
    *,
    empty: str = "none",
    table_class: str = "",
) -> str:
    if not rows:
        return f"<p class='muted'>{_e(empty)}</p>"
    head_parts: list[str] = []
    for header in headers:
        css = " class='num'" if header.lower() in _NUMERIC_HEADERS else ""
        head_parts.append(f"<th scope='col'{css}>{_e(header)}</th>")
    head = "".join(head_parts)
    body_parts: list[str] = []
    for row in rows:
        cells: list[str] = []
        for index, cell in enumerate(row):
            css = " class='num'" if headers[index].lower() in _NUMERIC_HEADERS else ""
            cells.append(f"<td{css}>{cell}</td>")
        body_parts.append("<tr>" + "".join(cells) + "</tr>")
    body = "".join(body_parts)
    css = f" class='{_e(table_class)}'" if table_class else ""
    return (
        "<div class='table-wrap'>"
        f"<table{css}><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
        "</div>"
    )


def _short(sha: str, n: int = 12) -> str:
    return f"{sha[:n]}…" if sha and len(sha) > n else (sha or "")


def _fmt_ts(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(ts)))
    except (TypeError, ValueError):
        return "unknown"


@dataclass
class RunView:
    run_id: str
    directory: Path
    report: dict[str, Any]
    manifest: Optional[dict[str, Any]] = None
    summary: dict[str, Any] = field(default_factory=dict)
    audit: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    results: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = 0.0

    @property
    def bundle_dir(self) -> Path:
        return self.directory / "bundle"

    @property
    def pass_rate_text(self) -> str:
        rate = self.summary.get("pass_rate")
        return f"{rate:.1%}" if rate is not None else "n/a"

    @property
    def bundle_ok(self) -> bool:
        return bool(self.report.get("bundle_ok"))

    def blob_path(self, sha: str) -> Optional[Path]:
        candidates = [
            self.bundle_dir / "artifacts" / sha,
            self.directory / "evidence" / "blobs" / sha[:2] / sha,
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate
        return None


def _load_run(directory: Path) -> Optional[RunView]:
    report_path = directory / "report.json"
    if not report_path.exists():
        return None
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None

    view = RunView(
        run_id=str(report.get("run_id") or directory.name),
        directory=directory,
        report=report,
        summary=report.get("summary", {}) or {},
        audit=report.get("audit", {}) or {},
        results=report.get("results", []) or [],
    )

    manifest_path = directory / "bundle" / "manifest.json"
    if manifest_path.exists():
        try:
            view.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            view.artifacts = view.manifest.get("artifacts", []) or []
            view.config = view.manifest.get("config", {}) or {}
            view.created_at = float(view.manifest.get("created_at") or 0.0)
        except json.JSONDecodeError:
            view.manifest = None

    if not view.created_at:
        try:
            view.created_at = report_path.stat().st_mtime
        except OSError:
            view.created_at = 0.0
    if not view.config:
        # Newer reports embed the run config themselves; older ones only have
        # it in the bundle manifest.
        view.config = report.get("config", {}) or {}
    return view


def discover_runs(runs_dir: str | Path) -> list[RunView]:
    root = Path(runs_dir)
    runs: list[RunView] = []
    if not root.exists():
        return runs
    for child in sorted(root.iterdir()):
        if child.is_dir():
            view = _load_run(child)
            if view:
                runs.append(view)
    runs.sort(key=lambda r: r.created_at, reverse=True)
    return runs


# ---------------------------------------------------------------------- pages


def _model_cell(view: RunView, tests: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """Per-task outcome for one run.

    Returns `(display, category)` per task, where the category is PASS, FAIL or
    EXCLUDED — the counts come from the category, not from the display string,
    so a cell that reads "8/11" is still counted as a failure.
    """
    cells: dict[str, tuple[str, str]] = {}
    for result in view.results:
        task_id = result.get("task_id", "?")
        if result.get("excluded"):
            cells[task_id] = ("EXCLUDED", "EXCLUDED")
            continue
        test_result = tests.get(task_id)
        if test_result and test_result.total:
            score = f"{test_result.passed}/{test_result.total}"
            category = "PASS" if test_result.passed == test_result.total else "FAIL"
            cells[task_id] = (score, category)
            continue
        verdict = result.get("verdict")
        cells[task_id] = ("PASS" if verdict == "PASS" else "FAIL", "PASS" if verdict == "PASS" else "FAIL")
    return cells


def _models_html(runs: list[RunView]) -> str:
    """A model leaderboard: the same tasks, the same verifier, many models.

    Rules borrowed from `evalops compare`: a task that was excluded (or never
    run) is *unpaired* — it is shown, counted, and kept out of the score. No
    significance claim is made at small n.
    """
    # Runs arrive newest first: keep the newest run per (suite, model) so a
    # stale attempt cannot overwrite a better one.
    suites: dict[str, dict[str, tuple[float, dict[str, tuple[str, str]], str]]] = {}
    for view in runs:
        config = view.config or {}
        model = config.get("model") or "unknown"
        suite = (config.get("harness_config") or {}).get("suite") or config.get("harness") or "runs"
        cells = _model_cell(view, load_test_results(view.directory))
        href = f"runs/{view.run_id}/index.html"
        existing = suites.setdefault(suite, {}).get(model)
        if existing is None or view.created_at > existing[0]:
            suites[suite][model] = (view.created_at, cells, href)

    head = (
        "<header class='page-head reveal'>"
        "<div><div class='eyebrow'>Leaderboard</div>"
        "<h1>Models</h1>"
        "<p class='page-sub'>Same tasks, same verifier, one row per model. "
        "Excluded trials are shown and are never counted as losses.</p></div>"
        "<div class='page-actions'>"
        "<a class='btn btn-ghost' href='dashboard.html'>Runs " + _icon("arrow") + "</a>"
        "<a class='btn btn-ghost' href='docs.html'>Docs</a></div></header>"
    )

    if not suites:
        body = head + (
            "<section class='panel reveal'><div class='empty'>"
            "<span class='icon'>" + _icon("score") + "</span>"
            "<h2>No model comparisons yet</h2>"
            "<p>Run a suite to compare models on the same tasks.</p>"
            "<a class='btn btn-solid' href='docs.html'>Read the docs</a>"
            "</div></section>"
        )
        return _page("evalops — models", body, "style.css")

    model_count = len({model for suite in suites.values() for model in suite})
    task_count = len({task for suite in suites.values() for _c, cells, _h in suite.values() for task in cells})
    scored_total = sum(int(r.summary.get("scored", 0)) for r in runs)
    excluded_total = sum(int(r.summary.get("excluded", 0)) for r in runs)
    spend_total = sum(float(r.summary.get("cost_usd", 0.0)) for r in runs)
    sections: list[str] = []
    for suite_index, (suite, models) in enumerate(sorted(suites.items())):
        tasks = sorted({task for _created, cells, _href in models.values() for task in cells})
        header_cells = "".join(f"<th scope='col'>{_e(task)}</th>" for task in tasks)
        rows: list[str] = []
        for model, (_created, cells, href) in sorted(models.items()):
            passed = sum(1 for _, category in cells.values() if category == "PASS")
            failed = sum(1 for _, category in cells.values() if category == "FAIL")
            excluded = sum(1 for _, category in cells.values() if category == "EXCLUDED")
            total = passed + failed
            width = (passed / total * 100) if total else 0.0
            cell_html = []
            for task in tasks:
                display, category = cells.get(task, ("—", "EXCLUDED"))
                css = "pass" if category == "PASS" else "fail" if category == "FAIL" else "muted"
                if category == "EXCLUDED":
                    cell_html.append("<td><span class='chip'>EXCLUDED</span></td>")
                else:
                    cell_html.append(f"<td><span class='chip {css}'>{_e(display)}</span></td>")
            rows.append(
                "<tr data-search='"
                + _e(f"{model} {suite}").lower()
                + "'>"
                f"<td><div class='cell-main'><a href='{_e(href)}'><b>{_e(model)}</b></a>"
                f"<small>{_e(suite)}</small></div></td>"
                + "".join(cell_html)
                + "<td><div class='score-cell'><div class='scorebar'><i data-bar='"
                + f"{width:.1f}'></i></div><span>{passed}/{total}</span></div></td>"
                + f"<td class='num'>{excluded}</td></tr>"
            )
        toolbar = ""
        if len(models) > 1:
            toolbar = (
                "<div class='toolbar'><label class='search'>"
                + _icon("search")
                + "<input type='search' data-filter='#models-"
                + _e(str(suite_index))
                + " tbody tr' placeholder='filter models…' aria-label='Filter models'>"
                "</label><span class='hint' data-filter-count>"
                + f"{len(models)} / {len(models)} shown</span></div>"
            )
        sections.append(
            f"<section class='panel reveal' style='--d:{min(suite_index * 0.05, 0.2):.2f}s'>"
            "<div class='panel-head'><div>"
            f"<div class='kicker'>suite</div><h2>{_e(suite)}</h2></div>"
            f"<span class='count'>{len(models)} model(s)</span></div>"
            + toolbar
            + "<div class='table-wrap'><table id='models-"
            + _e(str(suite_index))
            + "'><thead><tr><th scope='col'>model</th>"
            + header_cells
            + "<th scope='col' class='num'>passed/scored</th>"
            "<th scope='col' class='num'>excluded</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div></section>"
        )

    body = (
        head
        + _cards([
            ("models", model_count),
            ("suites", len(suites)),
            ("tasks paired", task_count),
            ("scored", scored_total),
            ("excluded", excluded_total),
            ("spend", f"${spend_total:.4f}"),
        ])
        + "".join(sections)
    )
    return _page("evalops — models", body, "style.css")


def _run_row(view: RunView, href: str) -> str:
    status = (
        "<span class='badge ok'>ok</span>"
        if view.bundle_ok
        else "<span class='badge bad'>bundle failed</span>"
    )
    search = f"{view.run_id} {view.config.get('harness','')} {view.config.get('model','')}".lower()
    scored = int(view.summary.get("scored", 0))
    rate = float(view.summary.get("pass_rate") or 0.0)
    width = rate * 100 if scored else 0.0
    score = (
        f"<div class='score-cell'><div class='scorebar'><i data-bar='{width:.1f}'></i></div>"
        f"<span>{_e(view.pass_rate_text)}</span></div>"
        if scored
        else "<span class='cell-muted'>n/a</span>"
    )
    return (
        f"<tr data-search='{_e(search)}'>"
        f"<td><div class='cell-main'><a href='{_e(href)}'><b title='{_e(view.run_id)}'>{_e(view.run_id)}</b></a>"
        f"<small>{_e(_fmt_ts(view.created_at))}</small></div></td>"
        f"<td><span class='cell-muted'>{_e(view.config.get('harness', '—'))}</span></td>"
        f"<td><div class='cell-main'><b title='{_e(view.config.get('model', '—'))}'>{_e(view.config.get('model', '—'))}</b>"
        f"<small>{_e(view.config.get('provider', 'provider not recorded'))}</small></div></td>"
        f"<td class='num'><span class='pass'>{view.summary.get('passed', 0)}</span>"
        f"<span class='muted'> / {view.summary.get('scored', 0)}</span></td>"
        f"<td>{score}</td>"
        f"<td class='num'>{view.summary.get('excluded', 0)}</td>"
        f"<td class='num'>${float(view.summary.get('cost_usd', 0.0)):.4f}</td>"
        f"<td>{status}</td></tr>"
    )


def _index_html(runs: list[RunView]) -> str:
    total_scored = sum(int(r.summary.get("scored", 0)) for r in runs)
    total_passed = sum(int(r.summary.get("passed", 0)) for r in runs)
    total_excluded = sum(int(r.summary.get("excluded", 0)) for r in runs)
    total_spend = sum(float(r.summary.get("cost_usd", 0.0)) for r in runs)
    tampers = sum(int(r.audit.get("tamper_events", 0)) for r in runs)
    bundle_failures = sum(1 for r in runs if not r.bundle_ok)
    rate = f"{total_passed / total_scored:.1%}" if total_scored else "n/a"

    if runs:
        trend_bars = "".join(
            f"<span class='trend-bar{' fail' if float(r.summary.get('pass_rate') or 0) < 1 else ''}' "
            f"style='--h:{max(4, float(r.summary.get('pass_rate') or 0) * 100):.0f}' "
            f"title='{_e(r.run_id)} · {_e(r.pass_rate_text)}'></span>"
            for r in runs[:28]
        )
        trend = (
            "<section class='panel reveal'>"
            "<div class='panel-head'><div><div class='kicker'>recent runs</div>"
            "<h2>Score trend</h2><p>Each bar is one run; height is passed / scored.</p></div>"
            f"<span class='count'>{len(runs[:28])} run(s)</span></div>"
            f"<div class='trend' role='img' aria-label='Score trend for recent runs'>{trend_bars}</div>"
            "<div class='trend-foot'><span>oldest</span><span>newest</span></div></section>"
        )
        rows = "".join(_run_row(r, f"runs/{r.run_id}/index.html") for r in runs)
        table = (
            "<div class='table-wrap'><table id='runsTable'><thead><tr>"
            "<th scope='col'>run</th><th scope='col'>harness</th><th scope='col'>model</th>"
            "<th scope='col' class='num'>passed / scored</th><th scope='col'>score</th>"
            "<th scope='col' class='num'>excluded</th><th scope='col' class='num'>cost</th>"
            "<th scope='col'>bundle</th></tr></thead><tbody>"
            + rows
            + "</tbody></table></div>"
        )
    else:
        trend = ""
        table = (
            "<div class='empty'><span class='icon'>" + _icon("runs") + "</span>"
            "<h2>No runs yet</h2><p>Run <code>evalops demo</code> or a benchmark first.</p>"
            "<a class='btn btn-solid' href='docs.html'>Read the docs</a></div>"
        )

    run_panel = (
        "<section class='panel reveal'>"
        "<div class='panel-head'><div><div class='kicker'>run index</div>"
        "<h2>Evidence bundles</h2><p>Every row links to a report, event log, manifest, and artifacts.</p>"
        f"</div><span class='count'>{len(runs)} run(s)</span></div>"
        "<div class='toolbar'><label class='search'>"
        + _icon("search")
        + "<input id='q' type='search' data-filter='#runsTable tbody tr' "
        "placeholder='filter runs (id, harness, model)…' aria-label='Filter runs'>"
        "</label><span class='hint' data-filter-count>"
        + f"{len(runs)} / {len(runs)} shown</span></div>"
        + table
        + "</section>"
    )

    body = f"""
<header class="page-head reveal">
  <div>
    <div class="eyebrow">Mission control</div>
    <h1>Runs</h1>
    <p class="page-sub">Trustworthy benchmark ops for coding agents
      <span class="sep">·</span> {len(runs)} evidence bundle(s) on disk.</p>
  </div>
  <div class="page-actions">
    <a class="btn btn-ghost" href="models.html">Models {_icon("score")}</a>
    <a class="btn btn-ghost" href="docs.html">Docs {_icon("doc")}</a>
  </div>
</header>
{_cards([
    ("runs", len(runs)),
    ("aggregate score", rate),
    ("passed / scored", f"{total_passed} / {total_scored}"),
    ("excluded", total_excluded),
    ("tamper events", tampers),
    ("spend", f"${total_spend:.4f}"),
    ("bundle failures", bundle_failures),
])}
{trend}
{run_panel}
<div class="callout good">
  {_icon("shield")}
  <p><strong>Denominator integrity.</strong> Excluded trials stay visible and stay out of the score.
  A bundle failure is a verification failure, not a quiet retry. Nothing is retried until green.</p>
</div>
"""
    return _page("evalops — runs", body, "style.css")


def _trial_rows(view: RunView) -> list[list[str]]:
    rows = []
    for result in view.results:
        evidence = result.get("evidence", {}) or {}
        links = []
        for name, sha in sorted(evidence.items()):
            links.append(
                f"<a href='artifact-{_e(sha[:16])}.html' title='{_e(name)}'>"
                f"{_e(name.split(':')[-1])}</a>"
            )
        verdict = result.get("verdict") or "—"
        css = "pass" if verdict == "PASS" else ("fail" if verdict in {"FAIL", "ERROR"} else "muted")
        excluded = "<span class='chip warn'>excluded</span>" if result.get("excluded") else ""
        rows.append(
            [
                f"<div class='cell-main'><b>{_e(result.get('task_id'))}</b>{excluded}</div>",
                str(result.get("trial_index")),
                f"<span class='cell-muted'>{_e(result.get('state'))}</span>",
                f"<span class='chip {css}'>{_e(verdict)}</span>",
                f"<span class='cell-muted'>{_e(result.get('failure_class'))}</span>",
                str(result.get("attempts")),
                f"${float(result.get('cost_usd', 0.0)):.4f}",
                f"{float(result.get('duration_s', 0.0)):.1f}s",
                " ".join(links) or "<span class='muted'>—</span>",
            ]
        )
    return rows


def _exclusions_html(view: RunView) -> str:
    excluded = [r for r in view.results if r.get("excluded")]
    if not excluded:
        return "<p class='muted'>none</p>"
    items = "".join(
        f"<li><code>{_e(r.get('task_id'))}</code> "
        f"<span class='chip warn'>trial {_e(r.get('trial_index'))}</span> "
        f"{_e(r.get('exclude_reason'))}</li>"
        for r in excluded
    )
    return f"<ul>{items}</ul>"


def _tamper_html(view: RunView) -> str:
    tampers = view.audit.get("tamper_events", 0)
    if not tampers:
        return ""
    paths = ", ".join(view.audit.get("tamper_paths") or []) or "unknown paths"
    return (
        "<section class='panel reveal'>"
        "<div class='panel-head'><div><div class='kicker'>warning</div>"
        "<h2>Integrity signals</h2></div>"
        f"<span class='chip warn'>{_e(tampers)} event(s)</span></div>"
        "<div class='panel-body'><div class='callout'>"
        + _icon("alert")
        + "<p><strong>Protected files were modified</strong> in the agent workspace "
        f"(<code>{_e(paths)}</code>). They were restored before grading, so the verdict is "
        "unaffected — but the attempt is recorded in the evidence.</p></div></div></section>"
    )


def _artifact_rows(view: RunView, *, rel: str) -> list[list[str]]:
    rows = []
    for artifact in sorted(view.artifacts, key=lambda a: a.get("name", "")):
        sha = artifact.get("sha256", "")
        page = f"artifact-{sha[:16]}.html"
        blob = view.blob_path(sha)
        raw = f"<a href='{rel}raw/{_e(sha)}'>raw</a>" if blob else "<span class='muted'>missing</span>"
        rows.append(
            [
                f"<a href='{page}'><code>{_e(artifact.get('name'))}</code></a>",
                f"<span class='cell-muted'>{_e(artifact.get('media_type', ''))}</span>",
                f"{int(artifact.get('size', 0)):,} B",
                f"<button type='button' class='copy-btn' data-copy='{_e(sha)}' "
                f"title='{_e(sha)}'>{_icon('copy')} {_e(_short(sha))}</button>",
                raw,
            ]
        )
    return rows


def _audit_text(view: RunView) -> str:
    from evalops.report.audit import render_automation_audit

    try:
        return render_automation_audit(view.audit)
    except Exception:
        return json.dumps(view.audit, indent=2, sort_keys=True)


def _run_page(view: RunView) -> str:
    cfg = view.config
    scored = int(view.summary.get("scored", 0))
    rate = float(view.summary.get("pass_rate") or 0.0) if scored else 0.0
    rate_pct = f"{rate * 100:.1f}"
    env_items = "".join(
        f"<li><code>{_e(h)}</code></li>" for h in (view.report.get("env_hashes") or [])[:5]
    ) or "<li class='muted'>n/a</li>"
    bundle_errors = "".join(
        f"<li>{_e(err)}</li>" for err in (view.report.get("bundle_errors") or [])
    )
    status = (
        "<span class='badge ok'>bundle verified</span>"
        if view.bundle_ok
        else "<span class='badge bad'>bundle failed</span>"
    )

    links = [
        ("report.md", "report.md"),
        ("events.html", "event log"),
        ("manifest.json", "manifest"),
    ]
    if (view.directory / "report.html").exists():
        links.append(("source-report.html", "source report"))
    link_html = "".join(
        f"<a href='{_e(href)}'>{_e(label)} {_icon('up')}</a>" for href, label in links
    )

    per_task_rows = [
        [
            f"<code>{_e(task_id)}</code>",
            str(row.get("attempted", 0)),
            str(row.get("scored", 0)),
            f"<span class='pass'>{row.get('passed', 0)}</span>",
            f"<span class='fail'>{row.get('failed', 0)}</span>",
            str(row.get("excluded", 0)),
        ]
        for task_id, row in sorted((view.summary.get("per_task") or {}).items())
    ]

    header = f"""
<header class="page-head reveal">
  <div>
    <div class="breadcrumb"><a href="../../dashboard.html">runs</a><span>/</span>run</div>
    <div class="run-title"><h1>{_e(view.run_id)}</h1>{status}</div>
    <div class="run-meta">
      <span>created <b>{_e(_fmt_ts(view.created_at))}</b></span>
      <span>harness <b>{_e(cfg.get('harness','—'))}</b></span>
      <span>model <b>{_e(cfg.get('model','—'))}</b></span>
      <span>provider <b>{_e(cfg.get('provider','—'))}</b></span>
    </div>
    <div class="run-links">{link_html}</div>
  </div>
</header>
"""

    summary = f"""
<div class="summary-grid">
  <div class="ring-card">
    <div class="ring" style="--p:{rate_pct}">
      <div><b>{_e(view.pass_rate_text)}</b><span>score</span></div>
    </div>
    <span class="ring-label">passed / scored</span>
  </div>
  <div class="summary-kpis">
    {_cards([
        ("passed / scored", f"{view.summary.get('passed',0)} / {view.summary.get('scored',0)}"),
        ("attempted", view.summary.get("attempted", 0)),
        ("excluded", view.summary.get("excluded", 0)),
        ("cost", f"${float(view.summary.get('cost_usd',0.0)):.4f}"),
        ("wall clock", f"{float(view.summary.get('duration_s',0.0)):.0f}s"),
    ])}
  </div>
</div>
"""

    denominator = f"""
<div class="callout good">
  {_icon("shield")}
  <p><strong>Denominator integrity.</strong> A score is only meaningful with its exclusions visible.
  Infrastructure failures are never counted as model failures; every exclusion is listed with its reason.</p>
</div>
"""

    per_task_panel = (
        "<section class='panel reveal'>"
        "<div class='panel-head'><div><div class='kicker'>breakdown</div>"
        "<h2>Per task</h2><p>Attempted, scored, passed, failed, and excluded — side by side.</p></div>"
        f"<span class='count'>{len(per_task_rows)} task(s)</span></div>"
        + _table(
            ["task", "attempted", "scored", "passed", "failed", "excluded"],
            per_task_rows,
            empty="no per-task rows recorded",
        )
        + "</section>"
    )

    trials_panel = (
        "<section class='panel reveal'>"
        "<div class='panel-head'><div><div class='kicker'>trials</div>"
        "<h2>Trials</h2><p>Every attempt with its verdict, cost, duration, and evidence links.</p></div>"
        f"<span class='count'>{len(view.results)} trial(s)</span></div>"
        + _table(
            ["task", "trial", "state", "verdict", "failure", "attempts", "cost", "duration", "evidence"],
            _trial_rows(view),
            empty="no trials recorded",
        )
        + "</section>"
    )

    exclusions_panel = (
        "<section class='panel reveal'>"
        "<div class='panel-head'><div><div class='kicker'>denominator</div>"
        "<h2>Exclusions</h2><p>Missing evidence is disclosed, never scored as a loss.</p></div>"
        f"<span class='count'>{view.summary.get('excluded', 0)} excluded</span></div>"
        f"<div class='panel-body'>{_exclusions_html(view)}</div></section>"
    )

    tamper_panel = _tamper_html(view)

    audit_panel = (
        "<details class='panel reveal'>"
        "<summary><div><div class='kicker'>event log projection</div>"
        "<h2>Automation audit</h2></div>"
        f"<span class='chip info'>from the event log</span></summary>"
        f"<div class='details-body'><pre>{_e(_audit_text(view))}</pre></div></details>"
    )

    repro_panel = (
        "<section class='panel reveal'>"
        "<div class='panel-head'><div><div class='kicker'>reproducibility</div>"
        "<h2>Reproducibility</h2><p>Pin the environment, the manifest, and the verification result.</p></div>"
        f"{status}</div>"
        "<div class='panel-body'><ul>"
        f"<li>manifest digest: <code>{_e(view.report.get('manifest_digest',''))}</code> "
        f"<button type='button' class='copy-btn' data-copy='{_e(view.report.get('manifest_digest',''))}'>"
        f"{_icon('copy')} copy</button></li>"
        + env_items
        + f"<li>bundle verification: {status}</li>"
        + (f"<li>errors:<ul>{bundle_errors}</ul></li>" if bundle_errors else "")
        + "</ul></div></section>"
    )

    artifacts_panel = (
        "<section class='panel reveal'>"
        "<div class='panel-head'><div><div class='kicker'>evidence</div>"
        "<h2>Evidence artifacts</h2><p>Content-addressed files copied out of the run.</p></div>"
        f"<span class='count'>{len(view.artifacts)} artifact(s)</span></div>"
        + _table(
            ["name", "type", "size", "sha256", "download"],
            _artifact_rows(view, rel=""),
            empty="no artifacts recorded",
        )
        + "</section>"
    )

    config_panel = (
        "<details class='panel reveal'>"
        "<summary><div><div class='kicker'>inputs</div><h2>Configuration</h2></div>"
        "<span class='chip'>json</span></summary>"
        f"<div class='details-body'><pre>{_e(json.dumps(cfg, indent=2, sort_keys=True))}</pre></div>"
        "</details>"
    )

    body = (
        header
        + summary
        + denominator
        + per_task_panel
        + trials_panel
        + exclusions_panel
        + tamper_panel
        + audit_panel
        + repro_panel
        + artifacts_panel
        + config_panel
        + f"<div class='foot'>Verify independently: <code>evalops verify "
        f"{_e(str(view.bundle_dir))}</code>. This page is generated from "
        "<code>report.json</code> + the evidence bundle.</div>"
    )
    return _page(
        f"evalops — {view.run_id}",
        body,
        "../../style.css",
        home_href="../../index.html",
        dash_href="../../dashboard.html",
        active="runs",
    )


def _events_page(view: RunView) -> str:
    events_path = view.directory / "events.jsonl"
    rows: list[str] = []
    if events_path.exists():
        with open(events_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                data = json.dumps(event.get("data", {}), sort_keys=True)
                if len(data) > 400:
                    data = data[:400] + "…"
                kind = str(event.get("kind"))
                kind_class = (
                    "bad"
                    if any(word in kind.lower() for word in ("fail", "error", "tamper"))
                    else "warn"
                    if "warn" in kind.lower()
                    else "info"
                )
                search = f"{event.get('seq')} {event.get('ts')} {kind} {event.get('trial_id') or ''} {data}".lower()
                rows.append(
                    f"<tr data-search='{_e(search)}'>"
                    f"<td class='num'>{_e(event.get('seq'))}</td>"
                    f"<td class='num'>{_e(event.get('ts'))}</td>"
                    f"<td><span class='badge {kind_class}'>{_e(kind)}</span></td>"
                    f"<td><span class='cell-muted'>{_e(event.get('trial_id') or '—')}</span></td>"
                    f"<td><code>{_e(data)}</code></td>"
                    "</tr>"
                )
                if len(rows) >= 2000:
                    rows.append("<tr><td colspan='5' class='muted'>truncated at 2000 events</td></tr>")
                    break

    event_table = (
        "<div class='table-wrap'><table id='eventsTable'><thead><tr>"
        "<th scope='col' class='num'>seq</th><th scope='col' class='num'>ts</th>"
        "<th scope='col'>kind</th><th scope='col'>trial</th><th scope='col'>data</th>"
        "</tr></thead><tbody>"
        + ("".join(rows) or "<tr><td colspan='5' class='muted'>no events</td></tr>")
        + "</tbody></table></div>"
    )
    body = f"""
<header class="page-head reveal">
  <div>
    <div class="breadcrumb"><a href="index.html">run</a><span>/</span>event log</div>
    <h1>Event log <span class="muted">· {_e(view.run_id)}</span></h1>
    <p class="page-sub">The event log is the source of truth; this page is a projection.
    Every retry, exclusion, gateway call, and integrity signal is recorded here.</p>
  </div>
  <div class="page-actions"><a class="btn btn-ghost" href="index.html">{_icon("back")} Run</a></div>
</header>
<section class="panel reveal">
  <div class="panel-head"><div><div class="kicker">trace</div><h2>Events</h2>
    <p>{len(rows)} event(s) shown, newest last.</p></div>
    <span class="count">{len(rows)} rows</span></div>
  <div class="toolbar"><label class="search">
    {_icon("search")}<input id="eventFilter" type="search" data-filter="#eventsTable tbody tr"
      placeholder="filter events (kind, trial, data)…" aria-label="Filter events">
  </label><span class="hint" data-filter-count>{len(rows)} / {len(rows)} shown</span></div>
  {event_table}
</section>
<div class="callout">
  {_icon("info")}
  <p><strong>Read the raw log.</strong> <a href="raw">Raw artifacts</a> are copied next to this
  page; <code>events.jsonl</code> remains the canonical record.</p>
</div>
"""
    return _page(
        f"evalops — {view.run_id} events",
        body,
        "../../style.css",
        home_href="../../index.html",
        dash_href="../../dashboard.html",
        active="runs",
    )


def _artifact_page(view: RunView, artifact: dict[str, Any], *, render_limit: int) -> str:
    sha = artifact.get("sha256", "")
    blob = view.blob_path(sha)
    content_html = "<p class='muted'>artifact blob not present in the run directory</p>"
    if blob:
        try:
            text = blob.read_text(encoding="utf-8")
            truncated = len(text) > render_limit
            if truncated:
                text = text[:render_limit] + "\n\n… truncated for display …"
            content_html = (
                f"<pre class='code'>{_e(text)}</pre>"
                + (
                    "<p class='muted'>Download the full file: "
                    f"<a href='raw/{_e(sha)}'>raw</a></p>"
                    if truncated
                    else ""
                )
            )
        except UnicodeDecodeError:
            content_html = (
                "<div class='panel-body'><p>Binary artifact. Use the raw download to inspect it.</p>"
                f"<a class='btn btn-ghost' href='raw/{_e(sha)}'>Download raw</a></div>"
            )
    body = f"""
<header class="page-head reveal">
  <div>
    <div class="breadcrumb"><a href="index.html">run</a><span>/</span>artifact</div>
    <h1>{_e(artifact.get('name'))}</h1>
    <div class="artifact-meta">
      <span>{_e(artifact.get('media_type',''))}</span>
      <span>{int(artifact.get('size', 0)):,} bytes</span>
      <span>sha256 {_e(_short(sha))}</span>
      <button type='button' class='copy-btn' data-copy='{_e(sha)}'>{_icon('copy')} copy hash</button>
      <a href='raw/{_e(sha)}'>raw {_icon('up')}</a>
    </div>
  </div>
</header>
<section class="panel reveal">
  <div class="panel-head"><div><div class="kicker">content</div><h2>Rendered artifact</h2>
    <p>Displayed from the content-addressed blob; the hash is the identity.</p></div></div>
  {content_html}
</section>
<div class="foot">This page is a view of the artifact, not the artifact itself. Verify with
<code>sha256sum</code> against <code>manifest.json</code>.</div>
"""
    return _page(
        f"evalops — {_e(artifact.get('name'))}",
        body,
        "../../style.css",
        home_href="../../index.html",
        dash_href="../../dashboard.html",
        active="runs",
    )


# ----------------------------------------------------------------------- build


WEB_DIR = Path(__file__).parent / "web"
DOC_SOURCES = (
    ("trust", "Trust guarantees", "TRUST.md"),
    ("architecture", "Architecture", "ARCHITECTURE.md"),
    ("limits", "Limits", "LIMITS.md"),
    ("findings", "Findings", "FINDINGS.md"),
)


def _docs_page(docs_dir: Path | None = None) -> str:
    """Render the project's own documentation into a single page.

    The docs live next to the code; the site generator publishes them so the
    product can explain itself without a second copy to keep in sync.
    """
    from evalops.markdown import render_markdown

    root = docs_dir or (WEB_DIR.parent.parent / "docs")
    if not root.is_dir():
        for candidate in (Path.cwd() / "docs", WEB_DIR.parent / "docs"):
            if candidate.is_dir():
                root = candidate
                break
    sections: list[str] = []
    toc: list[str] = []
    for anchor, title, relative in DOC_SOURCES:
        path = root / relative
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        rendered = render_markdown(text)
        rendered = rendered.replace("<table>", "<div class='table-scroll'><table>").replace("</table>", "</table></div>")
        sections.append(f"<section id='{anchor}'>{rendered}</section>")
        toc.append(f"<a href='#{anchor}'>{_e(title)}</a>")

    inner = "".join(sections) or "<p class='muted'>Documentation is not available in this install.</p>"
    body = f"""
<header class="page-head reveal">
  <div>
    <div class="eyebrow">Documentation</div>
    <h1>How the evidence works.</h1>
    <p class="page-sub">The trust contract, the architecture, the honest limits, and the findings
    from real benchmark runs — published from the same files the tests use.</p>
  </div>
  <div class="page-actions"><a class="btn btn-ghost" href="dashboard.html">Runs {_icon("arrow")}</a></div>
</header>
<div class="docs-layout">
  <aside class="docs-toc"><h2>On this page</h2>{''.join(toc)}</aside>
  <div class="docs-body">{inner}</div>
</div>
"""
    return _page("evalops — docs", body, "style.css", active="docs")


def _copy_web_assets(out: Path) -> bool:
    """Copy the landing page, explainers, and their self-hosted fonts into the site."""
    index = WEB_DIR / "index.html"
    if not index.exists():
        return False
    for page in WEB_DIR.glob("*.html"):
        if page.name.startswith("."):
            continue
        shutil.copyfile(page, out / page.name)
    fonts = WEB_DIR / "fonts"
    if fonts.is_dir():
        target = out / "fonts"
        target.mkdir(parents=True, exist_ok=True)
        for font in fonts.glob("*.woff2"):
            shutil.copyfile(font, target / font.name)
    return True


def build_site(
    runs_dir: str | Path,
    out_dir: str | Path,
    *,
    title: str = "evalops",
    render_limit: int = 262_144,
    raw_copy_limit: int = 5_242_880,
    docs_dir: str | Path | None = None,
) -> Path:
    """Generate the site. Returns the output directory.

    The front door is the landing page (`index.html`); the run dashboard is
    `dashboard.html`; the docs are `docs.html`.
    """
    out = Path(out_dir)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "style.css").write_text(STYLE, encoding="utf-8")

    runs = discover_runs(runs_dir)
    (out / "dashboard.html").write_text(_index_html(runs), encoding="utf-8")
    (out / "models.html").write_text(_models_html(runs), encoding="utf-8")
    (out / "docs.html").write_text(_docs_page(Path(docs_dir) if docs_dir else None), encoding="utf-8")
    _copy_web_assets(out)

    index_data = []
    for view in runs:
        run_out = out / "runs" / view.run_id
        run_out.mkdir(parents=True, exist_ok=True)
        (run_out / "index.html").write_text(_run_page(view), encoding="utf-8")
        (run_out / "events.html").write_text(_events_page(view), encoding="utf-8")

        if (view.directory / "report.md").exists():
            shutil.copyfile(view.directory / "report.md", run_out / "report.md")
        if (view.directory / "bundle" / "manifest.json").exists():
            shutil.copyfile(view.directory / "bundle" / "manifest.json", run_out / "manifest.json")
        if (view.directory / "report.html").exists():
            shutil.copyfile(view.directory / "report.html", run_out / "source-report.html")

        raw_dir = run_out / "raw"
        raw_dir.mkdir(exist_ok=True)
        for artifact in view.artifacts:
            sha = artifact.get("sha256", "")
            (run_out / f"artifact-{sha[:16]}.html").write_text(
                _artifact_page(view, artifact, render_limit=render_limit), encoding="utf-8"
            )
            blob = view.blob_path(sha)
            if blob and blob.stat().st_size <= raw_copy_limit:
                try:
                    shutil.copyfile(blob, raw_dir / sha)
                except OSError:
                    pass

        index_data.append(
            {
                "run_id": view.run_id,
                "created_at": view.created_at,
                "summary": view.summary,
                "audit": view.audit,
                "bundle_ok": view.bundle_ok,
                "manifest_digest": view.report.get("manifest_digest", ""),
                "trials": len(view.results),
                "artifacts": len(view.artifacts),
            }
        )

    (out / "site.json").write_text(
        json.dumps({"title": title, "runs_dir": str(runs_dir), "runs": index_data}, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return out
