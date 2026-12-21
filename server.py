#!/usr/bin/env python3
"""
OfflineDrop: throw files between your phone and your laptop over your own
Wi-Fi, hotspot or USB tethering. No internet, no accounts, no cloud.

  Phone -> Laptop : pick files on the phone, swipe the card up (or flick the phone).
  Laptop -> Phone : drop files on the laptop page, flick the card up with the mouse.

Speed: files are cut into 8 MB chunks and sent over several connections at once,
written straight to disk at the right offset, and served with sendfile().

Usage:
    python3 server.py                          # http on 8000, https on 8443
    python3 server.py 9000                     # custom port (https = port + 443)
    python3 server.py 8000 /recv/dir /share/dir

Phone -> Laptop files are saved to ~/Downloads (default).
Laptop -> Phone files are shared from ~/OfflineDrop-Share (default).

Why https? Phone browsers only give web pages the motion sensor (the "flick")
on secure pages. OfflineDrop makes a self-signed certificate for your own
laptop the first time it runs; the phone shows a one-time warning to accept.
Without a certificate the app still works, you just swipe instead of flick.
"""
import functools
import json
import mimetypes
import os
import queue
import re
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

# Show every message immediately instead of waiting for the buffer to flush.
print = functools.partial(print, flush=True)

# Windows consoles often can't print every character; never let that crash a transfer.
try:
    sys.stdout.reconfigure(errors="replace", line_buffering=True)
except Exception:
    pass

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
HTTPS_PORT = PORT + 443 if PORT + 443 < 65536 else PORT - 1
SAVE_DIR = os.path.abspath(
    os.path.expanduser(sys.argv[2] if len(sys.argv) > 2 else "~/Downloads")
)
SHARE_DIR = os.path.abspath(
    os.path.expanduser(sys.argv[3] if len(sys.argv) > 3 else "~/OfflineDrop-Share")
)
CERT_DIR = os.path.join(os.path.expanduser("~"), ".offlinedrop")
BUF = 2 * 1024 * 1024          # network <-> disk block size
HAS_PWRITE = hasattr(os, "pwrite")
HTTPS_OK = False               # set in main() once a certificate exists
LOCAL_ADDRS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
CONNECT = {"url": "", "qr": []}

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#07080c">
<title>OfflineDrop</title>
<style>
  :root {
    --bg:#0b0c0f; --surface:#13151a; --surface2:#1a1d23; --border:#262a33; --border2:#363b47;
    --ink:#eef0f4; --mut:#a3aab7; --accent:#2f61f0; --accent-hi:#3f70ff; --ok:#2fbf84; --bad:#ef6a6a;
    --r:16px; --ease:cubic-bezier(.22,1,.36,1); --spring:cubic-bezier(.34,1.56,.64,1);
    --font:-apple-system,BlinkMacSystemFont,"Segoe UI Variable","Segoe UI",system-ui,Roboto,"Helvetica Neue",Arial,sans-serif;
    --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
    color-scheme: dark;
  }
  *, *::before, *::after { box-sizing:border-box; -webkit-tap-highlight-color:transparent; min-width:0; }
  html { -webkit-text-size-adjust:100%; width:100%; max-width:100%; overflow-x:hidden; overflow-x:clip; background:var(--bg); }
  body { margin:0; width:100%; max-width:100%; min-height:100vh; min-height:100dvh; background:var(--bg); color:var(--ink);
         font:400 15px/1.5 var(--font); overflow-wrap:anywhere; overflow-x:hidden; overflow-x:clip; overscroll-behavior-y:contain; -webkit-font-smoothing:antialiased; }
  img, video, canvas, svg { max-width:100%; }

  @keyframes fadeUp { from { opacity:0; transform:translateY(10px); } to { opacity:1; transform:none; } }

  /* top bar */
  header.top { position:sticky; top:0; z-index:20; background:var(--bg); border-bottom:1px solid var(--border); padding-top:env(safe-area-inset-top); animation:fadeUp .5s var(--ease) both; }
  .topbar { max-width:1120px; margin:0 auto; display:flex; align-items:center; justify-content:space-between; gap:12px;
         padding:12px max(20px,env(safe-area-inset-right)) 12px max(20px,env(safe-area-inset-left)); }
  .brand { display:flex; align-items:center; gap:10px; font-weight:650; font-size:16px; letter-spacing:-.01em; min-width:0; }
  .brand i { width:30px; height:30px; border-radius:8px; flex:none; background:var(--accent); display:grid; place-items:center; }
  .pill { display:inline-flex; align-items:center; gap:8px; font-size:13px; color:var(--mut); padding:6px 12px; border:1px solid var(--border2); border-radius:999px; background:var(--surface); max-width:62%;
          transition:color .3s var(--ease), border-color .3s var(--ease), background .3s var(--ease); }
  .pill span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .pill i { width:8px; height:8px; border-radius:50%; background:#6b7280; flex:none; transition:background .3s var(--ease); }
  .pill.ok { color:var(--ink); border-color:rgba(47,191,132,.45); }
  .pill.ok i { background:var(--ok); }
  .pill.bad { border-color:rgba(239,106,106,.45); } .pill.bad i { background:var(--bad); }
  .pill.pop { animation:pillPop .5s var(--spring); }
  @keyframes pillPop { 0% { transform:scale(.93); } 100% { transform:none; } }

  main { width:100%; max-width:560px; margin:0 auto; display:grid; grid-template-columns:minmax(0,1fr);
         padding:24px max(20px,env(safe-area-inset-right)) max(40px,env(safe-area-inset-bottom)) max(20px,env(safe-area-inset-left)); }
  main.laptop { max-width:1120px; grid-template-columns:minmax(0,5fr) minmax(0,6fr); column-gap:24px; align-items:start; padding-top:28px; }
  main.laptop > .banner { grid-column:1 / -1; }
  .col { display:flex; flex-direction:column; min-width:0; }
  @media (max-width:860px) { main.laptop { grid-template-columns:minmax(0,1fr); max-width:560px; } }

  .banner { border:1px solid rgba(240,180,60,.4); background:rgba(240,180,60,.08); color:#f3cf86; padding:12px 14px; border-radius:12px; font-size:14px; margin-bottom:18px; }
  .banner a { color:#fff; font-weight:600; }

  /* smooth show / hide: a block grows from 0 to its natural height */
  .reveal { display:grid; grid-template-rows:0fr; opacity:0; visibility:hidden;
            transition:grid-template-rows .55s var(--ease), opacity .2s ease, margin .55s var(--ease), visibility 0s .55s; }
  .reveal.on { grid-template-rows:1fr; opacity:1; visibility:visible; transition:grid-template-rows .55s var(--ease), opacity .45s var(--ease) .06s, margin .55s var(--ease), visibility 0s 0s; }
  .reveal > .in { min-height:0; overflow:hidden; padding:30px 0; margin:-30px 0; }
  .reveal.gap.on { margin-bottom:20px; }
  .reveal.flying > .in { overflow:visible; }

  /* send panel */
  .panel { background:var(--surface); border:1px solid var(--border); border-radius:var(--r); }
  .stage { text-align:center; padding:26px 22px 22px; margin-bottom:20px; animation:fadeUp .6s var(--ease) .05s both; transition:border-color .25s var(--ease), background .25s var(--ease); }
  .stage.over { border-color:var(--accent); background:#10172b; }
  .kicker { font-size:12px; letter-spacing:.09em; text-transform:uppercase; color:var(--mut); font-weight:600; margin:0 0 8px; }
  h1 { margin:0 0 6px; font:600 26px/1.2 var(--font); letter-spacing:-.02em; transition:opacity .2s ease, transform .3s var(--ease); }
  h1.out { opacity:0; transform:translateY(-6px); }
  .dz { border:1.5px dashed var(--border2); border-radius:12px; padding:26px 18px 22px; margin-top:14px; }
  .dz-ico { width:52px; height:52px; border-radius:50%; background:var(--surface2); border:1px solid var(--border2); display:grid; place-items:center; margin:0 auto 14px; color:var(--ink); }
  .lead { margin:0 auto; max-width:34ch; color:var(--mut); font-size:14.5px; text-wrap:balance; }

  .deck { position:relative; width:min(100%,280px); aspect-ratio:4/3; margin:20px auto 0; }
  .deck::before,.deck::after { content:""; position:absolute; inset:0; border-radius:14px; background:var(--surface2); border:1px solid var(--border2); opacity:0; transform:none; transition:opacity .4s var(--ease), transform .5s var(--spring); }
  .deck.s2::before, .deck.s3::before { opacity:1; transform:translateY(9px) scale(.95); }
  .deck.s3::after { opacity:.7; transform:translateY(18px) scale(.9); }
  .card { position:absolute; inset:0; z-index:1; border-radius:14px; overflow:hidden; background:var(--surface2); border:1px solid var(--border2);
          box-shadow:0 14px 34px rgba(0,0,0,.5); touch-action:none; cursor:grab; user-select:none; -webkit-user-select:none; outline:none; will-change:transform;
          transition:transform .5s var(--spring), border-color .25s ease, box-shadow .25s ease; }
  .card.dragging { transition:border-color .25s ease, box-shadow .25s ease; cursor:grabbing; }
  .deck.armed .card { border-color:var(--ok); box-shadow:0 0 0 2px var(--ok), 0 18px 40px rgba(0,0,0,.5); }
  .card:focus-visible { box-shadow:0 0 0 3px var(--accent-hi), 0 14px 34px rgba(0,0,0,.5); }
  .card .pv { width:100%; height:100%; }
  .badge { position:absolute; z-index:3; top:-9px; right:-9px; min-width:28px; height:28px; padding:0 8px; border-radius:14px; background:var(--accent); color:#fff; font-weight:650; font-size:13px;
           display:grid; place-items:center; border:2px solid var(--surface); transform:scale(0); transition:transform .4s var(--spring); }
  .badge.on { transform:scale(1); }
  .cap { margin-top:22px; font-size:14px; color:var(--ink); font-weight:500; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; padding:0 6px; }

  .pv { position:relative; background:var(--surface2); display:grid; place-items:center; overflow:hidden; }
  .pv img,.pv video { width:100%; height:100%; object-fit:cover; display:block; opacity:0; transition:opacity .45s var(--ease); }
  .pv img.ld,.pv video.ld { opacity:1; }
  .pv .ext { font-weight:700; letter-spacing:.05em; font-size:20px; color:var(--mut); padding:8px 12px; border:1.5px solid var(--border2); border-radius:8px; max-width:90%; overflow:hidden; text-overflow:ellipsis; }

  .hint { display:flex; flex-direction:column; align-items:center; gap:2px; margin-top:12px; color:var(--mut); font-size:13.5px; transition:color .25s ease; }
  .hint svg { animation:bob 1.5s ease-in-out infinite; color:var(--accent-hi); transition:color .25s ease, transform .35s var(--spring); }
  .deck.armed ~ .hint { color:var(--ok); }
  .deck.armed ~ .hint svg { color:var(--ok); animation:none; transform:translateY(-5px); }
  @keyframes bob { 0%,100% { transform:translateY(3px); opacity:.55; } 50% { transform:translateY(-3px); opacity:1; } }

  .btn { display:inline-flex; align-items:center; justify-content:center; gap:8px; border:1px solid transparent; border-radius:10px; padding:11px 20px; font:600 15px/1 var(--font); cursor:pointer;
         background:var(--accent); color:#fff; text-decoration:none; max-width:100%; white-space:nowrap;
         transition:transform .2s var(--spring), background .2s ease, border-color .2s ease, opacity .3s ease; }
  .btn.ghost { background:var(--surface2); color:var(--ink); border-color:var(--border2); }
  .btn.sm { padding:9px 14px; font-size:14px; }
  .btn.red { background:rgba(239,106,106,.12); color:#ff9a92; border-color:rgba(239,106,106,.3); }
  .btn:active:not(:disabled) { transform:scale(.97); }
  .btn:disabled { opacity:.55; cursor:default; }
  .btn:focus-visible { outline:3px solid var(--accent-hi); outline-offset:2px; }
  @media (hover:hover) { .btn:hover:not(:disabled) { background:var(--accent-hi); } .btn.ghost:hover:not(:disabled) { background:#22262e; border-color:#4a5060; } .btn.red:hover:not(:disabled) { background:rgba(239,106,106,.2); } }
  .actions { display:flex; gap:10px; justify-content:center; align-items:center; flex-wrap:wrap; margin-top:18px; }
  #throwBtn { transition:transform .35s var(--spring), opacity .3s ease, max-width .4s var(--ease), padding .4s var(--ease), margin .4s var(--ease), background .2s ease; }
  #throwBtn.gone { height:0; opacity:0; transform:scale(.7); pointer-events:none; max-width:0; padding-left:0; padding-right:0; margin-left:-10px; overflow:hidden; border-width:0; }

  /* section headings */
  .sec { margin-bottom:24px; animation:fadeUp .6s var(--ease) .12s both; }
  .sec-head { display:flex; align-items:center; gap:8px; margin:0 0 12px 2px; }
  h2 { font-size:13px; letter-spacing:.07em; text-transform:uppercase; color:var(--mut); font-weight:650; margin:0; }
  .count { font-size:12px; font-weight:650; color:var(--ink); background:var(--surface2); border:1px solid var(--border2); border-radius:999px; padding:1px 8px; }
  .count:empty { display:none; }
  .empty { color:var(--mut); font-size:14px; text-align:center; padding:22px 16px; border:1px dashed var(--border2); border-radius:12px; animation:fadeUp .4s var(--ease) both; }

  /* connect card */
  .connect { display:flex; flex-wrap:wrap; gap:20px; align-items:center; padding:20px; }
  .connect canvas { width:min(140px,42vw); height:auto; aspect-ratio:1; border-radius:10px; background:#fff; flex:none; image-rendering:pixelated; }
  .connect > div { flex:1 1 200px; }
  .connect h3 { margin:0 0 4px; font-size:16px; font-weight:650; letter-spacing:-.01em; }
  .connect p { margin:0 0 10px; color:var(--mut); font-size:14px; }
  .connect code { display:block; font:500 13.5px var(--mono); color:var(--ink); background:var(--surface2); border:1px solid var(--border); border-radius:8px; padding:8px 10px; overflow-wrap:anywhere; }
  .connect small { display:block; margin-top:10px; color:var(--mut); font-size:12.5px; line-height:1.45; }

  /* transfers in progress */
  .flights { display:grid; gap:10px; }
  .flight { position:relative; display:flex; gap:12px; align-items:center; border:1px solid var(--border); background:var(--surface); border-radius:12px; padding:10px;
            animation:flightIn .5s var(--spring) both; transition:opacity .35s ease, transform .45s var(--ease), border-color .4s ease; }
  .flight.leaving { opacity:0; transform:translateY(-8px) scale(.97); }
  .flight.done { border-color:rgba(47,191,132,.5); }
  .flight.err { border-color:rgba(239,106,106,.5); }
  @keyframes flightIn { from { opacity:0; transform:translateY(-12px) scale(.96); } to { opacity:1; transform:none; } }
  .flight .ft { width:46px; height:46px; border-radius:8px; flex:none; }
  .flight .fm { flex:1; min-width:0; }
  .fn { font-weight:600; font-size:14px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .fs { font-size:12.5px; color:var(--mut); margin-top:2px; overflow-wrap:anywhere; transition:color .3s ease; }
  .bar { height:4px; border-radius:9px; background:var(--surface2); margin-top:8px; overflow:hidden; }
  .bar i { position:relative; display:block; height:100%; width:0; border-radius:9px; background:var(--accent-hi); transition:width .3s linear; }
  .bar i::after { content:""; position:absolute; inset:0; background:var(--ok); opacity:0; transition:opacity .4s ease; }
  .flight.done .bar i::after { opacity:1; } .flight.done .fs { color:var(--ok); }
  .flight.err .bar i { background:var(--bad); } .flight.err .fs { color:var(--bad); }
  .flight .tick { position:absolute; left:2px; top:2px; width:20px; height:20px; border-radius:50%; background:var(--ok); color:#04170f; display:grid; place-items:center; font-size:12px; font-weight:800; transform:scale(0); transition:transform .45s var(--spring); }
  .flight.done .tick { transform:scale(1); }

  /* received files */
  .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(160px,100%),1fr)); gap:12px; }
  .tile { border:1px solid var(--border); background:var(--surface); border-radius:12px; overflow:hidden; display:flex; flex-direction:column;
          transition:border-color 1.4s ease, box-shadow 1.4s ease, opacity .25s ease, transform .3s var(--ease); }
  .tile.leaving { opacity:0; transform:scale(.92); }
  .tile.enter { animation:fadeUp .5s var(--ease) both; animation-delay:calc(var(--i, 0) * 60ms); }
  .tile .pv { aspect-ratio:4/3; cursor:pointer; }
  .tile .tm { padding:10px 12px 12px; display:grid; gap:2px; }
  .tile .tn { font-weight:600; font-size:13.5px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .tile .ts { font-size:12px; color:var(--mut); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .tile .btn { margin-top:8px; width:100%; }
  .tile.land { animation:land .6s var(--spring) both; border-color:var(--ok); box-shadow:0 0 0 2px var(--ok); }
  @keyframes land { 0% { opacity:0; transform:translateY(-60px) scale(.7); } 100% { opacity:1; transform:none; } }
  .row { display:flex; align-items:center; gap:10px; justify-content:space-between; padding:10px 12px; border:1px solid var(--border); border-radius:12px; background:var(--surface); margin-bottom:8px;
         transition:opacity .25s ease, transform .3s var(--ease); animation:fadeUp .4s var(--ease) both; }
  .row.leaving { opacity:0; transform:translateX(14px); }
  .row > div { flex:1 1 auto; min-width:0; }
  .row .btn { flex:none; }
  .row .tn { font-weight:600; font-size:14px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .row .ts { color:var(--mut); font-size:12px; }

  .foot { display:flex; align-items:center; justify-content:center; gap:8px; color:var(--mut); font-size:12.5px; margin:8px 0 0; text-align:center; animation:fadeUp .6s var(--ease) .2s both; }
  [hidden] { display:none !important; }

  @media (max-width:480px) {
    main { padding-top:18px; }
    .stage { padding:22px 16px 18px; } h1 { font-size:24px; } .dz { padding:22px 14px 18px; }
    .connect { padding:16px; }
  }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation-duration:.01ms !important; animation-iteration-count:1 !important; transition-duration:.01ms !important; }
  }
</style>
</head>
<body>
<header class="top">
  <div class="topbar">
    <div class="brand"><i aria-hidden="true"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M5 8h14l-4-4M19 16H5l4 4"/></svg></i>OfflineDrop</div>
    <div class="pill" id="pill"><i></i><span id="pillText">Connecting…</span></div>
  </div>
</header>

<main id="app">
  <div class="banner" id="banner" hidden></div>

  <div class="col" id="colMain">
    <section class="panel stage" id="stage">
      <p class="kicker" id="kicker">Send</p>
      <h1 id="headline">Send a file</h1>
      <div class="reveal on" id="leadWrap"><div class="in">
        <div class="dz">
          <div class="dz-ico" aria-hidden="true"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4M6.5 9.5L12 4l5.5 5.5M5 20h14"/></svg></div>
          <p class="lead" id="lead"></p>
        </div>
      </div></div>

      <div class="reveal" id="deckWrap"><div class="in">
        <div class="deck" id="deck">
          <span class="badge" id="badge"></span>
          <div class="card" id="card" tabindex="0" role="button" aria-label="File ready to send. Swipe up to send."></div>
        </div>
        <div class="cap" id="cap"></div>
        <div class="hint" id="hint">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M6 14l6-6 6 6"/></svg>
          <span id="hintText"></span>
        </div>
      </div></div>

      <div class="actions">
        <button class="btn" id="choose">Choose files</button>
        <button class="btn ghost gone" id="throwBtn" tabindex="-1">Send now</button>
      </div>
      <input type="file" id="files" multiple hidden>
    </section>

    <section class="reveal gap" id="flightsBox"><div class="in"><div class="sec-head"><h2>Sending</h2></div><div class="flights" id="flights"></div></div></section>
  </div>

  <div class="col" id="colSide">
    <section class="reveal gap" id="connectWrap"><div class="in">
      <div class="panel connect">
        <canvas id="qr" width="1" height="1"></canvas>
        <div>
          <h3>Connect your phone</h3>
          <p>Scan the code with your phone camera, or open this address:</p>
          <code id="connUrl"></code>
          <small>The first visit shows a security warning because this is your own laptop. Tap Advanced, then Proceed.</small>
        </div>
      </div>
    </div></section>

    <section class="sec" id="inbox">
      <div class="sec-head"><h2 id="inboxHead"></h2><span class="count" id="inboxCount"></span></div>
      <div class="grid" id="inboxGrid"></div>
      <div class="empty" id="inboxEmpty"></div>
    </section>

    <section class="sec" id="shelfBox" hidden>
      <div class="sec-head"><h2>Shared with phone</h2><span class="count" id="shelfCount"></span></div>
      <div id="shelf"></div>
      <div class="empty" id="shelfEmpty">Nothing shared with the phone yet.</div>
    </section>
    <p class="foot"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>Files stay on your Wi‑Fi. Nothing goes through the internet.</p>
  </div>
</main>

<script>
const MODE = '__MODE__';
const SECURE_URL = '__SECURE__';
const isLaptop = MODE === 'laptop';
const STREAMS = 5;                       // browsers allow 6 connections per host; 1 is the live-update channel
const CHUNK = 8 * 1024 * 1024;
const BIG = 256 * 1024 * 1024;           // above this, phone saves use the browser's own streaming download
const EASE = 'cubic-bezier(.22,1,.36,1)', SPRING = 'cubic-bezier(.34,1.56,.64,1)';
const $ = id => document.getElementById(id);
const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

const fmtSize = n => n >= 1e9 ? (n/1e9).toFixed(2)+' GB' : n >= 1e6 ? (n/1e6).toFixed(1)+' MB' : Math.max(n ? 1 : 0, Math.round(n/1e3))+' KB';
const fmtRate = bps => bps >= 1e9 ? (bps/1e9).toFixed(2)+' Gbps' : (bps/1e6).toFixed(bps >= 1e8 ? 0 : 1)+' Mbps';
const kindOf = name => {
  const e = (name.split('.').pop() || '').toLowerCase();
  if (/^(jpe?g|png|gif|webp|avif|bmp|svg|heic|heif)$/.test(e)) return 'img';
  if (/^(mp4|webm|mov|m4v|mkv)$/.test(e)) return 'vid';
  return 'file';
};

function previewEl(kind, src, name) {
  const box = document.createElement('div'); box.className = 'pv';
  const icon = () => { box.innerHTML = ''; const s = document.createElement('span'); s.className = 'ext';
    s.textContent = ((name.includes('.') ? name.split('.').pop() : 'file')).slice(0, 5).toUpperCase(); box.appendChild(s); };
  if (kind === 'img' && src) { const i = new Image(); i.alt = ''; i.decoding = 'async'; i.draggable = false; i.onload = () => i.classList.add('ld'); i.onerror = icon; i.src = src; box.appendChild(i); }
  else if (kind === 'vid' && src) { const v = document.createElement('video'); v.muted = true; v.playsInline = true; v.preload = 'metadata'; v.onloadeddata = () => v.classList.add('ld'); v.onerror = icon; v.src = src + '#t=0.1'; box.appendChild(v); }
  else icon();
  return box;
}

/* smooth show/hide of a block (grid-rows trick) */
const reveal = (el, on) => el.classList.toggle('on', !!on);
/* crossfade a headline */
function setHeadline(text) {
  const h = $('headline'); if (h.textContent === text) return;
  if (reduced) { h.textContent = text; return; }
  h.classList.add('out'); setTimeout(() => { h.textContent = text; h.classList.remove('out'); }, 200);
}
/* animate children to their new positions after a change (FLIP) */
function flip(box, mutate) {
  const before = new Map([...box.children].map(c => [c, c.getBoundingClientRect()]));
  mutate();
  if (reduced) return;
  [...box.children].forEach(c => {
    const b = before.get(c); if (!b) return;
    const a = c.getBoundingClientRect(), dx = b.left - a.left, dy = b.top - a.top;
    if (dx || dy) c.animate([{ transform: 'translate(' + dx + 'px,' + dy + 'px)' }, { transform: 'none' }], { duration: 560, easing: EASE });
  });
}
const vibrate = ms => { try { navigator.vibrate && navigator.vibrate(ms); } catch (e) {} };

/* ---------------------------------------------------------------- layout & copy */
$('app').classList.toggle('laptop', isLaptop);
$('inboxHead').textContent = isLaptop ? 'Received from phone' : 'From the laptop';
$('kicker').textContent = isLaptop ? 'Send to phone' : 'Send to laptop';
const setCount = (id, n) => { $(id).textContent = n ? String(n) : ''; };
$('inboxEmpty').textContent = isLaptop ? 'Nothing received yet. Files you send from your phone will appear here.' : 'Nothing from the laptop yet.';
$('lead').textContent = isLaptop
  ? 'Drag files here, or choose them. Then flick the card up to send them to your phone.'
  : 'Choose photos or files. Swipe the card up, or flick your phone, to send them to the laptop.';
$('shelfBox').hidden = !isLaptop;

function setPill(state, text) {
  const p = $('pill'), changed = p.className.indexOf(state || 'x') < 0 || $('pillText').textContent !== text;
  p.className = 'pill ' + state; $('pillText').textContent = text;
  if (changed && !reduced) { p.classList.remove('pop'); void p.offsetWidth; p.classList.add('pop'); }
}
setPill('', 'Connecting…');

if (!isLaptop && !isSecureContext && SECURE_URL) {
  const b = $('banner'); b.hidden = false;
  b.innerHTML = 'Want to flick your phone to send? Open the <a></a> once and accept the certificate warning (Advanced, then Proceed). It is your own laptop.';
  const a = b.querySelector('a'); a.href = SECURE_URL; a.textContent = 'secure link';
}

/* ---------------------------------------------------------------- staging + gestures */
let staged = [], stagedURLs = [], throwing = false, thrownOnce = false;
let motionOn = false, motionDenied = false, sawMotion = false, motionTries = 0;
const card = $('card'), deck = $('deck');
let hintMode = '';

function stopAnims(el) { el.getAnimations().forEach(a => a.cancel()); }
function setHintText(t) { if ($('hintText').textContent !== t) $('hintText').textContent = t; }
function updateHint() {
  if (hintMode === 'armed') return setHintText('Release to send');
  setHintText(isLaptop ? 'Flick the card up with your mouse' : (motionOn && (sawMotion || performance.now() < 5000)) ? 'Swipe up, or flick your phone' : 'Swipe up to send');
}

function renderStage() {
  const has = staged.length > 0;
  reveal($('deckWrap'), has); reveal($('leadWrap'), !has);
  $('throwBtn').classList.toggle('gone', !has); $('throwBtn').tabIndex = has ? 0 : -1;
  setHeadline(has ? 'Ready to send' : (thrownOnce ? 'Send another file' : 'Send a file'));
  $('choose').textContent = has ? 'Change' : 'Choose files';
  $('choose').classList.toggle('ghost', has);
  deck.className = 'deck' + (staged.length > 2 ? ' s3' : staged.length > 1 ? ' s2' : '');
  $('badge').textContent = staged.length; $('badge').classList.toggle('on', staged.length > 1);
  stopAnims(card); card.className = 'card'; card.style.transform = ''; hintMode = '';
  card.style.visibility = has ? '' : 'hidden';
  stagedURLs.forEach(u => URL.revokeObjectURL(u)); stagedURLs = [];
  if (has) {
    card.innerHTML = '';
    const f = staged[0], k = kindOf(f.name);
    const src = (k === 'img' || k === 'vid') ? URL.createObjectURL(f) : null;
    if (src) stagedURLs.push(src);
    card.appendChild(previewEl(k, src, f.name));
    const total = staged.reduce((s, x) => s + x.size, 0);
    $('cap').textContent = staged.length === 1 ? f.name + '  ·  ' + fmtSize(f.size) : staged.length + ' files  ·  ' + fmtSize(total);
    updateHint();
    if (!reduced) card.animate([{ opacity: 0, transform: 'translateY(46px) scale(.78) rotate(-5deg)' }, { opacity: 1, transform: 'none' }], { duration: 700, easing: SPRING });
  }
}
function stage(files) { if (!files.length || throwing) return; staged = files; renderStage(); }

$('choose').onclick = () => $('files').click();
$('files').onchange = e => { stage([...e.target.files]); e.target.value = ''; };
$('throwBtn').onclick = () => throwIt(0);
card.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === 'ArrowUp' || e.key === ' ') { e.preventDefault(); throwIt(0); } });

let drag = null, raf = 0, pending = null;
function applyDrag() {
  raf = 0; if (!drag || !pending) return;
  const { dx, dy } = pending;
  card.style.transform = 'translate(' + dx * .6 + 'px,' + (dy < 0 ? dy : dy * .22) + 'px) rotate(' + dx / 28 + 'deg) scale(' + clamp(1 + Math.min(0, dy) / 800, .82, 1) + ')';
  const armed = dy < -110;
  if (armed !== (hintMode === 'armed')) { hintMode = armed ? 'armed' : ''; deck.classList.toggle('armed', armed); updateHint(); if (armed) vibrate(8); }
}
card.addEventListener('pointerdown', e => {
  if (throwing) return;
  drag = { x: e.clientX, y: e.clientY, pts: [{ x: e.clientX, y: e.clientY, t: performance.now() }] };
  card.setPointerCapture(e.pointerId); stopAnims(card); card.classList.add('dragging');
});
card.addEventListener('pointermove', e => {
  if (!drag) return;
  const now = performance.now();
  drag.pts.push({ x: e.clientX, y: e.clientY, t: now });
  while (drag.pts.length > 2 && now - drag.pts[0].t > 120) drag.pts.shift();
  pending = { dx: e.clientX - drag.x, dy: e.clientY - drag.y };
  if (!raf) raf = requestAnimationFrame(applyDrag);
});
function resetDrag() { drag = null; pending = null; card.classList.remove('dragging'); deck.classList.remove('armed'); hintMode = ''; updateHint(); }
card.addEventListener('pointerup', () => {
  if (!drag) return;
  const p = drag.pts, a = p[0], b = p[p.length - 1];
  const dx = b.x - drag.x, dy = b.y - drag.y, dt = Math.max(1, b.t - a.t);
  const vy = (b.y - a.y) / dt;                     // px per ms, negative = upward
  const go = dy < -110 || (vy < -0.55 && dy < -30);
  resetDrag();
  if (go) throwIt(dx); else card.style.transform = '';   // CSS spring carries it back
});
card.addEventListener('pointercancel', () => { resetDrag(); card.style.transform = ''; });

function throwIt(dx) {
  if (!staged.length || throwing) return;
  throwing = true;
  const files = staged; staged = [];
  vibrate(18);
  const x = clamp(dx * 2.2, -innerWidth * .4, innerWidth * .4), rot = clamp(dx / 14, -25, 25);
  const thumb = stagedURLs.length ? stagedURLs.splice(0, 1)[0] : null;
  deck.classList.remove('armed'); deck.classList.add('s1'); deck.classList.remove('s2', 's3');
  $('deckWrap').classList.add('flying');
  stopAnims(card); card.style.transition = 'none';
  const cur = getComputedStyle(card).transform;
  card.style.transform = cur === 'none' ? '' : cur;
  const anim = card.animate([
    { transform: cur === 'none' ? 'none' : cur, opacity: 1, offset: 0 },
    { transform: 'translate(' + x * .45 + 'px,-14vh) scale(.92) rotate(' + rot * .5 + 'deg)', opacity: 1, offset: .35 },
    { transform: 'translate(' + x + 'px,-85vh) scale(.42) rotate(' + rot + 'deg)', opacity: 0, offset: 1 }
  ], { duration: reduced ? 1 : 720, easing: 'cubic-bezier(.45,.05,.55,.95)', fill: 'forwards' });
  sendFiles(files, thumb);
  setTimeout(() => { thrownOnce = true; throwing = false; card.style.transition = ''; renderStage(); setTimeout(() => $('deckWrap').classList.remove('flying'), 700); }, reduced ? 1 : 640);
}

/* flick the phone. Turns itself on: silently where the browser allows it,
   otherwise on the very first tap anywhere (iOS shows one system prompt, once). */
let lastFlick = 0;
function onMotion(e) {
  let m = 0;
  const a = e.acceleration, g = e.accelerationIncludingGravity;
  if (a && a.x != null) m = Math.hypot(a.x, a.y, a.z);
  else if (g && g.x != null) m = Math.abs(Math.hypot(g.x, g.y, g.z) - 9.81);
  else return;
  if (!sawMotion) { sawMotion = true; updateHint(); }
  const now = performance.now();
  if (m > 20 && staged.length && !throwing && now - lastFlick > 1200 && !document.hidden) { lastFlick = now; throwIt(0); }
}
async function enableMotion() {
  if (motionOn || motionDenied || motionTries > 3) return motionOn;
  motionTries++;
  try {
    if (typeof DeviceMotionEvent === 'undefined') { motionDenied = true; return false; }
    if (typeof DeviceMotionEvent.requestPermission === 'function') {
      const r = await DeviceMotionEvent.requestPermission();      // called synchronously inside a tap, as iOS requires
      if (r === 'denied') { motionDenied = true; updateHint(); return false; }
      if (r !== 'granted') return false;
    }
    window.addEventListener('devicemotion', onMotion); motionOn = true; updateHint();
    setTimeout(updateHint, 4200);
    return true;
  } catch (e) { return false; }
}
if (!isLaptop && isSecureContext && typeof DeviceMotionEvent !== 'undefined') {
  enableMotion();
  const first = () => { if (motionOn || motionDenied || motionTries > 3) { document.removeEventListener('click', first, true); document.removeEventListener('touchend', first, true); return; } enableMotion(); };
  document.addEventListener('click', first, true); document.addEventListener('touchend', first, true);
}

/* laptop: drag files in */
if (isLaptop) {
  const st = $('stage');
  ['dragenter', 'dragover'].forEach(t => window.addEventListener(t, e => { e.preventDefault(); st.classList.add('over'); }));
  ['dragleave', 'drop'].forEach(t => window.addEventListener(t, e => { e.preventDefault(); if (t === 'drop' || e.target === document.documentElement) st.classList.remove('over'); }));
  window.addEventListener('drop', e => { const fl = [...(e.dataTransfer ? e.dataTransfer.files : [])]; stage(fl); });
}

/* ---------------------------------------------------------------- transfer engine (parallel chunks) */
function addFlight(files, total, thumb) {
  const row = document.createElement('div'); row.className = 'flight';
  const k = kindOf(files[0].name);
  const t = previewEl(k, thumb, files[0].name); t.classList.add('ft'); row.appendChild(t);
  const tick = document.createElement('span'); tick.className = 'tick'; tick.textContent = '✓'; row.appendChild(tick);
  const fm = document.createElement('div'); fm.className = 'fm';
  fm.innerHTML = '<div class="fn"></div><div class="fs">Starting…</div><div class="bar"><i></i></div>';
  fm.querySelector('.fn').textContent = files.length === 1 ? files[0].name : files.length + ' files';
  row.appendChild(fm);
  const list = $('flights');
  flip(list, () => list.prepend(row)); reveal($('flightsBox'), true);
  const bar = fm.querySelector('.bar i'), fs = fm.querySelector('.fs');
  const cleanup = () => setTimeout(() => {
    row.classList.add('leaving');
    setTimeout(() => { flip(list, () => row.remove()); if (thumb) URL.revokeObjectURL(thumb); if (!list.children.length) reveal($('flightsBox'), false); }, 420);
  }, 12000);
  return {
    progress(p, txt) { bar.style.width = (p * 100).toFixed(1) + '%'; fs.textContent = Math.round(p * 100) + '%  ·  ' + txt; },
    done(txt) { row.classList.add('done'); bar.style.width = '100%'; fs.textContent = txt; vibrate(12); cleanup(); },
    fail(txt) { row.classList.add('err'); fs.textContent = txt; cleanup(); }
  };
}

function xhrSend(url, body, onProg) {
  return new Promise((res, rej) => {
    const x = new XMLHttpRequest(); x.open('POST', url);
    x.upload.onprogress = e => onProg(e.loaded);
    x.onload = () => x.status === 200 ? res(x.responseText) : rej(new Error('HTTP ' + x.status));
    x.onerror = () => rej(new Error('Connection lost'));
    x.send(body);
  });
}

async function sendFiles(files, thumb) {
  const total = files.reduce((s, f) => s + f.size, 0);
  const fl = addFlight(files, total, thumb);
  const dest = isLaptop ? 'share' : 'save';
  const chunk = total > 1.5e9 ? 2 * CHUNK : CHUNK;
  const states = files.map(f => ({ f, id: null, init: null }));
  const tasks = [];
  states.forEach(s => {
    if (s.f.size <= chunk) tasks.push({ s, off: 0, len: s.f.size, single: true, last: 0 });
    else for (let off = 0; off < s.f.size; off += chunk) tasks.push({ s, off, len: Math.min(chunk, s.f.size - off), last: 0 });
  });
  let sent = 0, next = 0, err = null;
  const t0 = performance.now();
  let lt = t0, ls = 0, ema = 0;
  const tick = setInterval(() => {
    const n = performance.now(), inst = (sent - ls) * 8 / ((n - lt) / 1000); lt = n; ls = sent;
    ema = ema ? ema * .6 + inst * .4 : inst;
    fl.progress(total ? Math.min(1, sent / total) : 1, fmtRate(ema));
  }, 250);
  let wake = null; try { if (navigator.wakeLock) wake = await navigator.wakeLock.request('screen'); } catch (e) {}

  async function run(t) {
    for (let attempt = 0; ; attempt++) {
      try {
        const body = t.s.f.slice(t.off, t.off + t.len);
        const prog = loaded => { sent += loaded - t.last; t.last = loaded; };
        if (t.single) {
          await xhrSend('/put?dest=' + dest + '&name=' + encodeURIComponent(t.s.f.name), body, prog);
        } else {
          if (!t.s.init) t.s.init = fetch('/init?dest=' + dest + '&size=' + t.s.f.size + '&name=' + encodeURIComponent(t.s.f.name), { method: 'POST' })
            .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); });
          const info = await t.s.init;
          await xhrSend('/chunk?id=' + info.id + '&offset=' + t.off, body, prog);
        }
        sent += t.len - t.last; t.last = t.len;
        return;
      } catch (e) {
        sent -= t.last; t.last = 0;
        if (attempt >= 3) throw e;
        if (!t.single && String(e.message).includes('HTTP 404')) throw e;
        await new Promise(r => setTimeout(r, 250 * (attempt + 1)));
      }
    }
  }
  async function worker() { while (!err) { const i = next++; if (i >= tasks.length) return; try { await run(tasks[i]); } catch (e) { err = e; } } }
  await Promise.all(Array.from({ length: Math.max(1, Math.min(STREAMS, tasks.length)) }, worker));
  clearInterval(tick); if (wake) try { wake.release(); } catch (e) {}
  const secs = Math.max(.001, (performance.now() - t0) / 1000);
  if (err) fl.fail('Failed: ' + err.message);
  else fl.done('Delivered  ·  ' + fmtSize(total) + ' in ' + secs.toFixed(1) + ' s  ·  avg ' + fmtRate(total * 8 / secs));
  if (isLaptop) refreshShelf();
}

/* ---------------------------------------------------------------- lists (received / shelf) */
function syncList(box, items, keyFn, build, state) {
  const first = !state.init; state.init = true;
  const keep = new Set(items.map(keyFn));
  [...box.children].filter(el => !el.classList.contains('leaving') && !keep.has(el.dataset.k)).forEach(el => {
    el.classList.add('leaving'); setTimeout(() => flip(box, () => el.remove()), reduced ? 1 : 280);
  });
  const have = new Set([...box.children].map(e => e.dataset.k));
  const add = items.filter(i => !have.has(keyFn(i))).reverse();
  if (!add.length) return;
  const place = () => add.forEach((i, n) => {
    const el = build(i, !first); el.dataset.k = keyFn(i);
    if (first) { el.classList.add('enter'); el.style.setProperty('--i', add.length - 1 - n); }
    box.prepend(el);
    if (!first) setTimeout(() => el.classList.remove('land'), 6000);
  });
  if (first) place(); else flip(box, place);
}
function tile(src, kind, name, size, extra, fresh) {
  const t = document.createElement('div'); t.className = 'tile' + (fresh ? ' land' : '');
  const pv = previewEl(kind, src, name); t.appendChild(pv);
  const tm = document.createElement('div'); tm.className = 'tm';
  const n = document.createElement('div'); n.className = 'tn'; n.textContent = name; n.title = name;
  const s = document.createElement('div'); s.className = 'ts'; s.textContent = fmtSize(size) + (extra ? '  ·  ' + extra : '');
  tm.appendChild(n); tm.appendChild(s); t.appendChild(tm);
  return { t, pv, tm };
}

const recvState = {}, shelfState = {};
let lastRecvJSON = '', lastShelfJSON = '';

async function refreshReceived() {
  try {
    const r = await fetch('/received', { cache: 'no-store' }); if (!r.ok) return;
    const data = await r.json();
    const j = JSON.stringify(data.files.map(f => f.id)); if (j === lastRecvJSON) return; lastRecvJSON = j;
    const had = recvState.init && data.files.length;
    syncList($('inboxGrid'), data.files, f => String(f.id), (f, fresh) => {
      const src = '/preview?id=' + f.id;
      const { t, pv, tm } = tile(src, kindOf(f.name), f.name, f.size, 'saved to ' + data.dir.split(/[\\/]/).slice(-1)[0], fresh);
      pv.onclick = () => window.open(src, '_blank');
      const b = document.createElement('button'); b.className = 'btn ghost sm'; b.textContent = 'Show in folder';
      b.onclick = () => fetch('/reveal?id=' + f.id, { method: 'POST' });
      tm.appendChild(b); return t;
    }, recvState);
    $('inboxEmpty').hidden = data.files.length > 0; setCount('inboxCount', data.files.length);
    if (had && !reduced) { const p = $('pill'); p.classList.remove('pop'); void p.offsetWidth; p.classList.add('pop'); vibrate(10); }
  } catch (e) {}
}

async function refreshShelf() {
  try {
    const r = await fetch('/files', { cache: 'no-store' }); if (!r.ok) return;
    const text = await r.text(); if (text === lastShelfJSON) return; lastShelfJSON = text;
    const files = JSON.parse(text);
    if (isLaptop) {
      syncList($('shelf'), files, f => f.name, f => {
        const row = document.createElement('div'); row.className = 'row';
        const d = document.createElement('div');
        d.innerHTML = '<div class="tn"></div><div class="ts"></div>';
        d.children[0].textContent = f.name; d.children[1].textContent = fmtSize(f.size);
        const b = document.createElement('button'); b.className = 'btn red sm'; b.textContent = 'Stop sharing';
        b.onclick = async () => { await fetch('/delete?name=' + encodeURIComponent(f.name), { method: 'POST' }); lastShelfJSON = ''; refreshShelf(); };
        row.appendChild(d); row.appendChild(b); return row;
      }, shelfState);
      $('shelfEmpty').hidden = files.length > 0; setCount('shelfCount', files.length);
    } else {
      syncList($('inboxGrid'), files, f => f.name, (f, fresh) => {
        const { t, tm } = tile('/download?inline=1&name=' + encodeURIComponent(f.name), kindOf(f.name), f.name, f.size, '', fresh);
        const b = document.createElement('button'); b.className = 'btn sm'; b.textContent = 'Save';
        b.onclick = () => saveToPhone(f, b);
        tm.appendChild(b); return t;
      }, shelfState);
      $('inboxEmpty').hidden = files.length > 0; setCount('inboxCount', files.length);
    }
  } catch (e) {}
}

function triggerDownload(href, name, revoke) {
  const a = document.createElement('a'); a.href = href; a.download = name; a.style.display = 'none';
  document.body.appendChild(a); a.click(); a.remove();
  if (revoke) setTimeout(() => URL.revokeObjectURL(href), 60000);
}
async function saveToPhone(item, btn) {
  const url = '/download?name=' + encodeURIComponent(item.name);
  btn.disabled = true;
  try {
    if (item.size > BIG) {
      triggerDownload(url, item.name); btn.textContent = 'Saving…';
      setTimeout(() => { btn.disabled = false; btn.textContent = 'Save again'; }, 3000); return;
    }
    const parts = Math.max(1, Math.min(STREAMS, Math.ceil(item.size / (2 * 1024 * 1024))));
    const per = Math.ceil(item.size / parts); let got = 0; const t0 = performance.now();
    const bufs = await Promise.all(Array.from({ length: parts }, async (_, i) => {
      const a = i * per, b = Math.min(item.size - 1, a + per - 1); if (a > b) return [];
      const r = await fetch(url, { headers: { Range: 'bytes=' + a + '-' + b } });
      if (r.status !== 206 && r.status !== 200) throw new Error('HTTP ' + r.status);
      const rd = r.body.getReader(), out = [];
      for (;;) {
        const { done, value } = await rd.read(); if (done) break;
        out.push(value); got += value.length;
        btn.textContent = Math.round(got / Math.max(1, item.size) * 100) + '%  ·  ' + fmtRate(got * 8 / ((performance.now() - t0) / 1000));
      }
      return out;
    }));
    triggerDownload(URL.createObjectURL(new Blob(bufs.flat())), item.name, true);
    btn.textContent = 'Saved ✓  ' + fmtRate(item.size * 8 / ((performance.now() - t0) / 1000)); vibrate(12);
    setTimeout(() => { btn.disabled = false; btn.textContent = 'Save again'; }, 4000);
  } catch (e) { btn.disabled = false; btn.textContent = 'Retry save'; }
}

/* ---------------------------------------------------------------- live link to the other device */
async function drawQR() {
  try {
    const r = await fetch('/info', { cache: 'no-store' }); if (!r.ok) return;
    const info = await r.json(); if (!info.qr || !info.qr.length) return;
    const n = info.qr.length, q = 3, s = 5, c = $('qr'); c.width = c.height = (n + q * 2) * s;
    const g = c.getContext('2d'); g.fillStyle = '#fff'; g.fillRect(0, 0, c.width, c.height); g.fillStyle = '#000';
    info.qr.forEach((row, y) => [...row].forEach((v, x) => { if (v === '1') g.fillRect((x + q) * s, (y + q) * s, s, s); }));
    $('connUrl').textContent = info.url;
  } catch (e) {}
}
let es = null;
function connect() {
  es = new EventSource('/events');
  es.addEventListener('hello', e => {
    const d = JSON.parse(e.data);
    if (!isLaptop) setPill('ok', 'Connected  ·  ' + d.host);
    refreshShelf(); if (isLaptop) refreshReceived();
  });
  es.addEventListener('peers', e => {
    const d = JSON.parse(e.data);
    if (d.phones.length) { setPill('ok', d.phones[0] + (d.phones.length > 1 ? ' +' + (d.phones.length - 1) : '') + ' connected'); reveal($('connectWrap'), false); }
    else { setPill('', 'Waiting for your phone…'); reveal($('connectWrap'), true); drawQR(); }
  });
  es.addEventListener('received', () => refreshReceived());
  es.addEventListener('shared', () => refreshShelf());
  es.addEventListener('unshared', () => refreshShelf());
  es.onerror = () => { setPill('bad', 'Reconnecting…'); };
}
connect();
setInterval(refreshShelf, 5000);          // also picks up files dropped into the share folder by hand
renderStage();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def safe_name(raw: str) -> str:
    name = os.path.basename(unquote(raw).replace("\\", "/")) or "file"
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(". ") or "file"
    return name[:200]


def unique_path(directory: str, name: str) -> str:
    base, ext = os.path.splitext(name)
    path = os.path.join(directory, name)
    n = 1
    while os.path.exists(path) or os.path.exists(path + ".part"):
        path = os.path.join(directory, f"{base} ({n}){ext}")
        n += 1
    return path


def list_shared():
    items = []
    try:
        for entry in os.scandir(SHARE_DIR):
            if (entry.is_file() and not entry.name.endswith(".part")
                    and not entry.name.startswith(".")):
                st = entry.stat()
                items.append({"name": entry.name, "size": st.st_size, "mtime": st.st_mtime})
    except OSError:
        pass
    items.sort(key=lambda i: i["mtime"], reverse=True)
    for i in items:
        del i["mtime"]
    return items


def device_label(ua: str) -> str:
    if "iPhone" in ua:
        return "iPhone"
    if "iPad" in ua:
        return "iPad"
    m = re.search(r"Android[^;)]*;\s*([^;)]+?)(?:\s+Build|[;)])", ua)
    if m and m.group(1).strip() not in ("K", "wv"):
        return m.group(1).strip()
    if "Android" in ua:
        return "Android phone"
    return "Phone"


def reveal(path: str):
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select," + os.path.normpath(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Live link between the two pages (server-sent events)
# ---------------------------------------------------------------------------
class Client:
    def __init__(self, kind, label):
        self.kind, self.label = kind, label
        self.q = queue.Queue(maxsize=500)


class Hub:
    def __init__(self):
        self.lock = threading.Lock()
        self.clients = set()

    @staticmethod
    def _frame(event, data):
        return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()

    def _phones(self):
        return [c.label for c in self.clients if c.kind == "phone"]

    def add(self, kind, label):
        c = Client(kind, label)
        with self.lock:
            self.clients.add(c)
            peers = self._phones()
        if kind == "phone":
            self.send("laptop", "peers", {"phones": peers})
        else:
            c.q.put(self._frame("peers", {"phones": peers}))
        return c

    def remove(self, c):
        with self.lock:
            self.clients.discard(c)
            peers = self._phones()
        if c.kind == "phone":
            self.send("laptop", "peers", {"phones": peers})

    def send(self, kind, event, data):
        frame = self._frame(event, data)
        with self.lock:
            targets = [c for c in self.clients if c.kind == kind]
        for c in targets:
            try:
                c.q.put_nowait(frame)
            except queue.Full:
                pass


HUB = Hub()


# ---------------------------------------------------------------------------
# Receiving files: chunks arrive on several connections, land at their offset
# ---------------------------------------------------------------------------
RECEIVED = []                      # files received from phones during this run
RECEIVED_LOCK = threading.Lock()
UPLOADS = {}                       # id -> Upload (chunked transfers in progress)
UPLOADS_LOCK = threading.Lock()


class Upload:
    def __init__(self, kind, name, size):
        self.kind = kind           # "save" (phone -> laptop) or "share" (laptop -> phone)
        directory = SAVE_DIR if kind == "save" else SHARE_DIR
        self.dest = unique_path(directory, name)
        self.part = self.dest + ".part"
        self.size = size
        self.received = 0
        self.offsets = set()
        self.finished = False
        self.lock = threading.Lock()
        self.wlock = threading.Lock()
        self.t0 = time.time()
        self.touched = self.t0
        self.f = open(self.part, "wb")
        if size:
            self.f.truncate(size)
        self.fd = self.f.fileno()

    def write(self, offset, mv):
        if HAS_PWRITE:
            done = 0
            while done < len(mv):
                done += os.pwrite(self.fd, mv[done:], offset + done)
        else:
            with self.wlock:
                self.f.seek(offset)
                self.f.write(mv)

    def mark(self, offset, length):
        """Record a finished chunk. Returns True exactly once: when the file is complete."""
        with self.lock:
            self.touched = time.time()
            if offset not in self.offsets:
                self.offsets.add(offset)
                self.received += length
            if self.received >= self.size and not self.finished:
                self.finished = True
                self.f.close()
                os.replace(self.part, self.dest)
                return True
        return False

    def abort(self):
        with self.lock:
            self.finished = True
            try:
                self.f.close()
            except OSError:
                pass
            try:
                os.remove(self.part)
            except OSError:
                pass


def sweep_uploads():
    cutoff = time.time() - 3600
    with UPLOADS_LOCK:
        stale = [k for k, u in UPLOADS.items() if u.finished or u.touched < cutoff]
        for k in stale:
            u = UPLOADS.pop(k)
            if not u.finished:
                u.abort()


def announce_done(up):
    secs = max(time.time() - up.t0, 0.001)
    name = os.path.basename(up.dest)
    label = "RECEIVED" if up.kind == "save" else "SHARED"
    print(f"  [{label}] {name}  {up.size/1e6:.1f} MB  "
          f"({up.size/1e6/secs:.0f} MB/s, {up.size*8/secs/1e9:.2f} Gbps)")
    if up.kind == "save":
        item = {"id": secrets.token_hex(6), "name": name, "size": up.size,
                "time": time.time(), "path": up.dest}
        with RECEIVED_LOCK:
            RECEIVED.append(item)
        HUB.send("laptop", "received", {"id": item["id"]})
    else:
        HUB.send("phone", "shared", {"name": name})


# ---------------------------------------------------------------------------
# HTTPS: a self-signed certificate for this laptop, made once
# ---------------------------------------------------------------------------
def _make_cert_cryptography(cert_path, key_path, ips, host):
    import datetime
    import ipaddress
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OfflineDrop")])
    san = [x509.DNSName("localhost")]
    if host:
        san.append(x509.DNSName(host))
    san += [x509.IPAddress(ipaddress.ip_address(i)) for i in ["127.0.0.1"] + ips]
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=825))
            .add_extension(x509.SubjectAlternativeName(san), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM,
                                  serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))


def _make_cert_openssl(cert_path, key_path, ips, host):
    san = ["DNS:localhost", "IP:127.0.0.1"] + (["DNS:" + host] if host else []) + ["IP:" + i for i in ips]
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-keyout", key_path, "-out", cert_path, "-days", "825",
         "-subj", "/CN=OfflineDrop", "-addext", "subjectAltName=" + ",".join(san)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)


def tls_context(ips):
    """Return an SSLContext for the https listener, or None if no certificate is possible."""
    try:
        os.makedirs(CERT_DIR, exist_ok=True)
        cert_path, key_path = os.path.join(CERT_DIR, "cert.pem"), os.path.join(CERT_DIR, "key.pem")
        meta_path = os.path.join(CERT_DIR, "cert.json")
        host = socket.gethostname()
        have = None
        try:
            with open(meta_path) as f:
                have = json.load(f)
        except (OSError, ValueError):
            pass
        fresh = (have and os.path.exists(cert_path) and os.path.exists(key_path)
                 and set(ips) <= set(have.get("ips", [])) and time.time() - have.get("made", 0) < 700 * 86400)
        if not fresh:
            all_ips = sorted(set(ips) | set((have or {}).get("ips", [])))
            try:
                _make_cert_cryptography(cert_path, key_path, all_ips, host)
            except ImportError:
                _make_cert_openssl(cert_path, key_path, all_ips, host)
            with open(meta_path, "w") as f:
                json.dump({"ips": all_ips, "made": time.time()}, f)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert_path, key_path)
        return ctx
    except Exception as e:
        print(f"  (https is off: could not make a certificate: {e})")
        return None


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def handle_error(self, request, client_address):
        pass  # dropped connections and unaccepted certificates are normal here


class TLSServer(QuietServer):
    def __init__(self, addr, handler, ctx):
        self.ctx = ctx
        super().__init__(addr, handler)

    def get_request(self):
        sock, addr = self.socket.accept()
        return self.ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr


# ---------------------------------------------------------------------------
# The web server
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        conn = self.request
        if isinstance(conn, ssl.SSLSocket):
            conn.settimeout(15)
            conn.do_handshake()      # done here, in the connection's own thread
            conn.settimeout(None)
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        super().setup()

    def log_message(self, *_):
        pass  # keep the terminal clean; we print our own lines

    def _is_local(self):
        # True only when the request comes from the laptop itself.
        return self.client_address[0] in LOCAL_ADDRS

    def _reply(self, code, body=b"", ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._reply(code, json.dumps(obj).encode(), "application/json")

    def _deny(self):
        self.close_connection = True
        self._reply(403, b"Only the laptop can do this")

    def _q(self, key, default=""):
        return parse_qs(urlparse(self.path).query).get(key, [default])[0]

    # ---- routing ----------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            mode = "laptop" if self._is_local() else "phone"
            secure = ""
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if HTTPS_OK and host and not host.startswith("["):
                secure = f"https://{host}:{HTTPS_PORT}"
            html = PAGE.replace("__MODE__", mode).replace("__SECURE__", secure)
            self._reply(200, html.encode(), "text/html; charset=utf-8")
        elif path == "/events":
            self._events()
        elif path == "/files":
            self._json(list_shared())
        elif path == "/info":
            if not self._is_local():
                return self._deny()
            self._json(CONNECT)
        elif path == "/received":
            if not self._is_local():
                return self._deny()
            with RECEIVED_LOCK:
                items = [{k: v for k, v in i.items() if k != "path"}
                         for i in reversed(RECEIVED) if os.path.exists(i["path"])][:100]
            self._json({"dir": SAVE_DIR, "files": items, "now": time.time()})
        elif path == "/preview":
            if not self._is_local():
                return self._deny()
            with RECEIVED_LOCK:
                item = next((i for i in RECEIVED if i["id"] == self._q("id")), None)
            if not item or not os.path.isfile(item["path"]):
                return self._reply(404, b"File not found")
            self._serve_file(item["path"], item["name"], inline=True)
        elif path == "/download":
            name = os.path.basename(self._q("name"))
            p = os.path.join(SHARE_DIR, name)
            if not name or name.endswith(".part") or not os.path.isfile(p):
                return self._reply(404, b"File not found")
            self._serve_file(p, name, inline=self._q("inline") == "1")
        else:
            self._reply(404, b"Not found")

    def do_POST(self):
        path = urlparse(self.path).path
        if path in ("/put", "/init", "/chunk"):
            kind = self._q("dest", "save")
            if kind not in ("save", "share") or (kind == "share" and not self._is_local()):
                return self._deny()
            if path == "/put":
                return self._put(kind)
            if path == "/init":
                return self._init(kind)
            return self._chunk()
        if path in ("/delete", "/reveal"):
            if not self._is_local():
                return self._deny()
            return self._delete() if path == "/delete" else self._reveal()
        self.close_connection = True
        self._reply(404, b"Not found")

    # ---- receiving --------------------------------------------------------
    def _length(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n < 0:
                raise ValueError
            return n
        except ValueError:
            return None

    def _drain(self, up, offset, length):
        """Read `length` body bytes and write them into the file at `offset`."""
        buf = bytearray(max(1, min(BUF, length)))
        mv = memoryview(buf)
        remaining, pos = length, offset
        while remaining > 0:
            n = self.rfile.readinto(mv[:min(len(buf), remaining)])
            if not n:
                raise ConnectionError("client disconnected")
            up.write(pos, mv[:n])
            pos += n
            remaining -= n

    def _put(self, kind):
        """Whole file in one request (small files)."""
        length = self._length()
        if length is None:
            self.close_connection = True
            return self._reply(400, b"Bad length")
        name = safe_name(self._q("name", "file"))
        try:
            up = Upload(kind, name, length)
        except OSError as e:
            print(f"  [FAILED] {name}: {e}")
            self.close_connection = True
            return self._reply(500, b"Cannot write file")
        try:
            self._drain(up, 0, length)
            up.mark(0, length)
        except Exception as e:
            up.abort()
            print(f"  [FAILED] {name}: {e}")
            self.close_connection = True
            return
        self._reply(200, b"ok")
        announce_done(up)

    def _init(self, kind):
        """Start a big file: reserve space, hand back an id the chunks refer to."""
        try:
            size = int(self._q("size", "-1"))
        except ValueError:
            size = -1
        if size < 0:
            return self._reply(400, b"Bad size")
        sweep_uploads()
        name = safe_name(self._q("name", "file"))
        try:
            up = Upload(kind, name, size)
        except OSError as e:
            print(f"  [FAILED] {name}: {e}")
            return self._reply(500, b"Cannot write file")
        uid = secrets.token_hex(8)
        with UPLOADS_LOCK:
            UPLOADS[uid] = up
        print(f"  [RECEIVING] {name}  {size/1e6:.1f} MB" if kind == "save" else f"  [SHARING] {name}  {size/1e6:.1f} MB")
        self._json({"id": uid})

    def _chunk(self):
        with UPLOADS_LOCK:
            up = UPLOADS.get(self._q("id"))
        length = self._length()
        try:
            offset = int(self._q("offset", "-1"))
        except ValueError:
            offset = -1
        if up is None or up.finished:
            self.close_connection = True
            return self._reply(404, b"Unknown transfer")
        if length is None or offset < 0 or offset + length > up.size:
            self.close_connection = True
            return self._reply(400, b"Bad range")
        try:
            self._drain(up, offset, length)
        except Exception as e:
            print(f"  [RETRY] {os.path.basename(up.dest)}: {e}")
            self.close_connection = True
            return
        complete = up.mark(offset, length)
        self._reply(200, b"ok")
        if complete:
            announce_done(up)

    # ---- managing the shelf ----------------------------------------------
    def _delete(self):
        name = os.path.basename(self._q("name"))
        path = os.path.join(SHARE_DIR, name)
        if name and os.path.isfile(path):
            try:
                os.remove(path)
                print(f"  [UNSHARED] {name}")
                HUB.send("phone", "unshared", {"name": name})
                return self._reply(200, b"ok")
            except OSError as e:
                print(f"  [FAILED] could not remove {name}: {e}")
                return self._reply(500, b"Could not remove")
        self._reply(404, b"File not found")

    def _reveal(self):
        with RECEIVED_LOCK:
            item = next((i for i in RECEIVED if i["id"] == self._q("id")), None)
        if item and os.path.exists(item["path"]):
            reveal(item["path"])
            return self._reply(200, b"ok")
        self._reply(404, b"File not found")

    # ---- live events ------------------------------------------------------
    def _events(self):
        kind = "laptop" if self._is_local() else "phone"
        client = HUB.add(kind, device_label(self.headers.get("User-Agent", "")) if kind == "phone" else "Laptop")
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(Hub._frame("hello", {"host": socket.gethostname(), "kind": kind}))
            while True:
                try:
                    self.wfile.write(client.q.get(timeout=10))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
        except OSError:
            pass
        finally:
            HUB.remove(client)

    # ---- sending ----------------------------------------------------------
    def _serve_file(self, path, name, inline):
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes=") and size > 0:
            try:
                a, b = rng[6:].split(",")[0].split("-", 1)
                if a == "":
                    start, end = max(0, size - int(b)), size - 1
                else:
                    start = int(a)
                    end = min(int(b), size - 1) if b else size - 1
                code = 206
            except ValueError:
                start, end, code = 0, size - 1, 200
            if code == 206 and (start > end or start >= size):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        length = max(0, end - start + 1)
        ctype = (mimetypes.guess_type(name)[0] or "application/octet-stream") if inline else "application/octet-stream"
        ascii_name = name.encode("ascii", "replace").decode().replace('"', "_")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Disposition",
                         f"{'inline' if inline else 'attachment'}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if length == 0:
            return
        t0 = time.time()
        whole = code == 200 and not inline
        if whole:
            print(f"  [SENDING] {name}  {size/1e6:.1f} MB")
        try:
            self._stream(path, start, length)
        except OSError as e:
            if whole:
                print(f"  [FAILED] {name}: {e}")
            self.close_connection = True
            return
        if whole:
            secs = max(time.time() - t0, 0.001)
            print(f"  [SENT] {name}  {size/1e6:.1f} MB  ({size/1e6/secs:.0f} MB/s, {size*8/secs/1e9:.2f} Gbps)")

    def _stream(self, path, start, length):
        sock = self.connection
        with open(path, "rb") as f:
            if hasattr(os, "sendfile") and not isinstance(sock, ssl.SSLSocket):
                off, rem, fd = start, length, f.fileno()
                while rem > 0:
                    n = os.sendfile(sock.fileno(), fd, off, min(rem, 1 << 30))
                    if n == 0:
                        break
                    off += n
                    rem -= n
            else:
                f.seek(start)
                buf = bytearray(max(1, min(BUF, length)))
                mv = memoryview(buf)
                rem = length
                while rem > 0:
                    n = f.readinto(mv[:min(len(buf), rem)])
                    if not n:
                        break
                    sock.sendall(mv[:n])
                    rem -= n


# ---------------------------------------------------------------------------
# Tiny QR code generator (byte mode, error correction level M, versions 1-6),
# so the startup window can show a code the phone camera can scan.
# The structure follows Project Nayuki's MIT-licensed QR Code generator.
# ---------------------------------------------------------------------------
_QR_ECC_PER_BLOCK = [10, 16, 26, 18, 24, 16]  # level M, versions 1..6
_QR_NUM_BLOCKS = [1, 1, 1, 2, 2, 4]


def _gf_mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree):
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 2)
    return result


def _rs_remainder(data, divisor):
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


def make_qr(text):
    """Return the QR code for `text` as a list of rows of booleans (True = dark)."""
    data = text.encode("utf-8")
    for ver in range(1, 7):
        raw = (16 * ver + 128) * ver + 64
        if ver >= 2:
            num_align = ver // 7 + 2
            raw -= (25 * num_align - 10) * num_align - 55
        capacity = raw // 8 - _QR_ECC_PER_BLOCK[ver - 1] * _QR_NUM_BLOCKS[ver - 1]
        if 4 + 8 + len(data) * 8 <= capacity * 8:
            break
    else:
        raise ValueError("text too long for the built-in QR generator")
    size = ver * 4 + 17

    # 1. Data bits: mode (byte), length, payload, terminator, padding.
    bits = []

    def put(value, count):
        bits.extend((value >> i) & 1 for i in range(count - 1, -1, -1))

    put(0b0100, 4)
    put(len(data), 8)
    for b in data:
        put(b, 8)
    put(0, min(4, capacity * 8 - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    pad = 0xEC
    while len(bits) < capacity * 8:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    codewords = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]

    # 2. Error correction, split into blocks and interleaved.
    num_blocks = _QR_NUM_BLOCKS[ver - 1]
    ecc_len = _QR_ECC_PER_BLOCK[ver - 1]
    short_blocks = num_blocks - (raw // 8) % num_blocks
    short_len = (raw // 8) // num_blocks - ecc_len
    divisor = _rs_divisor(ecc_len)
    blocks, k = [], 0
    for i in range(num_blocks):
        d_len = short_len + (0 if i < short_blocks else 1)
        d = codewords[k:k + d_len]
        k += d_len
        ecc = _rs_remainder(d, divisor)
        if i < short_blocks:
            d = d + [0]  # placeholder so all blocks line up; skipped below
        blocks.append(d + ecc)
    final = []
    for i in range(len(blocks[0])):
        for j, blk in enumerate(blocks):
            if i != short_len or j >= short_blocks:
                final.append(blk[i])

    # 3. Fixed patterns.
    modules = [[False] * size for _ in range(size)]
    is_fn = [[False] * size for _ in range(size)]

    def set_fn(x, y, dark):
        modules[y][x] = dark
        is_fn[y][x] = True

    for i in range(size):
        set_fn(6, i, i % 2 == 0)
        set_fn(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    set_fn(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    if ver >= 2:
        cx = cy = size - 7
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                set_fn(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(grid, mask, mark):
        data_bits = mask  # error correction level M has format code 0b00
        rem = data_bits
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        fb = ((data_bits << 10) | rem) ^ 0x5412

        def put_fmt(x, y, dark):
            grid[y][x] = dark
            if mark:
                is_fn[y][x] = True

        bit = lambda i: ((fb >> i) & 1) != 0
        for i in range(6):
            put_fmt(8, i, bit(i))
        put_fmt(8, 7, bit(6))
        put_fmt(8, 8, bit(7))
        put_fmt(7, 8, bit(8))
        for i in range(9, 15):
            put_fmt(14 - i, 8, bit(i))
        for i in range(8):
            put_fmt(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            put_fmt(8, size - 15 + i, bit(i))
        put_fmt(8, size - 8, True)

    draw_format(modules, 0, True)

    # 4. Place the data bits in the zigzag pattern.
    all_bits = [(cw >> (7 - i)) & 1 for cw in final for i in range(8)]
    idx = 0
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vert if upward else vert
                if not is_fn[y][x] and idx < len(all_bits):
                    modules[y][x] = bool(all_bits[idx])
                    idx += 1
        right -= 2

    # 5. Pick the best of the 8 masks.
    def masked(m):
        grid = [row[:] for row in modules]
        for y in range(size):
            for x in range(size):
                if is_fn[y][x]:
                    continue
                inv = (
                    (x + y) % 2 == 0, y % 2 == 0, x % 3 == 0, (x + y) % 3 == 0,
                    (x // 3 + y // 3) % 2 == 0, x * y % 2 + x * y % 3 == 0,
                    (x * y % 2 + x * y % 3) % 2 == 0, ((x + y) % 2 + x * y % 3) % 2 == 0,
                )[m]
                grid[y][x] = grid[y][x] != inv
        draw_format(grid, m, False)
        return grid

    def penalty(g):
        score = 0
        for lines in (g, [list(c) for c in zip(*g)]):
            for line in lines:
                run = 1
                for i in range(1, size):
                    if line[i] == line[i - 1]:
                        run += 1
                        score += 3 if run == 5 else (1 if run > 5 else 0)
                    else:
                        run = 1
                s = "".join("1" if v else "0" for v in line)
                score += 40 * (s.count("10111010000") + s.count("00001011101"))
        for y in range(size - 1):
            for x in range(size - 1):
                if g[y][x] == g[y][x + 1] == g[y + 1][x] == g[y + 1][x + 1]:
                    score += 3
        dark = sum(sum(row) for row in g)
        total = size * size
        score += ((abs(dark * 20 - total * 10) + total - 1) // total - 1) * 10
        return score

    return min((masked(m) for m in range(8)), key=penalty)


def qr_lines(text, quiet=2):
    """Render a QR code as lines of text that a phone camera can scan."""
    m = make_qr(text)
    width = len(m) + 2 * quiet
    grid = [[False] * width for _ in range(quiet)]
    grid += [[False] * quiet + row + [False] * quiet for row in m]
    grid += [[False] * width for _ in range(quiet)]
    if len(grid) % 2:
        grid.append([False] * width)

    use_color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    if use_color and os.name == "nt":
        os.system("")  # switches on ANSI colour support in the Windows console
    try:
        "█▀▄".encode(sys.stdout.encoding or "utf-8")
        use_blocks = True
    except (UnicodeError, LookupError):
        use_blocks = False

    lines = []
    if use_blocks:
        for y in range(0, len(grid), 2):
            row = ""
            for x in range(width):
                top, bottom = grid[y][x], grid[y + 1][x]
                if use_color:  # black on white, works on any terminal theme
                    row += "█" if top and bottom else "▀" if top else "▄" if bottom else " "
                else:  # assume a dark terminal: light modules are the filled ones
                    row += " " if top and bottom else "▄" if top else "▀" if bottom else "█"
            lines.append("\x1b[30;47m" + row + "\x1b[0m" if use_color else row)
    else:
        for row in grid:
            if use_color:
                lines.append("".join("\x1b[40m  " if v else "\x1b[47m  " for v in row) + "\x1b[0m")
            else:
                lines.append("".join("  " if v else "##" for v in row))
    return lines




def local_ips():
    ips = []
    # Trick: no packets are sent, it just asks the OS which interface would be used.
    for target in ("10.255.255.255", "172.20.10.1", "192.168.255.255"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((target, 1))
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
        except OSError:
            pass
    return ips


def main():
    global HTTPS_OK
    os.makedirs(SAVE_DIR, exist_ok=True)
    os.makedirs(SHARE_DIR, exist_ok=True)
    ips = local_ips()
    LOCAL_ADDRS.update(ips)

    http_server = QuietServer(("0.0.0.0", PORT), Handler)
    https_server = None
    ctx = tls_context(ips)
    if ctx:
        try:
            https_server = TLSServer(("0.0.0.0", HTTPS_PORT), Handler, ctx)
            HTTPS_OK = True
        except OSError as e:
            print(f"  (https is off: port {HTTPS_PORT} is busy: {e})")

    print("\n  OfflineDrop is running")
    print(f"  Phone -> laptop files are saved to: {SAVE_DIR}")
    print(f"  Laptop -> phone files are shared from: {SHARE_DIR}\n")
    print("  On THIS laptop, open this to send files to your phone:")
    print(f"    http://localhost:{PORT}\n")
    if ips:
        primary = f"https://{ips[0]}:{HTTPS_PORT}" if HTTPS_OK else f"http://{ips[0]}:{PORT}"
        CONNECT["url"] = primary
        try:
            CONNECT["qr"] = ["".join("1" if v else "0" for v in row) for row in make_qr(primary)]
        except Exception:
            pass
        print("  On your PHONE, scan the QR code with the camera,")
        print("  or open Safari/Chrome and type the address:")
        print(f"\n    {primary}\n")
        try:
            for line in qr_lines(primary):
                print("    " + line)
        except Exception:
            pass  # the QR code is a convenience; the address above still works
        if HTTPS_OK:
            print("\n  The phone shows a security warning the first time. That is your own")
            print("  laptop: tap Advanced, then Proceed. It lets you flick the phone to send.")
            print(f"  (No flick needed? http://{ips[0]}:{PORT} works too, with swipe only.)")
    else:
        print("  Couldn't detect an IP. Connect both devices to the same network,")
        print(f"  find the laptop's IP address, and open http://<that-ip>:{PORT} on the phone.")
    print("\n  Press Ctrl+C to stop.\n")

    if https_server:
        threading.Thread(target=https_server.serve_forever, daemon=True).start()

    # Open the laptop page automatically (harmless if it fails).
    try:
        threading.Timer(0.5, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()
    except Exception:
        pass

    try:
        http_server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.")


if __name__ == "__main__":
    main()
