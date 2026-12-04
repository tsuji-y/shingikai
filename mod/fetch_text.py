#!/usr/bin/env python3
"""審議会データベースの横断キーワード検索および本文テキスト取得（ローカル / GitHub Releases tar.gz）CLI。

AI エージェントや研究者が「特定分野の最近の動向」を 1〜2 コマンドで探査・精読するためのヘルパー:
1. --search : data/all/recent_meetings.csv（会議単位）または data/<ag>/catalog/YYYY.csv（資料単位）を横断検索。
2. --url / --meeting : 該当資料の抽出テキストを取得して表示する（ローカル .txt があれば直接、
   GitHub Releases の tar.gz#member にある場合はキャッシュ付きで該当メンバーのみ展開）。

使い方:
    python3 mod/fetch_text.py --search "生成AI" --since 2025-01-01 --limit 20
    python3 mod/fetch_text.py --search "生成AI" --scope docs --agency digital,mhlw --years 2025,2026
    python3 mod/fetch_text.py --url "https://github.com/.../shingikai-mhlw-texts-2026-backfill-...tar.gz#content/001.txt"
    python3 mod/fetch_text.py --agency mhlw --meeting "shingi-hosho_126698#1" --minutes-only
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import os
import posixpath
import ssl
import sys
import tarfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agencies  # noqa: E402
import build_index  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
DEFAULT_CACHE_DIR = Path("/tmp/shingikai_text_cache")


def parse_release_fragment(release_url: str) -> tuple[str, str]:
    """`https://.../bundle.tar.gz#rel/path.txt` を (bundle_url, member_path) に分解する。"""
    if "#" not in release_url:
        return release_url, ""
    base, member = release_url.split("#", 1)
    norm = posixpath.normpath(member.lstrip("/"))
    if norm in ("", ".", "..") or norm.startswith("../"):
        raise ValueError(f"不正な tar メンバーパスです: {member!r}")
    return base, norm


def _download_bundle(bundle_url: str, cache_dir: Path, *, opener=urllib.request.urlopen) -> Path:
    """tar.gz バンドルをキャッシュディレクトリへダウンロードし（既にあれば再利用）、パスを返す。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(bundle_url.encode("utf-8")).hexdigest()[:16]
    fname = Path(bundle_url.split("?")[0]).name or "bundle.tar.gz"
    cached = cache_dir / f"{digest}_{fname}"
    if cached.exists() and cached.stat().st_size > 0:
        return cached
    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
    req = urllib.request.Request(bundle_url, headers={"User-Agent": "shingikai-fetch-text/1.0"})
    tmp = cached.with_suffix(".part")
    with opener(req, context=ctx, timeout=300) as resp, tmp.open("wb") as out:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
    tmp.replace(cached)
    return cached


def read_text_from_bundle(tar_path: Path, member: str) -> str:
    """tar.gz 内から指定メンバー 1 件だけを UTF-8 テキストとして読み出す。"""
    with tarfile.open(tar_path, "r:gz") as tf:
        try:
            info = tf.getmember(member)
        except KeyError:
            info = tf.getmember("./" + member)
        fp = tf.extractfile(info)
        if fp is None:
            raise FileNotFoundError(f"tar メンバーが通常ファイルではありません: {member}")
        return fp.read().decode("utf-8", errors="replace")


def fetch_text(*, text_path: str = "", text_release_url: str = "",
               repo: Path = REPO, cache_dir: Path = DEFAULT_CACHE_DIR,
               opener=urllib.request.urlopen) -> str:
    """ローカル text_path（存在すれば優先）または GitHub Releases の tar.gz#member から本文テキストを返す。"""
    if text_path:
        local = repo / text_path
        if local.is_file():
            return local.read_text(encoding="utf-8", errors="replace")
    if not text_release_url:
        raise FileNotFoundError(f"ローカルテキストも text_release_url も見つかりません: {text_path!r}")
    bundle_url, member = parse_release_fragment(text_release_url)
    tar_path = _download_bundle(bundle_url, cache_dir, opener=opener)
    if not member:
        return tar_path.read_text(encoding="utf-8", errors="replace")
    return read_text_from_bundle(tar_path, member)


def search_meetings(query: str, *, repo: Path = REPO, agency_ids: set[str] | None = None,
                    since: str = "", limit: int = 30) -> list[dict[str, str]]:
    """data/all/recent_meetings.csv を対象にキーワード横断検索する（開催日降順）。"""
    p = repo / "data" / "all" / "recent_meetings.csv"
    if not p.exists():
        return []
    terms = [t.lower() for t in query.split() if t.strip()]
    hits: list[dict[str, str]] = []
    with p.open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if agency_ids and r.get("agency_id") not in agency_ids:
                continue
            if since and (r.get("date") or "") < since:
                continue
            hay = " ".join((
                r.get("agency_name", ""),
                r.get("council_name", ""),
                r.get("label", ""),
                r.get("agenda", ""),
            )).lower()
            if all(t in hay for t in terms):
                hits.append(r)
                if limit and len(hits) >= limit:
                    break
    return hits


def search_catalog_docs(query: str, *, repo: Path = REPO, agency_ids: list[str] | None = None,
                        years: set[str] | None = None, since: str = "",
                        doc_types: set[str] | None = None, limit: int = 30) -> list[dict[str, str]]:
    """省庁別・年別分割 catalog/YYYY.csv を横断検索する（開催日降順）。"""
    all_ags = agencies.load_agencies(repo / "agencies.json", repo=repo)
    target_ids = agency_ids or list(all_ags.keys())
    terms = [t.lower() for t in query.split() if t.strip()]
    hits: list[dict[str, str]] = []
    for aid in target_ids:
        ag = all_ags.get(aid)
        if not ag:
            continue
        for r in build_index.iter_agency_catalog_rows(ag, years=years):
            if since and (r.get("meeting_date") or "") < since:
                continue
            if doc_types and r.get("doc_type") not in doc_types:
                continue
            hay = " ".join((
                r.get("agency_name", ""),
                r.get("council_name", ""),
                r.get("meeting_label", ""),
                r.get("doc_type", ""),
                r.get("title", ""),
            )).lower()
            if all(t in hay for t in terms):
                hits.append(r)
    hits.sort(key=lambda r: (build_index._desc_date_key(r.get("meeting_date", "")), r.get("agency_id", ""), r.get("url", "")))
    return hits[:limit] if limit else hits


def find_docs_for_meeting(agency_id: str, meeting_id: str, *, repo: Path = REPO,
                          minutes_only: bool = False) -> list[dict[str, str]]:
    ag = agencies.get_agency(agency_id, repo=repo)
    out: list[dict[str, str]] = []
    for r in build_index.iter_agency_catalog_rows(ag):
        if r.get("meeting_id") != meeting_id:
            continue
        if minutes_only and r.get("doc_type") not in ("議事録", "議事要旨", "議事次第"):
            continue
        if r.get("text_path") or r.get("text_release_url"):
            out.append(r)
    return out


def lookup_doc_by_url(url: str, *, repo: Path = REPO, agency_id: str = "") -> dict[str, str] | None:
    all_ags = agencies.load_agencies(repo / "agencies.json", repo=repo)
    target_ids = [agency_id] if agency_id else list(all_ags.keys())
    for aid in target_ids:
        ag = all_ags.get(aid)
        if not ag:
            continue
        for r in build_index.iter_agency_catalog_rows(ag):
            if r.get("url") == url or r.get("text_release_url") == url:
                return r
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--search", default="", help="スペース区切り AND 検索キーワード")
    ap.add_argument("--scope", choices=("meetings", "docs"), default="meetings",
                    help="検索対象（meetings=data/all/recent_meetings.csv、docs=省庁別年別 catalog）")
    ap.add_argument("--agency", default="", help="対象省庁 ID（カンマ区切り可）")
    ap.add_argument("--years", default="", help="--scope docs 時の対象年（カンマ区切り、例: 2025,2026）")
    ap.add_argument("--since", default="", help="開催日の下限（YYYY-MM-DD）")
    ap.add_argument("--doc-types", default="", help="--scope docs 時の資料種別（カンマ区切り）")
    ap.add_argument("--limit", type=int, default=30, help="検索表示上限（既定: 30）")
    ap.add_argument("--url", default="", help="本文を取得したい資料 URL または text_release_url")
    ap.add_argument("--meeting", default="", help="本文を取得したい meeting_id（--agency と併用）")
    ap.add_argument("--minutes-only", action="store_true", help="--meeting 時に議事録・議事要旨・議事次第のみ取得")
    ap.add_argument("--max-chars", type=int, default=0, help="標準出力に出す文字数上限（0 で全文）")
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="tar.gz キャッシュディレクトリ")
    args = ap.parse_args()

    ag_list = [a.strip() for a in args.agency.split(",") if a.strip()] or None
    yr_set = {y.strip() for y in args.years.split(",") if y.strip()} or None
    dt_set = {t.strip() for t in args.doc_types.split(",") if t.strip()} or None

    if args.search:
        if args.scope == "meetings":
            hits = search_meetings(args.search, agency_ids=set(ag_list) if ag_list else None, since=args.since, limit=args.limit)
            for h in hits:
                print(
                    f"{h['date']} [{h['agency_id']}:{h['council_name']}] {h['label']} | "
                    f"{h['agenda'][:80]} | docs={h['n_documents']} | meeting={h['meeting_id']} | "
                    f"text={h['minutes_text_release_url'] or h['minutes_text_path'] or '-'}"
                )
            print(f"--- {len(hits)} meetings matched ---")
            return 0
        hits = search_catalog_docs(args.search, agency_ids=ag_list, years=yr_set, since=args.since, doc_types=dt_set, limit=args.limit)
        for h in hits:
            print(
                f"{h['meeting_date'] or '----'} [{h['agency_id']}:{h['council_name']}] ({h['doc_type']}) "
                f"{h['title'][:80]} | text={h['text_release_url'] or h['text_path'] or '-'}"
            )
        print(f"--- {len(hits)} docs matched ---")
        return 0

    if args.url:
        if "#" in args.url and "/releases/download/" in args.url:
            txt = fetch_text(text_release_url=args.url, cache_dir=args.cache_dir)
        else:
            rec = lookup_doc_by_url(args.url, agency_id=ag_list[0] if ag_list else "")
            if not rec:
                print(f"索引に見つかりません: {args.url}", file=sys.stderr)
                return 1
            txt = fetch_text(
                text_path=rec.get("text_path", ""),
                text_release_url=rec.get("text_release_url", ""),
                cache_dir=args.cache_dir,
            )
        print(txt[: args.max_chars] if args.max_chars else txt)
        return 0

    if args.meeting:
        if not ag_list or len(ag_list) != 1:
            ap.error("--meeting には --agency <1省庁ID> を指定してください")
        docs = find_docs_for_meeting(ag_list[0], args.meeting, minutes_only=args.minutes_only)
        if not docs:
            print(f"テキスト付き資料が見つかりません: {ag_list[0]} {args.meeting}", file=sys.stderr)
            return 1
        for d in docs:
            print(f"=== [{d['doc_type']}] {d['title']} ({d['url']}) ===")
            txt = fetch_text(
                text_path=d.get("text_path", ""),
                text_release_url=d.get("text_release_url", ""),
                cache_dir=args.cache_dir,
            )
            print(txt[: args.max_chars] if args.max_chars else txt)
        return 0

    ap.error("--search / --url / --meeting のいずれかを指定してください")
    return 2


if __name__ == "__main__":
    sys.exit(main())
