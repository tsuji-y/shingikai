#!/usr/bin/env python3
"""Tier C（meti / mofa / jftc / soumu）のローカル実 Google Chrome 日次収集オーケストレーター。

`mod/browser_capture.mjs` で専用プロファイルの実 Chrome を起動して各省庁の新着・一覧ページと
未取得 HTML/PDF を低速直列（2.0〜2.5 秒間隔）で取得し、`mod/ingest_pages.py` で
台帳展開 → 会議体登録（ローリング追記マージ） → 表構築・テキスト抽出 → Release 退避 → 横断集計を行う。

ボット検証・CAPTCHA・Access Denied を検知した省庁は回避せず即中断し、他省庁の処理を継続する。
--headless モードで遮断（exit 3）された場合は --headed へ自動フォールバックし、
さらに --cdp-url 指定時（または 127.0.0.1:9222 稼働時）は既存 Google Chrome へ 1 回だけ再試行する。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agencies  # noqa: E402
import cross_agency  # noqa: E402
import fetch_files  # noqa: E402
import ingest_pages  # noqa: E402
import pages  # noqa: E402

_PAST_YEAR_INDEX_RE = re.compile(r"/index_(20\d{2})\.html$")

REPO = Path(__file__).resolve().parent.parent
CAPTURE_SCRIPT = REPO / "mod" / "browser_capture.mjs"
JST = timezone(timedelta(hours=9))
DEFAULT_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "shingikai-tierc"
DEFAULT_PROFILE_DIR = DEFAULT_SUPPORT_DIR / "chrome-profile"
DEFAULT_STAMP_FILE = DEFAULT_SUPPORT_DIR / "last_success_date.txt"
DEFAULT_CDP_PROBE_URL = "http://127.0.0.1:9222"
HEADLESS_OK_AGENCIES = {"soumu"}


def _node_bin() -> str:
    preferred = Path("/opt/homebrew/bin/node")
    if preferred.exists():
        return str(preferred)
    found = shutil.which("node")
    if not found:
        raise RuntimeError("node が見つかりません")
    return found


def _today_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")


def _now_jst_iso() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def _is_cdp_reachable(cdp_url: str) -> bool:
    try:
        req = urllib.request.Request(f"{cdp_url.rstrip('/')}/json/version")
        with urllib.request.urlopen(req, timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def _is_cached_past_year_index(url_path: str, page_rows: dict[str, dict[str, str]], current_year: int) -> bool:
    m = _PAST_YEAR_INDEX_RE.search(url_path)
    if not m:
        return False
    if int(m.group(1)) >= current_year:
        return False
    norm = agencies.normalize_path(url_path)
    row = page_rows.get(url_path) or page_rows.get(norm)
    return bool(row and row.get("status") == "200")


def _select_live_index_urls(ag: agencies.AgencyConfig, page_rows: dict[str, dict[str, str]]) -> list[str]:
    """静的な過去年度一覧（既に 200 保存済）を除いたライブ巡回対象一覧 URL を返す。"""
    current_year = datetime.now(JST).year
    live = [u for u in ag.index_urls if not _is_cached_past_year_index(u, page_rows, current_year)]
    if not live and ag.index_urls:
        live = [ag.index_urls[0]]
    return live


def _collect_extra_html_urls_from_saved_indexes(
    ag: agencies.AgencyConfig,
    skip_urls: list[str],
) -> list[str]:
    """保存済み一覧 HTML（新しい順）から、未取得の巡回対象 HTML URL を抽出する。"""
    index_set = set(ag.index_urls) | {agencies.normalize_path(u) for u in ag.index_urls}
    excluded_set = set(ag.excluded_urls) | {agencies.normalize_path(u) for u in ag.excluded_urls if u.startswith("/")}
    skip_set = set(skip_urls) | {agencies.normalize_path(u) for u in skip_urls if u.startswith("/")}
    out: list[str] = []
    seen: set[str] = set()
    base_origin = urlsplit(ag.base_url).netloc

    for idx_u in ag.index_urls:
        try:
            local = pages.resolve_local_path(idx_u, ag.raw_pages_dir)
        except ValueError:
            continue
        if not local.exists():
            continue
        try:
            blocks = pages.load(idx_u, ag.raw_pages_dir, base_url=ag.base_url)
        except Exception:
            continue
        for b in blocks:
            for ln in b.links:
                sp = urlsplit(ln.url)
                if sp.netloc != base_origin or sp.query:
                    continue
                path = sp.path
                norm = agencies.normalize_path(path)
                if path in index_set or norm in index_set:
                    continue
                if path in excluded_set or norm in excluded_set or ln.url in excluded_set:
                    continue
                if not agencies.matches_agency_prefixes(ln.url, ag):
                    continue
                if path in skip_set or norm in skip_set or ln.url in skip_set:
                    continue
                if ln.url not in seen:
                    seen.add(ln.url)
                    out.append(ln.url)
    return out


def _build_skip_urls(ag: agencies.AgencyConfig) -> list[str]:
    current_year = datetime.now(JST).year
    page_rows = ingest_pages.read_manifest(ag.pages_manifest)
    live_indexes = set(_select_live_index_urls(ag, page_rows)) | {
        agencies.normalize_path(u) for u in _select_live_index_urls(ag, page_rows)
    }
    file_rows = fetch_files.read_manifest(ag.files_manifest)
    skip: list[str] = []
    for u, r in page_rows.items():
        if r.get("status") != "200":
            continue
        norm = agencies.normalize_path(u)
        if _is_cached_past_year_index(u, page_rows, current_year):
            skip.append(u)
            continue
        if u not in live_indexes and norm not in live_indexes:
            skip.append(u)
    for u, r in file_rows.items():
        if r.get("sha256"):
            skip.append(u)
    for u in ag.excluded_urls:
        if u:
            skip.append(u)
    return sorted(set(skip))


def _run_capture_once(
    ag: agencies.AgencyConfig,
    *,
    mode: str,
    cdp_url: str,
    profile_dir: Path,
    live_index_urls: list[str],
    skip_file: Path,
    extra_html_file: Path,
    out_path: Path,
    max_pages: int,
    max_pdfs: int,
) -> tuple[int, dict, list[Path], str]:
    cmd = [
        _node_bin(),
        str(CAPTURE_SCRIPT),
        "--capture",
        "--agency",
        ag.agency_id,
        "--index-urls",
        ",".join(ag.base_url.rstrip("/") + u for u in live_index_urls),
        "--prefixes",
        ",".join(ag.page_prefixes),
        "--max-pages",
        str(max_pages),
        "--max-pdfs",
        str(max_pdfs),
        "--skip-urls-file",
        str(skip_file),
        "--extra-html-urls-file",
        str(extra_html_file),
        "--profile-dir",
        str(profile_dir),
        "--out",
        str(out_path),
    ]
    if mode == "cdp":
        cmd.extend(["--cdp-url", cdp_url])
    elif mode == "headed":
        cmd.append("--headed")
    else:
        cmd.append("--headless")

    proc = subprocess.run(cmd, capture_output=True, text=True)
    meta: dict = {}
    if proc.stdout.strip():
        try:
            meta = json.loads(proc.stdout.strip())
        except json.JSONDecodeError:
            meta = {"raw_stdout": proc.stdout.strip()[:500]}
    files = [Path(p) for p in (meta.get("files") or []) if Path(p).exists()]
    if not files and out_path.exists():
        files = [out_path]
    err_text = (proc.stderr or "").strip()
    return proc.returncode, meta, files, err_text


def capture_and_ingest_agency(
    ag: agencies.AgencyConfig,
    *,
    max_pages: int,
    max_pdfs: int,
    browser_mode: str,
    cdp_url: str,
    profile_dir: Path,
    do_archive: bool,
    dry_run: bool,
) -> tuple[bool, dict, str]:
    """1 省庁分をキャプチャ・取り込み・構築・（任意）アーカイブする。"""
    with tempfile.TemporaryDirectory(prefix=f"shingikai_{ag.agency_id}_") as td:
        tmp = Path(td)
        page_rows = ingest_pages.read_manifest(ag.pages_manifest)
        live_index_urls = _select_live_index_urls(ag, page_rows)
        skip_urls = _build_skip_urls(ag)
        extra_html_urls = _collect_extra_html_urls_from_saved_indexes(ag, skip_urls)
        skip_file = tmp / "skip.json"
        skip_file.write_text(json.dumps(skip_urls, ensure_ascii=False), encoding="utf-8")
        extra_html_file = tmp / "extra_html.json"
        extra_html_file.write_text(json.dumps(extra_html_urls, ensure_ascii=False), encoding="utf-8")
        out_path = tmp / f"{ag.agency_id}_bundle.json"

        attempts: list[tuple[str, str]] = []
        if browser_mode == "headless":
            attempts.append(("headless", ""))
            attempts.append(("headed", ""))
        elif browser_mode == "headed":
            attempts.append(("headed", ""))
        else:  # auto
            if ag.agency_id in HEADLESS_OK_AGENCIES:
                attempts.append(("headless", ""))
                attempts.append(("headed", ""))
            else:
                attempts.append(("headed", ""))

        fallback_cdp = cdp_url or (DEFAULT_CDP_PROBE_URL if _is_cdp_reachable(DEFAULT_CDP_PROBE_URL) else "")
        if fallback_cdp:
            attempts.append(("cdp", fallback_cdp))

        rc = 1
        meta: dict = {}
        files: list[Path] = []
        err_text = ""
        used_mode = ""

        for mode, active_cdp in attempts:
            used_mode = mode
            rc, meta, files, err_text = _run_capture_once(
                ag,
                mode=mode,
                cdp_url=active_cdp,
                profile_dir=profile_dir,
                live_index_urls=live_index_urls,
                skip_file=skip_file,
                extra_html_file=extra_html_file,
                out_path=out_path,
                max_pages=max_pages,
                max_pdfs=max_pdfs,
            )
            if rc == 0 and (meta.get("okHtml", 0) > 0 or meta.get("okPdf", 0) > 0):
                break
            if rc != 3:
                break
            print(
                f"[{ag.agency_id}] {mode} で遮断/ブロック検知 ({meta.get('stoppedReason') or err_text})。次のモードを試行します",
                file=sys.stderr,
                flush=True,
            )

        ok_html = int(meta.get("okHtml") or 0)
        ok_pdf = int(meta.get("okPdf") or 0)
        if rc != 0 or (ok_html == 0 and ok_pdf == 0):
            reason = meta.get("stoppedReason") or err_text or f"exit={rc}, okHtml={ok_html}, okPdf={ok_pdf}"
            return False, {"mode": used_mode, "okHtml": ok_html, "okPdf": ok_pdf, "blocked": meta.get("blocked", False)}, reason

        if dry_run:
            return True, {"mode": used_mode, "okHtml": ok_html, "okPdf": ok_pdf, "dry_run": True}, ""

        ing = ingest_pages.ingest_agency_bundles(files, ag)
        councils = ingest_pages.register_councils(ag, from_html=True)
        summary = ingest_pages.build_and_archive_ingested(
            ag,
            do_build=True,
            do_archive=do_archive,
            cleanup_local=do_archive,
            dry_run=dry_run,
        )
        stats = {
            "mode": used_mode,
            "okHtml": ok_html,
            "okPdf": ok_pdf,
            "saved_html": len(ing.saved_html),
            "changed_html": len(ing.changed_html),
            "saved_pdfs": len(ing.saved_pdfs),
            "skipped": len(ing.skipped),
            "councils": len(councils),
            **summary,
        }
        return True, stats, ""


def _git_commit_and_push(target_ids: list[str], repo: Path = REPO) -> tuple[bool, str]:
    allowed_prefixes = tuple(f"raw/{aid}/" for aid in target_ids) + tuple(f"data/{aid}/" for aid in target_ids) + ("data/all/",)
    status_out = subprocess.check_output(["git", "status", "--porcelain", "-uall"], cwd=repo, text=True)
    dirty_lines = [ln for ln in status_out.splitlines() if ln.strip()]
    if not dirty_lines:
        return True, "no changes"

    unrelated = []
    for ln in dirty_lines:
        rel = ln[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if not rel.startswith(allowed_prefixes):
            unrelated.append(rel)
    if unrelated:
        msg = f"unrelated dirty files present; skipping commit/push: {unrelated[:10]}"
        print(f"[tierc] WARN: {msg}", file=sys.stderr, flush=True)
        return False, msg

    stage_paths = [p for p in (
        *[f"raw/{aid}" for aid in target_ids],
        *[f"data/{aid}" for aid in target_ids],
        "data/all",
    ) if (repo / p).exists()]
    subprocess.run(["git", "add", "--", *stage_paths], cwd=repo, check=True)
    diff_rc = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo).returncode
    if diff_rc == 0:
        return True, "no staged changes"

    today = _today_jst()
    subprocess.run(
        ["git", "commit", "-m", f"Update Tier C council database ({today})"],
        cwd=repo,
        check=True,
    )
    for attempt in range(1, 4):
        pull = subprocess.run(["git", "pull", "--rebase"], cwd=repo)
        if pull.returncode != 0:
            # data/all/ のみの競合なら横断再生成で解消を試みる
            unmerged = subprocess.check_output(
                ["git", "diff", "--name-only", "--diff-filter=U"], cwd=repo, text=True
            ).splitlines()
            if unmerged and all(p.startswith("data/all/") for p in unmerged):
                cross_agency.build_cross_tables(repo=repo, write=True)
                subprocess.run(["git", "add", "--", "data/all"], cwd=repo, check=True)
                cont = subprocess.run(["git", "-c", "core.editor=true", "rebase", "--continue"], cwd=repo)
                if cont.returncode != 0:
                    subprocess.run(["git", "rebase", "--abort"], cwd=repo, check=False)
                    return False, f"rebase conflict in {unmerged}"
            else:
                subprocess.run(["git", "rebase", "--abort"], cwd=repo, check=False)
                return False, f"rebase failed (attempt {attempt}): {unmerged}"
        push = subprocess.run(["git", "push"], cwd=repo)
        if push.returncode == 0:
            return True, "committed and pushed"
        if attempt < 3:
            time.sleep(5)
    return False, "git push failed after 3 attempts"


def _append_marker(marker_log: Path | None, line: str) -> None:
    if not marker_log:
        return
    marker_log.parent.mkdir(parents=True, exist_ok=True)
    with marker_log.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agency", default="all", help="対象 Tier C 省庁 ID（all またはカンマ区切り）")
    ap.add_argument("--max-pages", type=int, default=15, help="1 省庁あたりの新規 HTML 上限")
    ap.add_argument("--max-pdfs", type=int, default=25, help="1 省庁あたりの新規 PDF 上限")
    mode_group = ap.add_mutually_exclusive_group()
    mode_group.add_argument("--headed", action="store_true", help="全省庁で実ウィンドウ Chrome を使用")
    mode_group.add_argument("--headless", action="store_true", help="まず headless Chrome を試し、遮断時のみ headed へ切替")
    ap.add_argument("--cdp-url", default="", help="既存 Google Chrome の CDP URL（フォールバック用）")
    ap.add_argument("--profile-dir", type=Path, default=DEFAULT_PROFILE_DIR, help="専用 Chrome プロファイルディレクトリ")
    ap.add_argument("--archive", action="store_true", help="PDF・抽出テキストを GitHub Releases へ退避")
    ap.add_argument("--commit-push", action="store_true", help="Tier C と data/all/ の差分のみ commit & push")
    ap.add_argument("--marker-log", type=Path, default=None, help="鮮度監視マーカーログのパス")
    ap.add_argument("--stamp-file", type=Path, default=DEFAULT_STAMP_FILE, help="当日成功記録ファイルのパス")
    ap.add_argument("--force", action="store_true", help="当日実行済みスタンプを無視して再実行")
    ap.add_argument("--dry-run", action="store_true", help="保存・アーカイブ・commit/push を行わない")
    args = ap.parse_args()

    all_cfg = agencies.load_agencies(REPO / "agencies.json", repo=REPO)
    tier_c_ids = [aid for aid, ag in all_cfg.items() if ag.is_manual]
    if args.agency == "all":
        target_ids = tier_c_ids
    else:
        target_ids = [a.strip() for a in args.agency.split(",") if a.strip()]
        invalid = [a for a in target_ids if a not in all_cfg]
        if invalid:
            print(f"未定義の省庁 ID: {invalid}", file=sys.stderr)
            return 2

    today = _today_jst()
    if not args.force and not args.dry_run and args.stamp_file.exists():
        last_ok = args.stamp_file.read_text(encoding="utf-8").strip()
        if last_ok == today:
            msg = f"{_now_jst_iso()} skipped (already succeeded today: {today})"
            print(msg, file=sys.stderr, flush=True)
            _append_marker(args.marker_log, msg)
            return 0

    browser_mode = "headed" if args.headed else ("headless" if args.headless else "auto")
    ok_list: list[str] = []
    failed_list: list[str] = []
    changed_any = False

    for aid in target_ids:
        ag = all_cfg[aid]
        print(f"[{aid}] {ag.name} 収集開始 (mode={browser_mode})...", flush=True)
        try:
            ok, stats, reason = capture_and_ingest_agency(
                ag,
                max_pages=args.max_pages,
                max_pdfs=args.max_pdfs,
                browser_mode=browser_mode,
                cdp_url=args.cdp_url,
                profile_dir=args.profile_dir,
                do_archive=args.archive,
                dry_run=args.dry_run,
            )
        except Exception as e:
            ok, stats, reason = False, {}, f"{type(e).__name__}: {e}"
        if ok:
            ok_list.append(aid)
            if stats.get("saved_html") or stats.get("saved_pdfs") or stats.get("changed_html"):
                changed_any = True
            print(f"[{aid}] OK: {json.dumps(stats, ensure_ascii=False)}", flush=True)
        else:
            failed_list.append(f"{aid}({reason[:80]})")
            print(f"[{aid}] FAILED: {reason}", file=sys.stderr, flush=True)

    if changed_any and not args.dry_run:
        cross_agency.build_cross_tables(repo=REPO, write=True)

    git_note = ""
    git_ok = True
    if args.commit_push and not args.dry_run and ok_list:
        git_ok, git_note = _git_commit_and_push(tier_c_ids, repo=REPO)
        print(f"[tierc] git: {git_note}", flush=True)

    marker_line = (
        f"{_now_jst_iso()} ok={ok_list} failed={failed_list}"
        + (f" git={git_note}" if git_note else "")
    )
    _append_marker(args.marker_log, marker_line)

    if ok_list and not failed_list and git_ok and not args.dry_run:
        args.stamp_file.parent.mkdir(parents=True, exist_ok=True)
        args.stamp_file.write_text(today + "\n", encoding="utf-8")

    return 0 if (not failed_list and git_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
