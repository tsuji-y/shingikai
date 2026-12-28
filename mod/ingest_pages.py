#!/usr/bin/env python3
"""ブラウザで取得した束（JSON）を取り込み、raw/<ag>/pages/・raw/<ag>/files/ と各台帳を更新する。

HTML（さらに Tier C 省庁では PDF も）を通常のブラウザで対象サイトを開いた状態で
`mod/fetch_in_browser.js`（`window.modPages` または `window.shingikaiCapture`）により取得し、
保存した JSON をこのスクリプトで展開・構築・アーカイブする。

互換形式（配列）および schema v2 形式（{"version": 2, "agency": "...", "records": [...]}）に対応。

使い方:
    # 従来の防衛省 HTML 束取り込み（後方互換）
    python3 mod/ingest_pages.py bundle.json [bundle2.json ...]

    # Tier C 等・複数省庁（HTML＋PDF 取り込み → 会議体登録 → 表構築 → GitHub Releases 退避）
    python3 mod/ingest_pages.py --agency meti meti_bundle.json --register-council --build --archive
    python3 mod/ingest_pages.py --agency meti --print-capture-cmd
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

REPO = Path(__file__).resolve().parent.parent
RAW_DIR = REPO / "raw" / "mod" / "pages"
MANIFEST = REPO / "raw" / "mod" / "pages.csv"
FIELDS = ["url", "status", "last_modified", "fetched_at", "bytes", "sha256", "content_sha256", "missing_count"]

_SCRIPT_RE = re.compile(rb"<script\b[^>]*>.*?</script>", re.S | re.I)
_CF_MARKER = b"cdn-cgi/challenge-platform"
_DYNAMIC_SCRIPT_MARKERS = (_CF_MARKER, b"_Incapsula_Resource")


def strip_cf_script(body: bytes) -> bytes:
    """Cloudflare（cdn-cgi/challenge-platform）や Imperva（_Incapsula_Resource）の動的差し込み <script>…</script> を除く。"""
    return _SCRIPT_RE.sub(
        lambda m: b"" if any(mk in m.group(0) for mk in _DYNAMIC_SCRIPT_MARKERS) else m.group(0),
        body,
    )


def has_cf_script(body: bytes) -> bool:
    """Cloudflare の差し込みスクリプトを含むか。"""
    return any(_CF_MARKER in m.group(0) for m in _SCRIPT_RE.finditer(body))


def content_hash(body: bytes) -> str:
    """動的差し込みスクリプトを除いた本文の SHA-256。変更検知に使う。"""
    return hashlib.sha256(strip_cf_script(body)).hexdigest()


def local_path(url: str, root: Path = RAW_DIR) -> Path:
    """サイト内パス（/j/.../x.html または /councils/foo）に対応する保存先。"""
    if not url.startswith("/") or ".." in url.split("/") or "\\" in url:
        raise ValueError(f"保存できないパス: {url!r}")
    parts = [p for p in url.strip("/").split("/") if p]
    if not parts or url.endswith("/") or not parts[-1].lower().endswith((".html", ".htm")):
        parts.append("index.html")
    return root.joinpath(*parts)


def http_date_to_iso(value: str | None) -> str:
    if not value:
        return ""
    try:
        return parsedate_to_datetime(value).isoformat()
    except (TypeError, ValueError):
        return ""


def read_manifest(path: Path = MANIFEST) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    rows: dict[str, dict[str, str]] = {}
    with path.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            rows[row["url"]] = {k: row.get(k, "") for k in FIELDS}
    return rows


def write_manifest(rows: dict[str, dict[str, str]], path: Path = MANIFEST) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        for k in sorted(rows):
            writer.writerow({field: rows[k].get(field, "") for field in FIELDS})
    tmp.replace(path)


def ingest(records: list[dict], rows: dict[str, dict[str, str]], root: Path = RAW_DIR) -> tuple[int, list[str]]:
    """200 のレコードだけ保存する。戻り値は（保存件数, 保存しなかった理由の一覧）。"""
    saved, skipped = 0, []
    for rec in records:
        url = rec.get("url", "")
        if rec.get("status") != 200 or "body_b64" not in rec:
            skipped.append(f"{url}: status={rec.get('status')} {rec.get('error', '')}".strip())
            continue
        body = base64.b64decode(rec["body_b64"])
        path = local_path(url, root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        rows[url] = {
            "url": url,
            "status": "200",
            "last_modified": http_date_to_iso(rec.get("last_modified")),
            "fetched_at": rec.get("fetched_at", ""),
            "bytes": str(len(body)),
            "sha256": hashlib.sha256(body).hexdigest(),
            "content_sha256": content_hash(body),
            "missing_count": "",
        }
        saved += 1
    return saved, skipped


def backfill_content_hashes(rows: dict[str, dict[str, str]], root: Path = RAW_DIR) -> int:
    """保存済みの HTML から content_sha256 が空の行を埋める。"""
    updated = 0
    for url, row in rows.items():
        if row.get("content_sha256"):
            continue
        path = local_path(url, root)
        if not path.exists():
            continue
        row["content_sha256"] = content_hash(path.read_bytes())
        updated += 1
    return updated


def _ensure_mod_path() -> None:
    mod_dir = str(Path(__file__).resolve().parent)
    if mod_dir not in sys.path:
        sys.path.insert(0, mod_dir)


@dataclass
class IngestResult:
    saved_html: list[str] = field(default_factory=list)
    saved_pdfs: list[str] = field(default_factory=list)
    changed_html: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def load_bundle(bundle_path: Path, default_agency: str = "") -> tuple[str, str, list[dict]]:
    """v1 配列形式または v2 オブジェクト形式のブラウザ取得束を読み込む。"""
    data = json.loads(bundle_path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return default_agency, "", data
    if isinstance(data, dict) and isinstance(data.get("records"), list):
        ag = (data.get("agency") or default_agency or "").strip()
        origin = (data.get("origin") or "").strip()
        return ag, origin, list(data["records"])
    raise ValueError(f"未対応のバンドル形式です: {bundle_path}")


def _is_pdf_record(rec: dict, url_or_path: str) -> bool:
    if rec.get("kind") == "pdf":
        return True
    ct = (rec.get("content_type") or "").lower()
    if "application/pdf" in ct:
        return True
    return urlsplit(url_or_path).path.lower().endswith(".pdf")


def _resolve_urls(rec: dict, ag, origin: str = "") -> tuple[str, str]:
    """レコードから (サイト内パス, 完全URL) を解決し、許可ホストを検証する。"""
    raw = (rec.get("url") or rec.get("path") or "").strip()
    path_hint = (rec.get("path") or "").strip()
    if not raw:
        raise ValueError("url が空です")

    allowed_hosts = set(ag.hosts)
    base = (origin or ag.base_url).rstrip("/") + "/"

    if raw.startswith(("http://", "https://")):
        sp = urlsplit(raw)
        if sp.netloc not in allowed_hosts:
            raise ValueError(f"対象外ホスト: {sp.netloc} ({raw})")
        site_path = sp.path or "/"
        full_url = f"{sp.scheme}://{sp.netloc}{site_path}" + (f"?{sp.query}" if sp.query else "")
    else:
        raw_path = raw if raw.startswith("/") else "/" + raw
        sp = urlsplit(raw_path)
        site_path = sp.path or "/"
        full_url = urljoin(base, site_path + (f"?{sp.query}" if sp.query else ""))
        sp_full = urlsplit(full_url)
        if sp_full.netloc not in allowed_hosts:
            raise ValueError(f"対象外ホスト: {sp_full.netloc} ({full_url})")

    if path_hint.startswith("/"):
        hp = urlsplit(path_hint).path
        if hp:
            site_path = hp
    return site_path, full_url


def ingest_agency_bundles(
    bundle_paths: list[Path],
    ag,
    *,
    pages_manifest: Path | None = None,
    raw_pages_dir: Path | None = None,
    files_manifest: Path | None = None,
    raw_files_dir: Path | None = None,
) -> IngestResult:
    """任意省庁のブラウザ取得束（HTML＋PDF）を展開し、pages.csv と files.csv を更新する。"""
    _ensure_mod_path()
    import fetch_files

    pages_manifest = pages_manifest or ag.pages_manifest
    raw_pages_dir = raw_pages_dir or ag.raw_pages_dir
    files_manifest = files_manifest or ag.files_manifest
    raw_files_dir = raw_files_dir or ag.raw_files_dir

    page_rows = read_manifest(pages_manifest)
    file_rows = fetch_files.read_manifest(files_manifest)
    res = IngestResult()

    for bp in bundle_paths:
        bundle_ag, origin, records = load_bundle(bp, default_agency=ag.agency_id)
        if bundle_ag and bundle_ag != ag.agency_id:
            raise ValueError(f"{bp.name}: バンドルの省庁 '{bundle_ag}' が --agency '{ag.agency_id}' と一致しません")
        for rec in records:
            raw_url = rec.get("url") or rec.get("path") or ""
            if rec.get("skipped_reason"):
                res.skipped.append(f"{raw_url}: skipped ({rec['skipped_reason']})")
                continue
            if rec.get("status") != 200 or "body_b64" not in rec:
                res.skipped.append(f"{raw_url}: status={rec.get('status')} {rec.get('error', '')}".strip())
                continue

            try:
                site_path, full_url = _resolve_urls(rec, ag, origin=origin)
            except ValueError as e:
                res.skipped.append(f"{raw_url}: {e}")
                continue

            body = base64.b64decode(rec["body_b64"])
            sha = hashlib.sha256(body).hexdigest()
            last_mod = http_date_to_iso(rec.get("last_modified"))
            fetched_at = rec.get("fetched_at", "")

            if _is_pdf_record(rec, full_url):
                dst = fetch_files.local_path(full_url, raw_files_dir)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(body)
                prev = file_rows.get(full_url, {})
                rel_url = prev.get("release_url", "") if prev.get("sha256") == sha else ""
                file_rows[full_url] = {
                    "url": full_url,
                    "status": "200",
                    "content_type": rec.get("content_type") or "application/pdf",
                    "last_modified": last_mod,
                    "fetched_at": fetched_at,
                    "bytes": str(len(body)),
                    "sha256": sha,
                    "note": "manual-browser",
                    "release_url": rel_url,
                }
                res.saved_pdfs.append(full_url)
            else:
                try:
                    dst = local_path(site_path, raw_pages_dir)
                except ValueError as e:
                    res.skipped.append(f"{raw_url}: {e}")
                    continue
                prev_chash = page_rows.get(site_path, {}).get("content_sha256", "")
                chash = content_hash(body)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(body)
                page_rows[site_path] = {
                    "url": site_path,
                    "status": "200",
                    "last_modified": last_mod,
                    "fetched_at": fetched_at,
                    "bytes": str(len(body)),
                    "sha256": sha,
                    "content_sha256": chash,
                    "missing_count": "",
                }
                res.saved_html.append(site_path)
                if prev_chash != chash:
                    res.changed_html.append(site_path)

    if res.saved_html:
        write_manifest(page_rows, pages_manifest)
    if res.saved_pdfs:
        fetch_files.write_manifest(file_rows, files_manifest)
    return res


def register_councils(
    ag,
    *,
    from_html: bool = False,
    council_id: str = "",
    council_name: str = "",
    council_link: str = "",
    council_section: str = "審議会等",
    now_iso: str = "",
) -> list[dict[str, str]]:
    """保存済み一覧 HTML または CLI 指定から data/<ag>/councils.csv へ会議体を登録・更新する。"""
    _ensure_mod_path()
    import agencies
    import build_db
    import pages

    now_iso = now_iso or datetime.now(timezone.utc).isoformat(timespec="seconds")
    councils_csv = ag.councils_csv
    existing: list[dict[str, str]] = []
    if councils_csv.exists():
        with councils_csv.open(encoding="utf-8", newline="") as f:
            existing = list(csv.DictReader(f))

    updated = list(existing)
    if from_html:
        idx_pages = []
        for u in ag.index_urls:
            try:
                p = pages.resolve_local_path(u, ag.raw_pages_dir)
            except ValueError:
                continue
            if p.exists():
                idx_pages.append((u, pages.load(u, ag.raw_pages_dir, base_url=ag.base_url)))
        if idx_pages:
            extracted = agencies.extract_councils_generic(ag, idx_pages, existing=updated, now_iso=now_iso)
            # 直近更新一覧（ローリング型）から押し出された既存会議体も失わないよう追記マージする
            seen_links = {r.get("link", "") for r in extracted}
            seen_ids = {r.get("council_id", "") for r in extracted}
            merged = list(extracted)
            for row in updated:
                if row.get("link", "") not in seen_links and row.get("council_id", "") not in seen_ids:
                    merged.append(row)
                    seen_links.add(row.get("link", ""))
                    seen_ids.add(row.get("council_id", ""))
            updated = merged

    if council_link or council_name or council_id:
        link = council_link.strip()
        if link.startswith(("http://", "https://")):
            sp = urlsplit(link)
            if sp.netloc in set(ag.hosts):
                link = sp.path or "/"
        cid = council_id.strip() or (agencies.derive_council_id(link, ag) if link else "")
        if not cid or not council_name.strip() or not link:
            raise ValueError("--council-name と --council-link（任意で --council-id）を指定してください")
        by_id = {r["council_id"]: i for i, r in enumerate(updated)}
        row = {
            "council_id": cid,
            "section": council_section.strip() or "審議会等",
            "name": council_name.strip(),
            "link": link,
            "note": "manual-register",
            "first_seen": updated[by_id[cid]].get("first_seen") or now_iso if cid in by_id else now_iso,
        }
        if cid in by_id:
            updated[by_id[cid]] = row
        else:
            updated.append(row)

    if updated:
        build_db.write_csv(councils_csv, build_db.COUNCIL_FIELDS, updated)
    return updated


def build_and_archive_ingested(
    ag,
    *,
    do_build: bool = True,
    do_archive: bool = False,
    cleanup_local: bool = False,
    repo_slug: str = "",
    dry_run: bool = False,
    text_extractor=None,
    runner=subprocess.run,
) -> dict[str, object]:
    """取り込み後の構築（build_db + PDFテキスト抽出 + events + catalog + cross_agency）と Release 退避を一括実行する。"""
    _ensure_mod_path()
    import archive_pdfs
    import build_db
    import build_index
    import cross_agency
    import events
    import fetch_subpages
    import update

    summary: dict[str, object] = {
        "built_meetings": 0,
        "built_documents": 0,
        "extracted_texts": 0,
        "archived_pdfs": 0,
        "archived_subpages": 0,
        "archived_texts": 0,
        "events": 0,
    }
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    before = events.load_snapshot(ag.data_dir, ag.pages_manifest, ag.files_manifest)
    texts_csv = ag.data_dir / "texts.csv"
    text_dir = ag.data_dir / "text"
    extractor = text_extractor or update._extract_new_texts

    if do_build and ag.councils_csv.exists() and ag.pages_manifest.exists():
        built = build_db.build(
            ag.councils_csv, ag.pages_manifest, ag.raw_pages_dir, texts_csv,
            repo=ag.repo, base_url=ag.base_url, hosts=ag.hosts,
        )
        update._write_built_tables(built, ag.data_dir)
        if ag.files_manifest.exists() and ag.raw_files_dir.exists():
            n_ext = extractor(
                ag.files_manifest, ag.raw_files_dir, text_dir,
                texts_csv, ag.data_dir / "documents.csv", ag.repo,
            )
            summary["extracted_texts"] = n_ext
            if n_ext:
                built = build_db.build(
                    ag.councils_csv, ag.pages_manifest, ag.raw_pages_dir, texts_csv,
                    repo=ag.repo, base_url=ag.base_url, hosts=ag.hosts,
                )
                update._write_built_tables(built, ag.data_dir)
        summary["built_meetings"] = len(built.meetings)
        summary["built_documents"] = len(built.documents)

    if do_archive:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        if ag.files_manifest.exists():
            arch_p = archive_pdfs.upload_baseline_bundle(
                manifest=ag.files_manifest, files_dir=ag.raw_files_dir,
                tag=f"{ag.release_tag_prefix}-manual", agency_name=ag.name,
                repo_slug=repo_slug, dry_run=dry_run, chunk_id=stamp,
                cleanup_local=cleanup_local, runner=runner,
            )
            summary["archived_pdfs"] = len(arch_p)
        if ag.subpages_manifest.exists() and fetch_subpages.read_manifest(ag.subpages_manifest):
            arch_s = archive_pdfs.upload_subpages_bundle(
                manifest=ag.subpages_manifest, subpages_dir=ag.raw_subpages_dir,
                tag=f"{ag.html_release_tag_prefix}-manual", agency_name=ag.name,
                repo_slug=repo_slug, dry_run=dry_run, chunk_id=stamp,
                cleanup_local=cleanup_local, runner=runner,
            )
            summary["archived_subpages"] = len(arch_s)
        if texts_csv.exists():
            arch_t = archive_pdfs.upload_texts_bundle(
                texts_csv=texts_csv, text_dir=text_dir, repo=ag.repo,
                tag=f"{ag.text_release_tag_prefix}-manual", agency_name=ag.name,
                repo_slug=repo_slug, dry_run=dry_run, chunk_id=stamp,
                cleanup_local=cleanup_local, runner=runner,
            )
            summary["archived_texts"] = len(arch_t)

    if do_build and ag.councils_csv.exists() and ag.pages_manifest.exists():
        after = events.load_snapshot(ag.data_dir, ag.pages_manifest, ag.files_manifest)
        events.ensure_csv_header(ag.data_dir / "events.csv", events.EVENT_FIELDS)
        events.ensure_csv_header(ag.data_dir / "members_history.csv", events.MEMBER_HISTORY_FIELDS)
        events.archive_members_history(
            before.members, after.members,
            history_path=ag.data_dir / "members_history.csv",
            recorded_at=now_iso, write=True,
        )
        ev_list = events.diff_snapshots(before, after, detected_at=now_iso, index_urls=ag.index_urls)
        events.append_events(ev_list, path=ag.data_dir / "events.csv")
        summary["events"] = len(ev_list)

        build_index.build_agency_catalog(ag, write=True)
        cross_agency.build_cross_tables(repo=ag.repo, write=True)

    return summary


def format_capture_command(
    ag,
    *,
    council: str = "",
    include_pdfs: bool = True,
    max_urls: int = 120,
) -> str:
    """ブラウザコンソールに貼る shingikaiCapture.startFromPage(...) 呼び出し文字列を生成する。"""
    _ensure_mod_path()
    import fetch_files

    page_rows = read_manifest(ag.pages_manifest)
    file_rows = fetch_files.read_manifest(ag.files_manifest)
    skip = sorted(
        [u for u, r in page_rows.items() if r.get("status") == "200"]
        + [u for u, r in file_rows.items() if r.get("sha256")]
    )
    opts = {
        "agency": ag.agency_id,
        "council": council,
        "prefix": list(ag.page_prefixes),
        "includePdfs": include_pdfs,
        "maxUrls": max_urls,
        "skipUrls": skip,
    }
    target_urls = [ag.base_url.rstrip("/") + u for u in ag.index_urls]
    lines = [
        f"// [{ag.agency_id}] {ag.name} ({ag.base_url})",
        "// 1) ブラウザで以下のページを開き、DevTools Console に mod/fetch_in_browser.js を貼り付けて実行:",
        *[f"//    {u}" for u in target_urls],
        "// 2) 続けて以下を実行:",
        f"shingikaiCapture.startFromPage({json.dumps(opts, ensure_ascii=False)});",
        "// 3) shingikaiCapture.status() で finished: true を確認後:",
        "//    await shingikaiCapture.save();",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("bundles", nargs="*", type=Path)
    ap.add_argument("--agency", default="mod", help="対象の省庁 ID（既定: mod）")
    ap.add_argument("--backfill", action="store_true", help="保存済み HTML から content_sha256 を埋める")
    ap.add_argument("--register-council", action="store_true", help="一覧 HTML から councils.csv を登録・更新する")
    ap.add_argument("--council-id", default="", help="手動登録する会議体 ID（任意・URL から自動推定可）")
    ap.add_argument("--council-name", default="", help="手動登録する会議体名")
    ap.add_argument("--council-link", default="", help="手動登録する会議体ページ URL またはサイト内パス")
    ap.add_argument("--council-section", default="審議会等", help="手動登録する区分名（既定: 審議会等）")
    ap.add_argument("--build", action="store_true", help="取り込み後に表構築・テキスト抽出・events・catalog を更新する")
    ap.add_argument("--archive", action="store_true", help="PDF・抽出テキストを GitHub Releases (<ag>-*-manual) へ退避する")
    ap.add_argument("--cleanup-local", action="store_true", help="--archive 成功後にローカル PDF・テキストを削除する")
    ap.add_argument("--repo", default="", help="GitHub リポジトリ（owner/repo。--archive 時に省略可）")
    ap.add_argument("--print-capture-cmd", action="store_true", help="既取得分を除いたブラウザコンソール用コマンドを出力する")
    ap.add_argument("--council", default="", help="--print-capture-cmd の council 指定")
    ap.add_argument("--max-urls", type=int, default=120, help="--print-capture-cmd の maxUrls 既定値")
    ap.add_argument("--dry-run", action="store_true", help="--archive 等を実際には実行しない")
    args = ap.parse_args()

    # 従来の防衛省単体モード（後方互換を完全に維持）
    is_legacy_mod = (
        args.agency == "mod"
        and not args.register_council
        and not args.council_name
        and not args.council_link
        and not args.build
        and not args.archive
        and not args.print_capture_cmd
    )
    if is_legacy_mod:
        if not args.bundles and not args.backfill:
            ap.error("bundle を指定するか --backfill を付けてください")
        rows = read_manifest()
        total = 0
        for bundle in args.bundles:
            _, _, records = load_bundle(bundle, default_agency="mod")
            saved, skipped = ingest(records, rows)
            total += saved
            print(f"{bundle.name}: 保存 {saved} 件 / 対象外 {len(skipped)} 件")
            for s in skipped:
                print(f"  {s}", file=sys.stderr)
        if args.backfill:
            filled = backfill_content_hashes(rows)
            print(f"content_sha256 補完: {filled} 件")
        write_manifest(rows)
        print(f"台帳 {len(rows)} 件（今回 {total} 件）")
        return 0

    _ensure_mod_path()
    import agencies

    ag = agencies.get_agency(args.agency)
    if args.print_capture_cmd:
        print(format_capture_command(ag, council=args.council, max_urls=args.max_urls))
        return 0

    if (
        not args.bundles
        and not args.backfill
        and not args.register_council
        and not args.council_link
        and not args.build
        and not args.archive
    ):
        ap.error("bundle または実行オプション（--register-council / --build / --archive / --print-capture-cmd）を指定してください")

    if args.bundles:
        res = ingest_agency_bundles(args.bundles, ag)
        print(f"[{ag.agency_id}] 取り込み完了: HTML {len(res.saved_html)} 件 / PDF {len(res.saved_pdfs)} 件 / 対象外 {len(res.skipped)} 件")
        for s in res.skipped[:20]:
            print(f"  {s}", file=sys.stderr)

    if args.backfill:
        rows = read_manifest(ag.pages_manifest)
        filled = backfill_content_hashes(rows, ag.raw_pages_dir)
        write_manifest(rows, ag.pages_manifest)
        print(f"[{ag.agency_id}] content_sha256 補完: {filled} 件")

    if args.register_council or args.council_link or args.council_name:
        registered = register_councils(
            ag,
            from_html=args.register_council,
            council_id=args.council_id,
            council_name=args.council_name,
            council_link=args.council_link,
            council_section=args.council_section,
        )
        print(f"[{ag.agency_id}] councils.csv 更新: {len(registered)} 件")

    if args.build or args.archive:
        summary = build_and_archive_ingested(
            ag,
            do_build=args.build,
            do_archive=args.archive,
            cleanup_local=args.cleanup_local,
            repo_slug=args.repo,
            dry_run=args.dry_run,
        )
        print(
            f"[{ag.agency_id}] 後続処理完了: 会議 {summary['built_meetings']} 件 / 資料 {summary['built_documents']} 件 / "
            f"テキスト抽出 {summary['extracted_texts']} 件 / Release退避 PDF {summary['archived_pdfs']}・テキスト {summary['archived_texts']} 件 / "
            f"events {summary['events']} 件"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
