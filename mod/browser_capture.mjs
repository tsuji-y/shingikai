#!/usr/bin/env node
/**
 * Zero-dependency real Google Chrome CDP capture script for Tier C agencies
 * (meti, mofa, jftc, soumu).
 *
 * Outputs schema v2 JSON bundles directly ingestible by `mod/ingest_pages.py`.
 * Strictly serial, 2.0-2.5s interval, never bypasses CAPTCHAs or bot challenges.
 *
 * Usage:
 *   node mod/browser_capture.mjs --probe https://www.meti.go.jp/committee/gaiyou/index.html,...
 *   node mod/browser_capture.mjs --capture --agency meti \
 *     --index-urls https://www.meti.go.jp/committee/gaiyou/index.html \
 *     --prefixes /shingikai/,/committee/ \
 *     --max-pages 15 --max-pdfs 25 --out /tmp/meti_bundle.json
 */

import { spawn } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';

const DEFAULT_CHROME_BIN = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const DEFAULT_PROFILE_DIR = path.join(
  os.homedir(),
  'Library',
  'Application Support',
  'shingikai-tierc',
  'chrome-profile',
);
const MAX_RECORD_BYTES = 50 * 1024 * 1024;
const MAX_PART_BYTES = 45 * 1024 * 1024;
const MIN_DELAY_MS = 2000;
const JITTER_MS = 500;
const EXIT_OK = 0;
const EXIT_ERROR = 1;
const EXIT_BLOCKED = 3;

const NON_HTML_EXT = new Set([
  'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'zip', 'csv', 'txt',
  'jpg', 'jpeg', 'png', 'gif', 'svg', 'xml', 'rdf', 'rss', 'mp4', 'mp3',
  'ico', 'css', 'js', 'json', 'woff', 'woff2', 'ttf', 'eot', 'webm',
]);

const NAV_EXCLUDE_SELECTOR = [
  'header', 'footer', 'nav', 'aside',
  '[role="navigation"]', '[role="banner"]', '[role="contentinfo"]', '[role="search"]',
  '#header', '#footer', '#gnav', '#gnavi', '#global_nav', '#global_navi', '#global-nav', '#groval_navi',
  '#hMenu', '#hTool', '#sidenav', '#side-nav',
  '.pan', '.pankuzu', '.breadcrumb', '.breadcrumbs', '.topicpath', '.boxAdobe', '.sub-menu',
].join(', ');

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const politeDelay = () => sleep(MIN_DELAY_MS + Math.floor(Math.random() * JITTER_MS));

function parseArgs(argv) {
  const args = {
    probe: '',
    capture: false,
    agency: '',
    indexUrls: '',
    prefixes: '',
    maxPages: 15,
    maxPdfs: 20,
    skipUrlsFile: '',
    extraHtmlUrlsFile: '',
    out: '',
    chromeBin: DEFAULT_CHROME_BIN,
    profileDir: DEFAULT_PROFILE_DIR,
    port: 0,
    headed: false,
    cdpUrl: '',
  };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--probe') args.probe = argv[++i] || '';
    else if (a === '--capture') args.capture = true;
    else if (a === '--agency') args.agency = argv[++i] || '';
    else if (a === '--index-urls') args.indexUrls = argv[++i] || '';
    else if (a === '--prefixes') args.prefixes = argv[++i] || '';
    else if (a === '--max-pages') args.maxPages = Number(argv[++i] || '15');
    else if (a === '--max-pdfs') args.maxPdfs = Number(argv[++i] || '20');
    else if (a === '--skip-urls-file') args.skipUrlsFile = argv[++i] || '';
    else if (a === '--extra-html-urls-file') args.extraHtmlUrlsFile = argv[++i] || '';
    else if (a === '--out') args.out = argv[++i] || '';
    else if (a === '--chrome-bin') args.chromeBin = argv[++i] || DEFAULT_CHROME_BIN;
    else if (a === '--profile-dir') args.profileDir = argv[++i] || DEFAULT_PROFILE_DIR;
    else if (a === '--port') args.port = Number(argv[++i] || '0');
    else if (a === '--headless') args.headed = false;
    else if (a === '--headed') args.headed = true;
    else if (a === '--cdp-url') args.cdpUrl = (argv[++i] || '').replace(/\/+$/, '');
    else if (a === '--help' || a === '-h') {
      console.log('See top of mod/browser_capture.mjs for CLI usage.');
      process.exit(0);
    } else {
      throw new Error(`Unknown argument: ${a}`);
    }
  }
  return args;
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      const port = addr && typeof addr === 'object' ? addr.port : 0;
      srv.close(() => resolve(port));
    });
  });
}

async function waitForCdp(baseUrl, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  let lastErr = '';
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`${baseUrl}/json/version`);
      if (res.ok) return await res.json();
      lastErr = `HTTP ${res.status}`;
    } catch (e) {
      lastErr = String(e);
    }
    await sleep(250);
  }
  throw new Error(`Timed out waiting for Chrome CDP at ${baseUrl}: ${lastErr}`);
}

async function launchChrome({ chromeBin, profileDir, port, headed }) {
  fs.mkdirSync(profileDir, { recursive: true });
  const actualPort = port > 0 ? port : await getFreePort();
  const chromeArgs = [
    `--remote-debugging-port=${actualPort}`,
    '--remote-debugging-address=127.0.0.1',
    `--user-data-dir=${profileDir}`,
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-background-networking',
    '--disable-sync',
    '--lang=ja-JP',
    'about:blank',
  ];
  if (!headed) {
    chromeArgs.unshift('--headless=new');
  }
  const proc = spawn(chromeBin, chromeArgs, {
    stdio: ['ignore', 'ignore', 'pipe'],
  });
  let stderrBuf = '';
  proc.stderr.on('data', (chunk) => {
    if (stderrBuf.length < 4000) stderrBuf += chunk.toString('utf8');
  });
  const baseUrl = `http://127.0.0.1:${actualPort}`;
  try {
    const version = await waitForCdp(baseUrl, 15000);
    return { proc, baseUrl, version, owned: true, stderr: () => stderrBuf };
  } catch (e) {
    try { proc.kill('SIGTERM'); } catch (_) {}
    throw new Error(`${e.message}\nChrome stderr: ${stderrBuf}`);
  }
}

async function openTab(baseUrl) {
  let res = await fetch(`${baseUrl}/json/new?about:blank`, { method: 'PUT' });
  if (!res.ok) {
    res = await fetch(`${baseUrl}/json/new?about:blank`, { method: 'GET' });
  }
  if (!res.ok) {
    throw new Error(`Failed to open CDP tab: HTTP ${res.status}`);
  }
  return await res.json();
}

async function closeTab(baseUrl, tabId) {
  if (!tabId) return;
  try {
    await fetch(`${baseUrl}/json/close/${tabId}`, { method: 'GET' });
  } catch (_) {}
}

class CdpClient {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.ws = null;
    this.nextId = 1;
    this.pending = new Map();
    this.listeners = new Map();
  }

  async connect() {
    await new Promise((resolve, reject) => {
      const ws = new WebSocket(this.wsUrl);
      this.ws = ws;
      ws.addEventListener('open', () => resolve(), { once: true });
      ws.addEventListener('error', (ev) => reject(new Error(`CDP WebSocket error: ${ev.message || ev}`)), { once: true });
      ws.addEventListener('message', (ev) => {
        let msg;
        try {
          msg = JSON.parse(String(ev.data));
        } catch (_) {
          return;
        }
        if (msg.id && this.pending.has(msg.id)) {
          const { resolve: res, reject: rej } = this.pending.get(msg.id);
          this.pending.delete(msg.id);
          if (msg.error) rej(new Error(`CDP ${msg.error.code}: ${msg.error.message}`));
          else res(msg.result);
        } else if (msg.method) {
          const set = this.listeners.get(msg.method);
          if (set) {
            for (const fn of [...set]) fn(msg.params || {});
          }
        }
      });
      ws.addEventListener('close', () => {
        for (const [, { reject: rej }] of this.pending) {
          rej(new Error('CDP WebSocket closed'));
        }
        this.pending.clear();
      });
    });
  }

  on(method, fn) {
    if (!this.listeners.has(method)) this.listeners.set(method, new Set());
    this.listeners.get(method).add(fn);
    return () => this.listeners.get(method)?.delete(fn);
  }

  send(method, params = {}, timeoutMs = 45000) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP timeout on ${method}`));
      }, timeoutMs);
      this.pending.set(id, {
        resolve: (v) => { clearTimeout(timer); resolve(v); },
        reject: (e) => { clearTimeout(timer); reject(e); },
      });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async eval(expression, timeoutMs = 60000) {
    const res = await this.send(
      'Runtime.evaluate',
      {
        expression,
        awaitPromise: true,
        returnByValue: true,
      },
      timeoutMs,
    );
    if (res.exceptionDetails) {
      const desc = res.exceptionDetails.exception?.description || res.exceptionDetails.text || 'JS exception';
      throw new Error(desc);
    }
    return res.result?.value;
  }

  close() {
    try { this.ws?.close(); } catch (_) {}
  }
}

function normalizeUrlObj(raw, base) {
  const u = new URL(raw, base);
  u.hash = '';
  return u;
}

function classifyPath(pathname) {
  const lower = pathname.toLowerCase();
  if (lower.endsWith('.pdf')) return 'pdf';
  if (lower.endsWith('.html') || lower.endsWith('.htm') || lower.endsWith('/')) return 'html';
  const last = pathname.split('/').pop() || '';
  if (!last.includes('.')) return 'html';
  const ext = last.split('.').pop()?.toLowerCase() || '';
  if (NON_HTML_EXT.has(ext)) return 'other';
  return 'other';
}

function matchesPrefix(pathname, prefixes) {
  if (!prefixes.length) return true;
  return prefixes.some((p) => pathname.startsWith(p));
}

function isBotChallenge(status, cfMitigated, bytesLen, title, bodySnippet) {
  if (status === 429) return `HTTP 429`;
  if (cfMitigated) return `cf-mitigated=${cfMitigated}`;
  if (status === 200 && bytesLen === 0) return 'empty 200 body';
  const hay = `${title || ''}\n${(bodySnippet || '').slice(0, 4000)}`;
  if (/Just a moment\.\.\.|Attention Required!\s*\|\s*Cloudflare|cf-browser-verification|challenge-platform\/h\//i.test(hay)) {
    return 'Cloudflare challenge page';
  }
  if (/<title[^>]*>\s*Access Denied\s*<\/title>|You don't have permission to access.*on this server/i.test(hay)) {
    return 'Access Denied (WAF/Akamai/CloudFront)';
  }
  if (/Pardon Our Interruption|Bot Protection|g-recaptcha|h-captcha|cf-turnstile/i.test(hay)) {
    return 'CAPTCHA / bot verification page';
  }
  return '';
}

function decodeHtmlSnippet(b64, contentType) {
  const buf = Buffer.from(b64, 'base64');
  const ctMatch = /charset=([A-Za-z0-9_-]+)/i.exec(contentType || '');
  const headAscii = buf.subarray(0, 2048).toString('latin1');
  const metaMatch = /charset=["']?([A-Za-z0-9_-]+)/i.exec(headAscii);
  const rawEnc = (ctMatch?.[1] || metaMatch?.[1] || 'utf-8').toLowerCase();
  let enc = 'utf-8';
  if (rawEnc.includes('shift') || rawEnc === 'sjis' || rawEnc === 'cp932' || rawEnc === 'windows-31j' || rawEnc === 'ms932') {
    enc = 'shift_jis';
  } else if (rawEnc.includes('euc')) {
    enc = 'euc-jp';
  }
  try {
    return new TextDecoder(enc).decode(buf.subarray(0, 16384));
  } catch (_) {
    return buf.subarray(0, 16384).toString('utf8');
  }
}

async function navigateAndInspect(cdp, targetUrl, timeoutMs = 30000) {
  let mainStatus = 0;
  let mainHeaders = {};
  let mainUrl = targetUrl;
  let docRequestId = null;

  const offResp = cdp.on('Network.responseReceived', (params) => {
    if (params.type === 'Document' && !params.frameId) return;
    if (params.type === 'Document') {
      if (!docRequestId || params.requestId === docRequestId) {
        docRequestId = params.requestId;
        mainStatus = params.response?.status || 0;
        mainUrl = params.response?.url || targetUrl;
        const h = params.response?.headers || {};
        mainHeaders = {};
        for (const [k, v] of Object.entries(h)) mainHeaders[k.toLowerCase()] = String(v);
      }
    }
  });
  const offReq = cdp.on('Network.requestWillBeSent', (params) => {
    if (params.type === 'Document' && !docRequestId) {
      docRequestId = params.requestId;
    }
  });

  let loadResolve;
  const loadPromise = new Promise((resolve) => {
    loadResolve = resolve;
  });
  const offLoad = cdp.on('Page.loadEventFired', () => loadResolve(true));
  const timer = setTimeout(() => loadResolve(false), timeoutMs);

  try {
    const nav = await cdp.send('Page.navigate', { url: targetUrl }, timeoutMs);
    if (nav.errorText) {
      return {
        url: targetUrl,
        finalUrl: targetUrl,
        status: mainStatus,
        headers: mainHeaders,
        error: nav.errorText,
        loaded: false,
      };
    }
    const loaded = await loadPromise;
    await sleep(1000);
    const meta = await cdp.eval(`(() => {
      const excludeSel = ${JSON.stringify(NAV_EXCLUDE_SELECTOR)};
      const links = Array.from(document.querySelectorAll('a[href]'))
        .filter((a) => {
          const hit = a.closest(excludeSel);
          return !hit || /^(HTML|BODY|MAIN)$/.test(hit.tagName);
        })
        .map((a) => a.getAttribute('href'))
        .filter(Boolean);
      return {
        href: location.href,
        origin: location.origin,
        title: document.title || '',
        bodyLen: (document.documentElement?.outerHTML || '').length,
        bodySnippet: (document.documentElement?.outerHTML || '').slice(0, 4000),
        links,
      };
    })()`).catch((e) => ({ href: mainUrl, origin: '', title: '', bodyLen: 0, bodySnippet: '', links: [], evalError: String(e) }));

    return {
      url: targetUrl,
      finalUrl: meta.href || mainUrl,
      origin: meta.origin || '',
      status: mainStatus,
      headers: mainHeaders,
      title: meta.title || '',
      bodyLen: meta.bodyLen || 0,
      bodySnippet: meta.bodySnippet || '',
      links: meta.links || [],
      loaded,
      evalError: meta.evalError || '',
    };
  } finally {
    clearTimeout(timer);
    offResp();
    offReq();
    offLoad();
  }
}

async function fetchInPage(cdp, rawUrl, maxRecordBytes = MAX_RECORD_BYTES) {
  const CHUNK_CHARS = 2_000_000;
  const expr = `(async () => {
    const rawUrl = ${JSON.stringify(rawUrl)};
    const maxBytes = ${JSON.stringify(maxRecordBytes)};
    const u = new URL(rawUrl, location.href);
    u.hash = '';
    const pathAndQuery = u.pathname + u.search;
    const fetchedAt = new Date().toISOString();
    window.__shingikaiBuf = '';
    try {
      const res = await fetch(u.href, { credentials: 'same-origin' });
      const ct = res.headers.get('content-type') || '';
      const lm = res.headers.get('last-modified') || '';
      const cfMit = res.headers.get('cf-mitigated') || '';
      const cl = Number(res.headers.get('content-length') || '0');
      if (cl > maxBytes) {
        return { url: u.href, path: pathAndQuery, status: res.status, content_type: ct, last_modified: lm || null, cf_mitigated: cfMit || null, fetched_at: fetchedAt, bytes: cl, skipped_reason: 'exceeds_max_bytes', b64Len: 0 };
      }
      const buf = await res.arrayBuffer();
      if (buf.byteLength > maxBytes) {
        return { url: u.href, path: pathAndQuery, status: res.status, content_type: ct, last_modified: lm || null, cf_mitigated: cfMit || null, fetched_at: fetchedAt, bytes: buf.byteLength, skipped_reason: 'exceeds_max_bytes', b64Len: 0 };
      }
      const bytes = new Uint8Array(buf);
      let binary = '';
      for (let i = 0; i < bytes.length; i += 0x8000) {
        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
      }
      const b64 = btoa(binary);
      window.__shingikaiBuf = b64;
      const isPdf = ct.toLowerCase().includes('application/pdf') || u.pathname.toLowerCase().endsWith('.pdf');
      return {
        url: u.href,
        path: pathAndQuery,
        status: res.status,
        content_type: ct,
        last_modified: lm || null,
        cf_mitigated: cfMit || null,
        fetched_at: fetchedAt,
        bytes: bytes.length,
        kind: isPdf ? 'pdf' : 'html',
        b64Len: b64.length,
      };
    } catch (e) {
      window.__shingikaiBuf = '';
      return { url: u.href, path: pathAndQuery, status: 0, error: String(e), fetched_at: fetchedAt, b64Len: 0 };
    }
  })()`;
  const meta = await cdp.eval(expr, 90000);
  const b64Len = meta?.b64Len || 0;
  try {
    if (b64Len > 0) {
      const chunks = [];
      for (let offset = 0; offset < b64Len; offset += CHUNK_CHARS) {
        const end = Math.min(offset + CHUNK_CHARS, b64Len);
        const chunk = await cdp.eval(`window.__shingikaiBuf.slice(${offset}, ${end})`, 30000);
        chunks.push(chunk || '');
      }
      meta.body_b64 = chunks.join('');
    }
  } finally {
    await cdp.eval(`(window.__shingikaiBuf = '', true)`, 10000).catch(() => {});
  }
  if (meta && 'b64Len' in meta) delete meta.b64Len;
  return meta;
}

async function extractLinksFromHtmlInPage(cdp, b64, contentType, baseUrl) {
  const expr = `(() => {
    const b64 = ${JSON.stringify(b64)};
    const ct = ${JSON.stringify(contentType || '')};
    const base = ${JSON.stringify(baseUrl)};
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const ctM = /charset=([A-Za-z0-9_-]+)/i.exec(ct);
    const headStr = new TextDecoder('latin1').decode(bytes.subarray(0, 2048));
    const metaM = /charset=["']?([A-Za-z0-9_-]+)/i.exec(headStr);
    const rawEnc = ((ctM && ctM[1]) || (metaM && metaM[1]) || 'utf-8').toLowerCase();
    let enc = 'utf-8';
    if (rawEnc.includes('shift') || rawEnc === 'sjis' || rawEnc === 'cp932' || rawEnc === 'windows-31j' || rawEnc === 'ms932') enc = 'shift_jis';
    else if (rawEnc.includes('euc')) enc = 'euc-jp';
    let html;
    try { html = new TextDecoder(enc).decode(bytes); } catch (_) { html = new TextDecoder('utf-8').decode(bytes); }
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const excludeSel = ${JSON.stringify(NAV_EXCLUDE_SELECTOR)};
    const out = [];
    for (const a of doc.querySelectorAll('a[href]')) {
      const hit = a.closest(excludeSel);
      if (hit && !/^(HTML|BODY|MAIN)$/.test(hit.tagName)) continue;
      const h = a.getAttribute('href');
      if (!h || h.startsWith('#') || h.startsWith('javascript:') || h.startsWith('mailto:')) continue;
      try {
        const u = new URL(h, base);
        u.hash = '';
        out.push(u.href);
      } catch (_) {}
    }
    return out;
  })()`;
  return await cdp.eval(expr, 30000);
}

function buildSkipSet(skipFile) {
  const s = new Set();
  if (!skipFile || !fs.existsSync(skipFile)) return s;
  const arr = JSON.parse(fs.readFileSync(skipFile, 'utf8'));
  for (const item of arr) {
    if (!item) continue;
    s.add(String(item));
    try {
      const u = new URL(String(item), 'https://placeholder.local');
      if (u.origin !== 'https://placeholder.local') {
        s.add(u.href);
        s.add(u.pathname + u.search);
        s.add(u.pathname);
      } else {
        s.add(u.pathname + u.search);
        s.add(u.pathname);
      }
    } catch (_) {}
  }
  return s;
}

function isSkipped(rawUrl, skipSet) {
  if (skipSet.has(rawUrl)) return true;
  try {
    const u = new URL(rawUrl);
    if (skipSet.has(u.pathname + u.search) || skipSet.has(u.pathname)) return true;
  } catch (_) {}
  return false;
}

function splitParts(records, maxPartBytes = MAX_PART_BYTES) {
  const parts = [];
  let current = [];
  let approx = 256;
  for (const rec of records) {
    const recLen = JSON.stringify(rec).length + 2;
    if (current.length > 0 && approx + recLen > maxPartBytes) {
      parts.push(current);
      current = [];
      approx = 256;
    }
    current.push(rec);
    approx += recLen;
  }
  if (current.length > 0 || parts.length === 0) parts.push(current);
  return parts;
}

function writeBundles(outPath, { agency, origin, records }) {
  const dir = path.dirname(outPath);
  fs.mkdirSync(dir, { recursive: true });
  const ext = path.extname(outPath) || '.json';
  const stem = path.basename(outPath, ext);
  const parts = splitParts(records);
  const written = [];
  const capturedAt = new Date().toISOString();
  for (let i = 0; i < parts.length; i++) {
    const fname = parts.length === 1 ? `${stem}${ext}` : `${stem}_p${String(i + 1).padStart(3, '0')}${ext}`;
    const fullPath = path.join(dir, fname);
    const envelope = {
      version: 2,
      agency,
      origin,
      council: '',
      captured_at: capturedAt,
      part: i + 1,
      total_parts: parts.length,
      records: parts[i],
    };
    fs.writeFileSync(fullPath, JSON.stringify(envelope), 'utf8');
    written.push(fullPath);
  }
  return written;
}

async function runProbe(cdp, urls) {
  const results = [];
  let anyBlocked = false;
  for (let i = 0; i < urls.length; i++) {
    const url = urls[i];
    if (i > 0) await politeDelay();
    const nav = await navigateAndInspect(cdp, url);
    const cf = nav.headers['cf-mitigated'] || '';
    const challenge = isBotChallenge(nav.status, cf, nav.bodyLen, nav.title, nav.bodySnippet);
    let origin = '';
    try { origin = new URL(nav.finalUrl || url).origin; } catch (_) {}
    const sameOriginLinks = [];
    const seen = new Set();
    for (const h of nav.links || []) {
      if (h.startsWith('#') || h.startsWith('javascript:') || h.startsWith('mailto:')) continue;
      try {
        const u = normalizeUrlObj(h, nav.finalUrl || url);
        if (origin && u.origin !== origin) continue;
        const p = u.pathname + u.search;
        if (!seen.has(p)) {
          seen.add(p);
          sameOriginLinks.push(p);
        }
      } catch (_) {}
    }
    const blocked = Boolean(challenge) || nav.status === 403 || nav.status === 429 || nav.status === 0;
    if (blocked) anyBlocked = true;
    results.push({
      url,
      finalUrl: nav.finalUrl,
      status: nav.status,
      cf_mitigated: cf,
      title: nav.title,
      bytes: nav.bodyLen,
      content_type: nav.headers['content-type'] || '',
      last_modified: nav.headers['last-modified'] || '',
      challenge: challenge || '',
      blocked,
      error: nav.error || nav.evalError || '',
      same_origin_link_count: sameOriginLinks.length,
      sample_links: sameOriginLinks.slice(0, 30),
    });
  }
  console.log(JSON.stringify({ mode: 'probe', results }, null, 2));
  return anyBlocked ? EXIT_BLOCKED : EXIT_OK;
}

async function runCapture(cdp, args) {
  const indexUrls = args.indexUrls.split(',').map((s) => s.trim()).filter(Boolean);
  const prefixes = args.prefixes.split(',').map((s) => s.trim()).filter(Boolean);
  if (!args.agency || !indexUrls.length || !args.out) {
    throw new Error('--capture requires --agency, --index-urls, and --out');
  }
  const skipSet = buildSkipSet(args.skipUrlsFile);
  const indexSet = new Set();
  for (const u of indexUrls) {
    try {
      const parsed = new URL(u);
      indexSet.add(parsed.href);
      indexSet.add(parsed.pathname);
    } catch (_) {
      indexSet.add(u);
    }
  }

  let primaryOrigin = new URL(indexUrls[0]).origin;
  const records = [];
  const fetchedSet = new Set();
  const htmlQueue = [];
  const pdfQueue = [];
  const queuedHtml = new Set();
  const queuedPdf = new Set();
  let consecutive403 = 0;
  let stoppedReason = '';
  let blocked = false;

  const enqueueLinks = (links, baseOrigin) => {
    for (const raw of links) {
      let u;
      try { u = normalizeUrlObj(raw, baseOrigin); } catch (_) { continue; }
      if (u.origin !== primaryOrigin) continue;
      if (u.search) continue;
      const kind = classifyPath(u.pathname);
      if (kind === 'pdf') {
        if (!queuedPdf.has(u.href) && !fetchedSet.has(u.href) && !isSkipped(u.href, skipSet)) {
          queuedPdf.add(u.href);
          pdfQueue.push(u.href);
        }
      } else if (kind === 'html') {
        if (indexSet.has(u.href) || indexSet.has(u.pathname)) continue;
        if (!matchesPrefix(u.pathname, prefixes)) continue;
        if (!queuedHtml.has(u.href) && !fetchedSet.has(u.href) && !isSkipped(u.href, skipSet)) {
          queuedHtml.add(u.href);
          htmlQueue.push(u.href);
        }
      }
    }
  };

  // 1) Navigate to and capture index pages
  for (let i = 0; i < indexUrls.length; i++) {
    const idxUrl = indexUrls[i];
    if (i > 0) await politeDelay();
    const nav = await navigateAndInspect(cdp, idxUrl);
    const cf = nav.headers['cf-mitigated'] || '';
    const challenge = isBotChallenge(nav.status, cf, nav.bodyLen, nav.title, nav.bodySnippet);
    if (challenge || nav.status === 429) {
      blocked = true;
      stoppedReason = `${idxUrl}: ${challenge || 'HTTP 429'}`;
      records.push({ url: idxUrl, status: nav.status, error: stoppedReason, fetched_at: new Date().toISOString() });
      break;
    }
    if (nav.status === 403 || nav.status === 0 || nav.error) {
      consecutive403 += nav.status === 403 ? 1 : 0;
      records.push({ url: idxUrl, status: nav.status, error: nav.error || `HTTP ${nav.status}`, fetched_at: new Date().toISOString() });
      if (nav.status === 403 && consecutive403 >= 3) {
        blocked = true;
        stoppedReason = `${idxUrl}: stopped after 3 consecutive 403 responses`;
        break;
      }
      if (i === 0 && indexUrls.length === 1) {
        blocked = true;
        stoppedReason = `${idxUrl}: index unreachable (status=${nav.status})`;
        break;
      }
      continue;
    }
    consecutive403 = 0;
    primaryOrigin = new URL(nav.finalUrl || idxUrl).origin;

    const rec = await fetchInPage(cdp, nav.finalUrl || idxUrl);
    const recCf = rec.cf_mitigated || '';
    const recSnippet = rec.body_b64 ? decodeHtmlSnippet(rec.body_b64, rec.content_type) : '';
    const recChallenge = isBotChallenge(rec.status, recCf, rec.bytes || 0, '', recSnippet);
    if (recChallenge || rec.status === 429) {
      blocked = true;
      stoppedReason = `${idxUrl}: ${recChallenge || 'HTTP 429'} (on fetch)`;
      records.push({ ...rec, body_b64: undefined, error: stoppedReason });
      break;
    }
    records.push(rec);
    fetchedSet.add(rec.url);

    // Enqueue DOM links first, plus links from raw fetched HTML
    if (nav.links?.length) {
      enqueueLinks(nav.links.map((h) => { try { return normalizeUrlObj(h, nav.finalUrl || idxUrl).href; } catch (_) { return ''; } }).filter(Boolean), nav.finalUrl || idxUrl);
    }
    if (rec.status === 200 && rec.body_b64 && rec.kind === 'html') {
      const parsedLinks = await extractLinksFromHtmlInPage(cdp, rec.body_b64, rec.content_type, rec.url).catch(() => []);
      enqueueLinks(parsedLinks, rec.url);
    }
  }

  // 1.5) Enqueue extra unfetched URLs collected from locally saved (e.g. past-year) index pages
  if (args.extraHtmlUrlsFile && fs.existsSync(args.extraHtmlUrlsFile)) {
    const extraUrls = JSON.parse(fs.readFileSync(args.extraHtmlUrlsFile, 'utf8'));
    if (Array.isArray(extraUrls) && extraUrls.length) {
      enqueueLinks(extraUrls.map((u) => String(u)), primaryOrigin);
    }
  }

  // 2) Fetch up to maxPages HTML pages discovered from index pages (DOM order = newest first)
  let pagesFetched = 0;
  let pagesAttempts = 0;
  while (!stoppedReason && pagesFetched < args.maxPages && pagesAttempts < args.maxPages && htmlQueue.length > 0) {
    const target = htmlQueue.shift();
    if (fetchedSet.has(target)) continue;
    pagesAttempts += 1;
    await politeDelay();
    const rec = await fetchInPage(cdp, target);
    const recSnippet = (rec.body_b64 && rec.kind === 'html') ? decodeHtmlSnippet(rec.body_b64, rec.content_type) : '';
    const challenge = isBotChallenge(rec.status, rec.cf_mitigated || '', rec.bytes || 0, '', recSnippet);
    if (rec.status === 429 || (rec.cf_mitigated || '') || (challenge && rec.status === 200)) {
      blocked = true;
      stoppedReason = `${target}: ${challenge || 'rate-limit/challenge'}`;
      records.push({ url: target, status: rec.status, error: stoppedReason, fetched_at: rec.fetched_at });
      break;
    }
    if (rec.status === 403) {
      consecutive403 += 1;
      records.push({ url: target, status: 403, error: 'HTTP 403', fetched_at: rec.fetched_at });
      if (consecutive403 >= 3) {
        blocked = true;
        stoppedReason = `${target}: stopped after 3 consecutive 403 responses`;
        break;
      }
      continue;
    }
    consecutive403 = 0;
    records.push(rec);
    fetchedSet.add(rec.url);
    if (rec.status === 200 && rec.body_b64 && rec.kind === 'html') {
      pagesFetched += 1;
      const parsedLinks = await extractLinksFromHtmlInPage(cdp, rec.body_b64, rec.content_type, rec.url).catch(() => []);
      enqueueLinks(parsedLinks, rec.url);
    }
  }

  // 3) Fetch up to maxPdfs PDFs discovered from index + newly fetched HTML pages
  let pdfsFetched = 0;
  let pdfsAttempts = 0;
  while (!stoppedReason && pdfsFetched < args.maxPdfs && pdfsAttempts < args.maxPdfs && pdfQueue.length > 0) {
    const target = pdfQueue.shift();
    if (fetchedSet.has(target)) continue;
    pdfsAttempts += 1;
    await politeDelay();
    const rec = await fetchInPage(cdp, target);
    if (rec.status === 429 || rec.cf_mitigated) {
      blocked = true;
      stoppedReason = `${target}: rate-limit or challenge (${rec.status})`;
      records.push({ url: target, status: rec.status, error: stoppedReason, fetched_at: rec.fetched_at });
      break;
    }
    if (rec.status === 403) {
      consecutive403 += 1;
      records.push({ url: target, status: 403, error: 'HTTP 403', fetched_at: rec.fetched_at });
      if (consecutive403 >= 3) {
        blocked = true;
        stoppedReason = `${target}: stopped after 3 consecutive 403 responses`;
        break;
      }
      continue;
    }
    consecutive403 = 0;
    records.push(rec);
    fetchedSet.add(rec.url);
    if (rec.status === 200 && rec.body_b64 && rec.kind === 'pdf') {
      pdfsFetched += 1;
    }
  }

  const okHtml = records.filter((r) => r.status === 200 && r.body_b64 && r.kind !== 'pdf').length;
  const okPdf = records.filter((r) => r.status === 200 && r.body_b64 && r.kind === 'pdf').length;
  const files = writeBundles(args.out, { agency: args.agency, origin: primaryOrigin, records });

  console.log(JSON.stringify({
    mode: 'capture',
    agency: args.agency,
    origin: primaryOrigin,
    okHtml,
    okPdf,
    totalRecords: records.length,
    queuedHtmlRemaining: htmlQueue.length,
    queuedPdfRemaining: pdfQueue.length,
    blocked,
    stoppedReason,
    files,
  }, null, 2));

  if (okHtml === 0 && blocked) return EXIT_BLOCKED;
  if (blocked && okHtml === 0 && okPdf === 0) return EXIT_BLOCKED;
  return EXIT_OK;
}

async function main() {
  const args = parseArgs(process.argv);
  if (!args.probe && !args.capture) {
    throw new Error('Specify either --probe <urls> or --capture');
  }

  let chrome = null;
  let baseUrl = args.cdpUrl;
  let tab = null;
  let cdp = null;
  try {
    if (baseUrl) {
      await waitForCdp(baseUrl, 5000);
    } else {
      chrome = await launchChrome({
        chromeBin: args.chromeBin,
        profileDir: args.profileDir,
        port: args.port,
        headed: args.headed,
      });
      baseUrl = chrome.baseUrl;
    }
    tab = await openTab(baseUrl);
    cdp = new CdpClient(tab.webSocketDebuggerUrl);
    await cdp.connect();
    await cdp.send('Page.enable');
    await cdp.send('Network.enable');

    if (args.probe) {
      const urls = args.probe.split(',').map((s) => s.trim()).filter(Boolean);
      const code = await runProbe(cdp, urls);
      process.exitCode = code;
    } else {
      const code = await runCapture(cdp, args);
      process.exitCode = code;
    }
  } finally {
    cdp?.close();
    if (tab && baseUrl) await closeTab(baseUrl, tab.id);
    if (chrome?.owned && chrome.proc) {
      try { chrome.proc.kill('SIGTERM'); } catch (_) {}
      await sleep(300);
      try { if (chrome.proc.exitCode === null) chrome.proc.kill('SIGKILL'); } catch (_) {}
    }
  }
}

main().catch((err) => {
  console.error(JSON.stringify({ error: String(err) }));
  process.exit(EXIT_ERROR);
});
