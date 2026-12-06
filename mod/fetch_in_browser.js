// www.mod.go.jp のページをブラウザの中で取得し、1 つの JSON（ページ束）として保存する。
//
// HTML はスクリプトから取得できない（README 参照）ので、通常のブラウザで www.mod.go.jp の
// ページを開いた状態で、開発者ツールのコンソール等から実行する。保存した JSON は
// mod/ingest_pages.py で raw/mod/pages/ に展開する。
//
//   modPages.start(['/j/policy/agenda/meeting/index.html', ...], 'mod_pages.json')
//   modPages.status()   // 進み具合
//   modPages.save()     // 終わったら JSON をダウンロードフォルダに保存
//
// 1 件ずつ、2 秒強の間隔をあけて取得する。403・429 やボット検証の応答が返ったらそこで止める。
// 検証を回避する処理は入れていない。
window.modPages = (() => {
  const state = { name: 'mod_pages.json', total: 0, records: [], stopped: null, finished: false };
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  async function grab(url) {
    const res = await fetch(url, { credentials: 'same-origin' });
    const bytes = new Uint8Array(await res.arrayBuffer());
    let binary = '';
    for (let i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return {
      url,
      status: res.status,
      content_type: res.headers.get('content-type'),
      last_modified: res.headers.get('last-modified'),
      cf_mitigated: res.headers.get('cf-mitigated'),
      fetched_at: new Date().toISOString(),
      body_b64: btoa(binary),
    };
  }

  async function run(urls) {
    for (const url of urls) {
      try {
        const rec = await grab(url);
        state.records.push(rec);
        if (rec.status === 403 || rec.status === 429 || rec.cf_mitigated) {
          state.stopped = `${url}: status ${rec.status}`;
          break;
        }
      } catch (e) {
        state.records.push({ url, error: String(e), fetched_at: new Date().toISOString() });
      }
      await sleep(2000 + Math.floor(Math.random() * 500));
    }
    state.finished = true;
  }

  return {
    start(urls, name) {
      Object.assign(state, { name: name || state.name, total: urls.length, records: [], stopped: null, finished: false });
      run(urls);
      return `started: ${urls.length} pages`;
    },
    status() {
      return { done: state.records.length, total: state.total, stopped: state.stopped, finished: state.finished };
    },
    save() {
      const blob = new Blob([JSON.stringify(state.records)], { type: 'application/json' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = state.name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      return `${state.name}: ${blob.size} bytes`;
    },
  };
})();

// 汎用（Tier C 手動取り込み等）: 同一オリジン内の HTML・PDF をリンク収集から一括取得し、
// schema v2 形式（大きい場合は 45MB ごとに分割）で JSON ダウンロードする。
//
// 使い方例:
//   shingikaiCapture.startFromPage({ agency: 'meti', prefix: '/shingikai/', maxUrls: 80 })
//   shingikaiCapture.status()
//   shingikaiCapture.save()
//
// 取得間隔 2.0〜2.5 秒・直列のみ。429 / cf-mitigated は即停止、403 が 3 連続したら停止、50MB 超はスキップ。
// ボット検証・CAPTCHA を回避する処理は入れない。
window.shingikaiCapture = (() => {
  const MAX_RECORD_BYTES = 50 * 1024 * 1024;
  const MAX_PART_BYTES = 45 * 1024 * 1024;
  const DEFAULT_MAX_URLS = 200;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const state = {
    agency: '',
    council: '',
    name: 'shingikai_bundle.json',
    total: 0,
    records: [],
    stopped: null,
    finished: false,
    consecutive403: 0,
    running: false,
  };

  function encodeB64(bytes) {
    let binary = '';
    for (let i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(binary);
  }

  function normUrl(raw) {
    const u = new URL(raw, location.href);
    u.hash = '';
    return u;
  }

  function buildSkipSet(skipUrls) {
    const s = new Set();
    if (!skipUrls) return s;
    for (const item of skipUrls) {
      if (!item) continue;
      try {
        const u = normUrl(item);
        s.add(u.href);
        s.add(u.pathname + u.search);
      } catch (_) {
        s.add(String(item));
      }
    }
    return s;
  }

  function classifyPath(pathname) {
    const lower = pathname.toLowerCase();
    if (lower.endsWith('.pdf')) return 'pdf';
    if (lower.endsWith('.html') || lower.endsWith('.htm') || lower.endsWith('/')) return 'html';
    const lastSeg = pathname.split('/').pop() || '';
    if (!lastSeg.includes('.')) return 'html';
    return 'other';
  }

  function matchesPrefix(pathname, prefix) {
    if (!prefix) return true;
    if (Array.isArray(prefix)) return prefix.some((p) => pathname.startsWith(p));
    return pathname.startsWith(prefix);
  }

  function matchesExclude(href, pathname, excludePatterns) {
    if (!excludePatterns || !excludePatterns.length) return false;
    return excludePatterns.some((pat) => {
      if (pat instanceof RegExp) return pat.test(href) || pat.test(pathname);
      const s = String(pat);
      return href.includes(s) || pathname.includes(s);
    });
  }

  function collectLinks(opts = {}) {
    const includeHtml = opts.includeHtml !== false;
    const includePdfs = opts.includePdfs !== false;
    const includeCurrent = opts.includeCurrent !== false;
    const prefix = opts.prefix || '';
    const maxUrls = typeof opts.maxUrls === 'number' ? opts.maxUrls : DEFAULT_MAX_URLS;
    const skip = buildSkipSet(opts.skipUrls);
    const excludePatterns = opts.excludePatterns || [];

    const seen = new Set();
    const out = [];

    function maybeAdd(rawHref, forceCurrent = false) {
      let u;
      try {
        u = normUrl(rawHref);
      } catch (_) {
        return;
      }
      if (u.origin !== location.origin) return;
      const pathAndQuery = u.pathname + u.search;
      if (seen.has(u.href)) return;
      seen.add(u.href);
      if (skip.has(u.href) || skip.has(pathAndQuery)) return;
      if (!forceCurrent && !matchesPrefix(u.pathname, prefix)) return;
      if (matchesExclude(u.href, pathAndQuery, excludePatterns)) return;
      const kind = classifyPath(u.pathname);
      if (kind === 'pdf' && !includePdfs) return;
      if (kind === 'html' && !includeHtml) return;
      if (kind === 'other') return;
      out.push(u.href);
    }

    if (includeCurrent) {
      maybeAdd(location.href, true);
    }
    for (const a of document.querySelectorAll('a[href]')) {
      const href = a.getAttribute('href');
      if (!href || href.startsWith('#') || href.startsWith('javascript:') || href.startsWith('mailto:')) {
        continue;
      }
      maybeAdd(href, false);
      if (maxUrls > 0 && out.length >= maxUrls) break;
    }
    return maxUrls > 0 ? out.slice(0, maxUrls) : out;
  }

  async function grab(rawUrl, maxRecordBytes) {
    const u = normUrl(rawUrl);
    const pathAndQuery = u.pathname + u.search;
    const res = await fetch(u.href, { credentials: 'same-origin' });
    const ct = res.headers.get('content-type') || '';
    const cfMit = res.headers.get('cf-mitigated') || '';
    const cl = Number(res.headers.get('content-length') || '0');
    const fetchedAt = new Date().toISOString();

    if (cl > maxRecordBytes) {
      return {
        url: u.href,
        path: pathAndQuery,
        status: res.status,
        content_type: ct,
        cf_mitigated: cfMit || null,
        fetched_at: fetchedAt,
        bytes: cl,
        skipped_reason: 'exceeds_max_bytes',
      };
    }

    const buf = await res.arrayBuffer();
    if (buf.byteLength > maxRecordBytes) {
      return {
        url: u.href,
        path: pathAndQuery,
        status: res.status,
        content_type: ct,
        cf_mitigated: cfMit || null,
        fetched_at: fetchedAt,
        bytes: buf.byteLength,
        skipped_reason: 'exceeds_max_bytes',
      };
    }

    const bytes = new Uint8Array(buf);
    const isPdf = ct.toLowerCase().includes('application/pdf') || classifyPath(u.pathname) === 'pdf';
    return {
      url: u.href,
      path: pathAndQuery,
      status: res.status,
      content_type: ct,
      last_modified: res.headers.get('last-modified'),
      cf_mitigated: cfMit || null,
      fetched_at: fetchedAt,
      bytes: bytes.length,
      kind: isPdf ? 'pdf' : 'html',
      body_b64: encodeB64(bytes),
    };
  }

  async function run(urls, opts = {}) {
    const minWait = typeof opts.intervalMinMs === 'number' ? opts.intervalMinMs : 2000;
    const jitter = typeof opts.intervalJitterMs === 'number' ? opts.intervalJitterMs : 500;
    const maxRecordBytes = typeof opts.maxRecordBytes === 'number' ? opts.maxRecordBytes : MAX_RECORD_BYTES;

    state.running = true;
    for (let i = 0; i < urls.length; i++) {
      const target = urls[i];
      try {
        const rec = await grab(target, maxRecordBytes);
        state.records.push(rec);
        if (rec.status === 429 || rec.cf_mitigated) {
          state.stopped = `${rec.url}: rate-limit or challenge (${rec.status})`;
          break;
        }
        if (rec.status === 403) {
          state.consecutive403 += 1;
          if (state.consecutive403 >= 3) {
            state.stopped = `${rec.url}: stopped after 3 consecutive 403 responses`;
            break;
          }
        } else {
          state.consecutive403 = 0;
        }
      } catch (e) {
        state.records.push({
          url: String(target),
          error: String(e),
          fetched_at: new Date().toISOString(),
        });
      }
      if (i + 1 < urls.length) {
        await sleep(minWait + Math.floor(Math.random() * jitter));
      }
    }
    state.running = false;
    state.finished = true;
  }

  function splitParts(maxPartBytes) {
    const parts = [];
    let current = [];
    let approx = 256;
    for (const rec of state.records) {
      const recJsonLen = JSON.stringify(rec).length + 2;
      if (current.length > 0 && approx + recJsonLen > maxPartBytes) {
        parts.push(current);
        current = [];
        approx = 256;
      }
      current.push(rec);
      approx += recJsonLen;
    }
    if (current.length > 0 || parts.length === 0) {
      parts.push(current);
    }
    return parts;
  }

  function triggerDownload(filename, jsonText) {
    const blob = new Blob([jsonText], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    return blob.size;
  }

  return {
    collectLinks,
    start(urls, nameOrOpts = {}) {
      const opts = typeof nameOrOpts === 'string' ? { name: nameOrOpts } : (nameOrOpts || {});
      const agency = opts.agency || state.agency || location.hostname.replace(/^www\.|\.go\.jp$/g, '');
      const defaultName = `${agency}_bundle.json`;
      Object.assign(state, {
        agency,
        council: opts.council || '',
        name: opts.name || defaultName,
        total: urls.length,
        records: [],
        stopped: null,
        finished: false,
        consecutive403: 0,
      });
      run(urls, opts);
      return `started: ${urls.length} urls (agency=${agency})`;
    },
    startFromPage(opts = {}) {
      const urls = collectLinks(opts);
      const agency = opts.agency || location.hostname.replace(/^www\.|\.go\.jp$/g, '');
      const name = opts.name || `${agency}_bundle.json`;
      if (!urls.length) {
        Object.assign(state, { agency, council: opts.council || '', name, total: 0, records: [], stopped: null, finished: true, consecutive403: 0 });
        return 'nothing to fetch (all matching links excluded or already collected)';
      }
      return this.start(urls, { ...opts, agency, name });
    },
    status() {
      let okHtml = 0;
      let okPdf = 0;
      let errors = 0;
      let estBytes = 0;
      for (const r of state.records) {
        estBytes += (r.body_b64 ? r.body_b64.length : 256);
        if (r.status === 200 && r.body_b64) {
          if (r.kind === 'pdf') okPdf += 1;
          else okHtml += 1;
        } else {
          errors += 1;
        }
      }
      return {
        agency: state.agency,
        done: state.records.length,
        total: state.total,
        okHtml,
        okPdf,
        errors,
        consecutive403: state.consecutive403,
        stopped: state.stopped,
        finished: state.finished,
        estJsonMB: Number((estBytes / (1024 * 1024)).toFixed(2)),
      };
    },
    async save(baseName) {
      const targetName = baseName || state.name || 'shingikai_bundle.json';
      const stem = targetName.endsWith('.json') ? targetName.slice(0, -5) : targetName;
      const parts = splitParts(MAX_PART_BYTES);
      const saved = [];
      for (let idx = 0; idx < parts.length; idx++) {
        const fname = parts.length === 1 ? `${stem}.json` : `${stem}_p${String(idx + 1).padStart(3, '0')}.json`;
        const envelope = {
          version: 2,
          agency: state.agency,
          origin: location.origin,
          council: state.council,
          captured_at: new Date().toISOString(),
          part: idx + 1,
          total_parts: parts.length,
          records: parts[idx],
        };
        const size = triggerDownload(fname, JSON.stringify(envelope));
        saved.push(`${fname} (${size} bytes, ${parts[idx].length} records)`);
        if (idx + 1 < parts.length) await sleep(250);
      }
      return saved;
    },
  };
})();
