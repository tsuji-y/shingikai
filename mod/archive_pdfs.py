#!/usr/bin/env python3
"""取得済み PDF 原本（raw/mod/files/）を GitHub Releases に保管し、台帳 raw/mod/files.csv の release_url を更新する。

2 つのモードを持つ:
1. 増分アップロード（既定）:
   手元にある未アーカイブ（または差し替え後）の PDF を年別 Release（pdfs-YYYY）に個別添付する。
   アセット名は会議体パス＋SHA-256 先頭 8 桁で一意にし、会議体間のファイル名衝突や差し替え時の上書きを防ぐ。
2. ベースライン一括アーカイブ（--bundle）:
   既存の 421 件などの原本を 1 本の .tar.gz にまとめ、pdfs-2026-baseline 等の Release にアップロードする。

使い方:
    python3 mod/archive_pdfs.py --dry-run                       # 対象確認
    python3 mod/archive_pdfs.py                                 # 年別 Release（pdfs-YYYY）へ増分アップロード
    python3 mod/archive_pdfs.py --bundle --tag pdfs-2026-baseline  # 手元の全原本を tar.gz で一括アーカイブ
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_files  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
MEETING_PREFIX = "/j/policy/agenda/meeting/"
_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def detect_repo_slug(cwd: Path = REPO) -> str:
    """git remote origin から owner/repo を取得する。"""
    out = subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=cwd, text=True).strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", out)
    if not m:
        raise RuntimeError(f"GitHub リポジトリ名を判定できません: {out!r}")
    return m.group(1)


def asset_name(url: str, sha256: str) -> str:
    """衝突しない GitHub Release アセット名を作る（例: rinri__pdf__giji_105__a1b2c3d4.pdf）。"""
    path = unquote(urlsplit(url).path)
    if path.startswith(MEETING_PREFIX):
        rel = path[len(MEETING_PREFIX):]
    else:
        rel = path.lstrip("/")
    stem = rel[:-4] if rel.lower().endswith(".pdf") else rel
    parts = [_SAFE_RE.sub("_", p).strip("_") for p in stem.split("/") if p]
    slug = "__".join(p for p in parts if p)
    if not slug:
        slug = "file"
    if len(slug) > 140:
        slug = slug[:140]
    short_hash = (sha256 or hashlib.sha256(url.encode()).hexdigest())[:8]
    return f"{slug}__{short_hash}.pdf"


def needs_upload(row: dict[str, str], files_dir: Path = fetch_files.FILES_DIR) -> bool:
    """ローカルに PDF 原本があり、現在の sha256 が未アーカイブか。"""
    sha = row.get("sha256", "")
    if not sha:
        return False
    url = row.get("url", "")
    try:
        path = fetch_files.local_path(url, files_dir)
    except ValueError:
        return False
    if not path.exists():
        return False
    rel_url = row.get("release_url", "")
    if not rel_url:
        return True
    # 差し替え後（sha256 先頭 8 桁が個別アセット名に含まれない、かつベースライン束でもない場合）
    if "#" not in rel_url and f"__{sha[:8]}.pdf" not in rel_url:
        return True
    return False


UPLOAD_RETRY_BACKOFF = (10.0, 20.0, 40.0, 80.0)
MAX_RELEASE_ASSETS = 950
_CACHED_GH_TOKEN: str | None = None


def _use_rest_api(runner) -> bool:
    """macOS のプロキシ CA（SSL_CERT_FILE）環境では Go 製 gh が SSL_CERT_FILE を読まないため、標準 REST API を使う。"""
    return runner is subprocess.run and sys.platform == "darwin" and bool(os.environ.get("SSL_CERT_FILE"))


def _github_token() -> str:
    global _CACHED_GH_TOKEN
    if _CACHED_GH_TOKEN:
        return _CACHED_GH_TOKEN
    tok = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not tok:
        tok = subprocess.check_output(["gh", "auth", "token"], text=True).strip()
    if not tok:
        raise RuntimeError("GitHub 認証トークンが取得できません（GH_TOKEN または gh auth login を確認してください）")
    _CACHED_GH_TOKEN = tok
    return tok


def _rest_ssl_context() -> ssl.SSLContext:
    cafile = os.environ.get("SSL_CERT_FILE") or None
    return ssl.create_default_context(cafile=cafile)


def _rest_json(method: str, url: str, *, payload: dict | None = None,
               token: str = "", opener=urllib.request.urlopen,
               retry_backoff: tuple[float, ...] = UPLOAD_RETRY_BACKOFF,
               sleep_fn=time.sleep) -> tuple[int, dict]:
    headers = {
        "Authorization": f"Bearer {token or _github_token()}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "shingikai-archive/1.0",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    ctx = _rest_ssl_context()
    for attempt in range(len(retry_backoff) + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with opener(req, context=ctx, timeout=60) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw.decode("utf-8")) if raw else {})
        except urllib.error.HTTPError as e:
            body_raw = e.read()
            if e.code in (408, 429, 500, 502, 503, 504) and attempt < len(retry_backoff):
                wait_s = retry_backoff[attempt]
                print(f"[archive] GitHub API HTTP {e.code} (attempt {attempt + 1})。{wait_s:.0f}秒後に再試行します", file=sys.stderr, flush=True)
                sleep_fn(wait_s)
                continue
            try:
                parsed = json.loads(body_raw.decode("utf-8")) if body_raw else {}
            except Exception:
                parsed = {"message": body_raw.decode("utf-8", errors="replace")[:300]}
            return e.code, parsed
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
            if attempt >= len(retry_backoff):
                raise
            wait_s = retry_backoff[attempt]
            print(f"[archive] GitHub API 通信失敗 ({e})。{wait_s:.0f}秒後に再試行します", file=sys.stderr, flush=True)
            sleep_fn(wait_s)
    raise RuntimeError("unreachable")  # pragma: no cover


def _rest_ensure_release(tag: str, repo_slug: str, title: str, notes: str, *,
                         token: str = "", opener=urllib.request.urlopen,
                         retry_backoff: tuple[float, ...] = UPLOAD_RETRY_BACKOFF,
                         sleep_fn=time.sleep) -> dict:
    tok = token or _github_token()
    get_url = f"https://api.github.com/repos/{repo_slug}/releases/tags/{quote(tag, safe='')}"
    status, data = _rest_json("GET", get_url, token=tok, opener=opener, retry_backoff=retry_backoff, sleep_fn=sleep_fn)
    if status == 200:
        return data
    if status != 404:
        raise RuntimeError(f"Release 確認失敗 ({tag}): HTTP {status} {data}")
    create_url = f"https://api.github.com/repos/{repo_slug}/releases"
    c_status, c_data = _rest_json(
        "POST", create_url,
        payload={"tag_name": tag, "name": title, "body": notes},
        token=tok, opener=opener, retry_backoff=retry_backoff, sleep_fn=sleep_fn,
    )
    if c_status in (200, 201):
        return c_data
    # 並列プロセスによる同時作成競合（422 already_exists）は再 GET で吸収
    if c_status == 422:
        status2, data2 = _rest_json("GET", get_url, token=tok, opener=opener, retry_backoff=retry_backoff, sleep_fn=sleep_fn)
        if status2 == 200:
            return data2
    raise RuntimeError(f"Release 作成失敗 ({tag}): HTTP {c_status} {c_data}")


def _rest_upload_asset(tag: str, asset_path: Path, repo_slug: str, *, clobber: bool = True,
                       token: str = "", opener=urllib.request.urlopen,
                       retry_backoff: tuple[float, ...] = UPLOAD_RETRY_BACKOFF,
                       sleep_fn=time.sleep) -> None:
    tok = token or _github_token()
    get_url = f"https://api.github.com/repos/{repo_slug}/releases/tags/{quote(tag, safe='')}"
    status, rel = _rest_json("GET", get_url, token=tok, opener=opener, retry_backoff=retry_backoff, sleep_fn=sleep_fn)
    if status != 200:
        raise RuntimeError(f"Release 取得失敗 ({tag}): HTTP {status} {rel}")
    rel_id = rel["id"]
    if clobber:
        for existing in rel.get("assets") or []:
            if existing.get("name") == asset_path.name:
                del_url = f"https://api.github.com/repos/{repo_slug}/releases/assets/{existing['id']}"
                _rest_json("DELETE", del_url, token=tok, opener=opener, retry_backoff=retry_backoff, sleep_fn=sleep_fn)
                break

    ctype = "application/pdf" if asset_path.name.lower().endswith(".pdf") else "application/gzip"
    upload_url = f"https://uploads.github.com/repos/{repo_slug}/releases/{rel_id}/assets?name={quote(asset_path.name, safe='')}"
    size = asset_path.stat().st_size
    ctx = _rest_ssl_context()

    for attempt in range(len(retry_backoff) + 1):
        headers = {
            "Authorization": f"Bearer {tok}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "shingikai-archive/1.0",
            "Content-Type": ctype,
            "Content-Length": str(size),
        }
        try:
            with asset_path.open("rb") as fp:
                req = urllib.request.Request(upload_url, data=fp, headers=headers, method="POST")
                with opener(req, context=ctx, timeout=600) as resp:
                    resp.read()
                    return
        except urllib.error.HTTPError as e:
            body_raw = e.read()
            if e.code in (408, 429, 500, 502, 503, 504) and attempt < len(retry_backoff):
                wait_s = retry_backoff[attempt]
                print(
                    f"[archive] Release アップロード失敗 HTTP {e.code} (attempt {attempt + 1}/{len(retry_backoff) + 1})。"
                    f"{wait_s:.0f}秒後に再試行します: {asset_path.name}",
                    file=sys.stderr,
                    flush=True,
                )
                sleep_fn(wait_s)
                continue
            raise RuntimeError(
                f"Release アセット送信失敗 ({tag}/{asset_path.name}): HTTP {e.code} {body_raw.decode('utf-8', errors='replace')[:300]}"
            ) from e
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
            if attempt >= len(retry_backoff):
                raise
            wait_s = retry_backoff[attempt]
            print(
                f"[archive] Release アップロード通信失敗 ({e}, attempt {attempt + 1}/{len(retry_backoff) + 1})。"
                f"{wait_s:.0f}秒後に再試行します: {asset_path.name}",
                file=sys.stderr,
                flush=True,
            )
            sleep_fn(wait_s)


def _run_gh_with_retry(cmd: list[str], *, runner=subprocess.run,
                       retry_backoff: tuple[float, ...] = UPLOAD_RETRY_BACKOFF,
                       sleep_fn=time.sleep) -> subprocess.CompletedProcess:
    """GitHub Releases の一時的な通信障害（HTTP 408/5xx/接続断）に対して指数バックオフで再試行する。"""
    if _use_rest_api(runner) and len(cmd) >= 5 and cmd[:3] == ["gh", "release", "upload"]:
        tag = cmd[3]
        asset_path = Path(cmd[4])
        repo_slug = cmd[cmd.index("--repo") + 1] if "--repo" in cmd else detect_repo_slug()
        clobber = "--clobber" in cmd
        _rest_upload_asset(
            tag, asset_path, repo_slug, clobber=clobber,
            retry_backoff=retry_backoff, sleep_fn=sleep_fn,
        )
        return subprocess.CompletedProcess(cmd, 0)

    for attempt in range(len(retry_backoff) + 1):
        try:
            res = runner(cmd, check=True)
            if isinstance(res, subprocess.CompletedProcess) and res.returncode != 0:
                raise subprocess.CalledProcessError(res.returncode, cmd)
            return res
        except subprocess.CalledProcessError as e:
            if attempt >= len(retry_backoff):
                raise
            wait_s = retry_backoff[attempt]
            print(
                f"[archive] gh コマンド失敗 (attempt {attempt + 1}/{len(retry_backoff) + 1}, "
                f"rc={e.returncode})。{wait_s:.0f}秒後に再試行します: {' '.join(cmd[:5])}",
                file=sys.stderr,
                flush=True,
            )
            sleep_fn(wait_s)
    raise RuntimeError("unreachable")  # pragma: no cover


def ensure_release(tag: str, repo_slug: str, title: str, notes: str, *, runner=subprocess.run,
                   retry_backoff: tuple[float, ...] = UPLOAD_RETRY_BACKOFF,
                   sleep_fn=time.sleep) -> None:
    if _use_rest_api(runner):
        _rest_ensure_release(
            tag, repo_slug, title, notes,
            retry_backoff=retry_backoff, sleep_fn=sleep_fn,
        )
        return
    check = runner(
        ["gh", "release", "view", tag, "--repo", repo_slug],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if check.returncode == 0:
        return
    _run_gh_with_retry(
        ["gh", "release", "create", tag, "--repo", repo_slug, "--title", title, "--notes", notes],
        runner=runner,
        retry_backoff=retry_backoff,
        sleep_fn=sleep_fn,
    )


def _get_release_asset_count(tag: str, repo_slug: str, *, runner=subprocess.run,
                             retry_backoff: tuple[float, ...] = UPLOAD_RETRY_BACKOFF,
                             sleep_fn=time.sleep) -> int | None:
    """Release の現在アセット数を返す。Release が存在しなければ None。"""
    if _use_rest_api(runner):
        get_url = f"https://api.github.com/repos/{repo_slug}/releases/tags/{quote(tag, safe='')}"
        status, data = _rest_json("GET", get_url, retry_backoff=retry_backoff, sleep_fn=sleep_fn)
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"Release 確認失敗 ({tag}): HTTP {status} {data}")
        rel_id = data["id"]
        total = 0
        page = 1
        while True:
            assets_url = f"https://api.github.com/repos/{repo_slug}/releases/{rel_id}/assets?per_page=100&page={page}"
            a_status, a_data = _rest_json("GET", assets_url, retry_backoff=retry_backoff, sleep_fn=sleep_fn)
            if a_status != 200:
                raise RuntimeError(f"Release アセット一覧取得失敗 ({tag}): HTTP {a_status} {a_data}")
            if not isinstance(a_data, list):
                break
            total += len(a_data)
            if len(a_data) < 100:
                break
            page += 1
        return total

    check = runner(
        ["gh", "release", "view", tag, "--repo", repo_slug, "--json", "assets"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    if check.returncode != 0:
        return None
    raw = (getattr(check, "stdout", None) or "").strip()
    if not raw:
        return 0
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    return len(parsed.get("assets") or [])


def _ensure_release_with_capacity_count(
    base_tag: str, repo_slug: str, title_fn, notes: str, *,
    needed_assets: int = 1, max_assets: int = MAX_RELEASE_ASSETS,
    max_parts: int = 20, runner=subprocess.run,
    retry_backoff: tuple[float, ...] = UPLOAD_RETRY_BACKOFF,
    sleep_fn=time.sleep,
) -> tuple[str, int]:
    """アセット上限に収まる Release タグ（必要なら -p2, -p3 ...）を確保し、(tag, 現在件数) を返す。"""
    for part in range(1, max_parts + 1):
        cand = base_tag if part == 1 else f"{base_tag}-p{part}"
        cnt = _get_release_asset_count(
            cand, repo_slug, runner=runner, retry_backoff=retry_backoff, sleep_fn=sleep_fn,
        )
        if cnt is None:
            title = title_fn(cand)
            if _use_rest_api(runner):
                _rest_ensure_release(
                    cand, repo_slug, title, notes,
                    retry_backoff=retry_backoff, sleep_fn=sleep_fn,
                )
            else:
                _run_gh_with_retry(
                    ["gh", "release", "create", cand, "--repo", repo_slug, "--title", title, "--notes", notes],
                    runner=runner,
                    retry_backoff=retry_backoff,
                    sleep_fn=sleep_fn,
                )
            return cand, 0
        if cnt + needed_assets <= max_assets:
            return cand, cnt
        print(
            f"[archive] Release {cand} はアセット上限付近 ({cnt} 件) のため次パートへ切り替えます",
            file=sys.stderr,
            flush=True,
        )
    raise RuntimeError(f"Release {base_tag} の全 {max_parts} パートがアセット上限 ({max_assets}) に達しています")


def ensure_release_with_capacity(
    base_tag: str, repo_slug: str, title_fn, notes: str, *,
    needed_assets: int = 1, max_assets: int = MAX_RELEASE_ASSETS,
    max_parts: int = 20, runner=subprocess.run,
    retry_backoff: tuple[float, ...] = UPLOAD_RETRY_BACKOFF,
    sleep_fn=time.sleep,
) -> str:
    tag, _ = _ensure_release_with_capacity_count(
        base_tag, repo_slug, title_fn, notes,
        needed_assets=needed_assets, max_assets=max_assets, max_parts=max_parts,
        runner=runner, retry_backoff=retry_backoff, sleep_fn=sleep_fn,
    )
    return tag


def upload_incremental(*, manifest: Path = fetch_files.MANIFEST, files_dir: Path = fetch_files.FILES_DIR,
                       tag: str = "", agency_name: str = "防衛省", repo_slug: str = "",
                       dry_run: bool = False, cleanup_local: bool = False,
                       runner=subprocess.run) -> list[tuple[str, str]]:
    """未アーカイブのローカル PDF を年別または月別 Release にアップロードし、台帳の release_url を更新する。"""
    rows = fetch_files.read_manifest(manifest)
    todo = [r for r in rows.values() if needs_upload(r, files_dir)]
    todo.sort(key=lambda r: r["url"])
    if not todo:
        return []

    year = datetime.now(timezone.utc).year
    base_tag = tag or f"pdfs-{year}"
    repo_slug = repo_slug or detect_repo_slug()
    uploaded: list[tuple[str, str]] = []
    notes = f"{agency_name}審議会等の取得済み PDF 原本アーカイブ（出典：{agency_name}ウェブサイト、PDL1.0）。"
    title_fn = lambda t: f"{agency_name} 審議会等 PDF ({t})"

    active_tag = base_tag
    active_count = 0
    if not dry_run:
        active_tag, active_count = _ensure_release_with_capacity_count(
            base_tag,
            repo_slug,
            title_fn,
            notes,
            needed_assets=1,
            runner=runner,
        )

    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        for row in todo:
            url = row["url"]
            src = fetch_files.local_path(url, files_dir)
            name = asset_name(url, row["sha256"])
            if not dry_run and active_count + 1 > MAX_RELEASE_ASSETS:
                active_tag, active_count = _ensure_release_with_capacity_count(
                    base_tag,
                    repo_slug,
                    title_fn,
                    notes,
                    needed_assets=1,
                    runner=runner,
                )
            dl_url = f"https://github.com/{repo_slug}/releases/download/{active_tag}/{name}"
            if not dry_run:
                staged = tmp_dir / name
                shutil.copy2(src, staged)
                _run_gh_with_retry(
                    ["gh", "release", "upload", active_tag, str(staged), "--repo", repo_slug, "--clobber"],
                    runner=runner,
                )
                staged.unlink(missing_ok=True)
                active_count += 1
                row["release_url"] = dl_url
                if cleanup_local:
                    src.unlink(missing_ok=True)
            uploaded.append((url, dl_url))

    if uploaded and not dry_run:
        fetch_files.write_manifest(rows, manifest)
    return uploaded


def _partition_shards(items: list[tuple[dict[str, str], Path]], max_shard_bytes: int) -> list[list[tuple[dict[str, str], Path]]]:
    """ファイル列を max_shard_bytes 以下のシャードに分割する（0 以下なら単一束）。"""
    if max_shard_bytes <= 0:
        return [items] if items else []
    shards: list[list[tuple[dict[str, str], Path]]] = []
    cur: list[tuple[dict[str, str], Path]] = []
    cur_bytes = 0
    for row, src in items:
        sz = src.stat().st_size if src.exists() else 0
        if cur and cur_bytes + sz > max_shard_bytes:
            shards.append(cur)
            cur = []
            cur_bytes = 0
        cur.append((row, src))
        cur_bytes += sz
    if cur:
        shards.append(cur)
    return shards


def upload_baseline_bundle(*, manifest: Path = fetch_files.MANIFEST, files_dir: Path = fetch_files.FILES_DIR,
                           tag: str = "pdfs-2026-baseline", agency_name: str = "防衛省",
                           bundle_name: str = "", repo_slug: str = "", dry_run: bool = False,
                           max_shard_bytes: int = 800 * 1024 * 1024, chunk_id: str = "",
                           cleanup_local: bool = False,
                           runner=subprocess.run) -> list[tuple[str, str]]:
    """手元の取得済み PDF 原本を tar.gz（上限超過時はシャード分割）にまとめて Release へアップロードする。"""
    rows = fetch_files.read_manifest(manifest)
    todo = [r for r in rows.values() if needs_upload(r, files_dir)]
    todo.sort(key=lambda r: r["url"])
    if not todo:
        return []

    repo_slug = repo_slug or detect_repo_slug()
    pairs = [(row, fetch_files.local_path(row["url"], files_dir)) for row in todo]
    shards = _partition_shards(pairs, max_shard_bytes)
    base_stem = bundle_name[:-7] if bundle_name.endswith(".tar.gz") else (bundle_name or f"shingikai-{tag}")
    if chunk_id:
        base_stem = f"{base_stem}-{chunk_id}"
    archived: list[tuple[str, str]] = []

    if dry_run:
        for idx, shard in enumerate(shards, 1):
            sname = f"{base_stem}.tar.gz" if len(shards) == 1 else f"{base_stem}-p{idx:03d}.tar.gz"
            dl_base = f"https://github.com/{repo_slug}/releases/download/{tag}/{sname}"
            for row, src in shard:
                rel = src.relative_to(files_dir).as_posix()
                archived.append((row["url"], f"{dl_base}#{rel}"))
        return archived

    tag = ensure_release_with_capacity(
        tag,
        repo_slug,
        lambda t: f"{agency_name} 審議会等 PDF Baseline ({t})",
        f"{agency_name}審議会等の PDF 原本一括アーカイブ（出典：{agency_name}ウェブサイト、PDL1.0）。",
        needed_assets=len(shards),
        runner=runner,
    )
    for idx, shard in enumerate(shards, 1):
        sname = f"{base_stem}.tar.gz" if len(shards) == 1 else f"{base_stem}-p{idx:03d}.tar.gz"
        dl_base = f"https://github.com/{repo_slug}/releases/download/{tag}/{sname}"
        shard_archived: list[tuple[str, str, Path]] = []
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / sname
            with tarfile.open(tar_path, "w:gz") as tf:
                for row, src in shard:
                    rel = src.relative_to(files_dir).as_posix()
                    tf.add(src, arcname=rel)
                    shard_archived.append((row["url"], f"{dl_base}#{rel}", src))
            _run_gh_with_retry(
                ["gh", "release", "upload", tag, str(tar_path), "--repo", repo_slug, "--clobber"],
                runner=runner,
            )
        for url, rel_url, src in shard_archived:
            rows[url]["release_url"] = rel_url
            archived.append((url, rel_url))
            if cleanup_local:
                src.unlink(missing_ok=True)
        # シャードごとに台帳をチェックポイント保存
        fetch_files.write_manifest(rows, manifest)
    return archived


def upload_subpages_bundle(*, manifest: Path, subpages_dir: Path,
                           tag: str, agency_name: str = "防衛省",
                           repo_slug: str = "", dry_run: bool = False,
                           max_shard_bytes: int = 800 * 1024 * 1024, chunk_id: str = "",
                           cleanup_local: bool = False,
                           runner=subprocess.run) -> list[tuple[str, str]]:
    """取得済み下位 HTML 原本（raw/<ag>/subpages/）を tar.gz で GitHub Releases へ保管する。"""
    import fetch_subpages

    rows = fetch_subpages.read_manifest(manifest)
    pairs: list[tuple[dict[str, str], Path]] = []
    for url in sorted(rows):
        row = rows[url]
        if not row.get("sha256") or row.get("release_url"):
            continue
        try:
            src = fetch_subpages.local_path(url, subpages_dir)
        except ValueError:
            continue
        if src.exists():
            pairs.append((row, src))
    if not pairs:
        return []

    repo_slug = repo_slug or detect_repo_slug()
    shards = _partition_shards(pairs, max_shard_bytes)
    base_stem = f"shingikai-{tag}"
    if chunk_id:
        base_stem = f"{base_stem}-{chunk_id}"
    archived: list[tuple[str, str]] = []

    if dry_run:
        for idx, shard in enumerate(shards, 1):
            sname = f"{base_stem}.tar.gz" if len(shards) == 1 else f"{base_stem}-p{idx:03d}.tar.gz"
            dl_base = f"https://github.com/{repo_slug}/releases/download/{tag}/{sname}"
            for row, src in shard:
                rel = src.relative_to(subpages_dir).as_posix()
                archived.append((row["url"], f"{dl_base}#{rel}"))
        return archived

    tag = ensure_release_with_capacity(
        tag,
        repo_slug,
        lambda t: f"{agency_name} 審議会等 下位HTMLアーカイブ ({t})",
        f"{agency_name}審議会等の下位 HTML 原本アーカイブ（出典：{agency_name}ウェブサイト、PDL1.0）。",
        needed_assets=len(shards),
        runner=runner,
    )
    for idx, shard in enumerate(shards, 1):
        sname = f"{base_stem}.tar.gz" if len(shards) == 1 else f"{base_stem}-p{idx:03d}.tar.gz"
        dl_base = f"https://github.com/{repo_slug}/releases/download/{tag}/{sname}"
        shard_archived: list[tuple[str, str, Path]] = []
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / sname
            with tarfile.open(tar_path, "w:gz") as tf:
                for row, src in shard:
                    rel = src.relative_to(subpages_dir).as_posix()
                    tf.add(src, arcname=rel)
                    shard_archived.append((row["url"], f"{dl_base}#{rel}", src))
            _run_gh_with_retry(
                ["gh", "release", "upload", tag, str(tar_path), "--repo", repo_slug, "--clobber"],
                runner=runner,
            )
        for url, rel_url, src in shard_archived:
            rows[url]["release_url"] = rel_url
            archived.append((url, rel_url))
            if cleanup_local:
                src.unlink(missing_ok=True)
        fetch_subpages.write_manifest(rows, manifest)
    return archived


def upload_texts_bundle(*, texts_csv: Path, text_dir: Path, repo: Path = REPO,
                        tag: str, agency_name: str = "防衛省",
                        repo_slug: str = "", dry_run: bool = False,
                        max_shard_bytes: int = 800 * 1024 * 1024, chunk_id: str = "",
                        cleanup_local: bool = False,
                        runner=subprocess.run) -> list[tuple[str, str]]:
    """抽出済みテキスト（data/<ag>/text/）を tar.gz シャードで GitHub Releases へ保管し、texts.csv の release_url を更新する。"""
    import extract_text

    rows_list = extract_text.read_csv(texts_csv)
    rows = {r["url"]: r for r in rows_list}
    pairs: list[tuple[dict[str, str], Path]] = []
    for url in sorted(rows):
        row = rows[url]
        rel_txt = (row.get("text") or "").strip()
        if not rel_txt or row.get("release_url"):
            continue
        src = repo / rel_txt
        if src.exists() and src.is_file():
            pairs.append((row, src))
    if not pairs:
        return []

    repo_slug = repo_slug or detect_repo_slug()
    shards = _partition_shards(pairs, max_shard_bytes)
    base_stem = f"shingikai-{tag}"
    if chunk_id:
        base_stem = f"{base_stem}-{chunk_id}"
    archived: list[tuple[str, str]] = []

    def _arcname(src: Path) -> str:
        try:
            return src.relative_to(text_dir).as_posix()
        except ValueError:
            return src.name

    if dry_run:
        for idx, shard in enumerate(shards, 1):
            sname = f"{base_stem}.tar.gz" if len(shards) == 1 else f"{base_stem}-p{idx:03d}.tar.gz"
            dl_base = f"https://github.com/{repo_slug}/releases/download/{tag}/{sname}"
            for row, src in shard:
                archived.append((row["url"], f"{dl_base}#{_arcname(src)}"))
        return archived

    tag = ensure_release_with_capacity(
        tag,
        repo_slug,
        lambda t: f"{agency_name} 審議会等 抽出テキストアーカイブ ({t})",
        f"{agency_name}審議会等の PDF・下位 HTML 抽出テキストアーカイブ（出典：{agency_name}ウェブサイト、PDL1.0）。",
        needed_assets=len(shards),
        runner=runner,
    )
    for idx, shard in enumerate(shards, 1):
        sname = f"{base_stem}.tar.gz" if len(shards) == 1 else f"{base_stem}-p{idx:03d}.tar.gz"
        dl_base = f"https://github.com/{repo_slug}/releases/download/{tag}/{sname}"
        shard_archived: list[tuple[str, str, Path]] = []
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / sname
            with tarfile.open(tar_path, "w:gz") as tf:
                for row, src in shard:
                    rel = _arcname(src)
                    tf.add(src, arcname=rel)
                    shard_archived.append((row["url"], f"{dl_base}#{rel}", src))
            _run_gh_with_retry(
                ["gh", "release", "upload", tag, str(tar_path), "--repo", repo_slug, "--clobber"],
                runner=runner,
            )
        for url, rel_url, src in shard_archived:
            rows[url]["release_url"] = rel_url
            archived.append((url, rel_url))
            if cleanup_local:
                src.unlink(missing_ok=True)
        extract_text.write_csv(texts_csv, list(rows.values()))
    return archived


def main() -> int:
    import agencies

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agency", default="mod", help="対象の省庁 ID（既定: mod）")
    ap.add_argument("--tag", default="", help="アップロード先の Release タグ（既定: <agency>-pdfs-YYYY）")
    ap.add_argument("--monthly", action="store_true", help="タグを月別（<prefix>-YYYY-MM）にして 1000 アセット上限を回避する")
    ap.add_argument("--repo", default="", help="GitHub リポジトリ（owner/repo。省略時は origin から自動判定）")
    ap.add_argument("--bundle", action="store_true", help="手元の対象 PDF を tar.gz（800MB シャード分割）でアップロードする")
    ap.add_argument("--subpages", action="store_true", help="下位 HTML 原本（raw/<ag>/subpages/）を tar.gz でアップロードする")
    ap.add_argument("--texts", action="store_true", help="抽出テキスト（data/<ag>/text/）を tar.gz でアップロードする")
    ap.add_argument("--chunk-id", default="", help="バンドルファイル名に付与するチャンク識別子（既存アセットの上書き防止）")
    ap.add_argument("--max-shard-mb", type=int, default=800, help="1 シャードの最大サイズ（MB。既定: 800）")
    ap.add_argument("--cleanup-local", action="store_true", help="アップロード成功後にローカルファイルを削除する")
    ap.add_argument("--dry-run", action="store_true", help="アップロードと台帳更新を行わず対象だけ表示する")
    args = ap.parse_args()

    ag = agencies.get_agency(args.agency)
    now = datetime.now(timezone.utc)
    period = now.strftime("%Y-%m") if args.monthly else str(now.year)
    max_shard_bytes = args.max_shard_mb * 1024 * 1024

    if args.texts:
        tag = args.tag or f"{ag.text_release_tag_prefix}-{period}"
        res = upload_texts_bundle(
            texts_csv=ag.data_dir / "texts.csv", text_dir=ag.data_dir / "text", repo=ag.repo,
            tag=tag, agency_name=ag.name, repo_slug=args.repo, dry_run=args.dry_run,
            max_shard_bytes=max_shard_bytes, chunk_id=args.chunk_id,
            cleanup_local=args.cleanup_local,
        )
        kind = "テキスト"
    elif args.subpages:
        tag = args.tag or f"{ag.html_release_tag_prefix}-{period}"
        res = upload_subpages_bundle(
            manifest=ag.subpages_manifest, subpages_dir=ag.raw_subpages_dir,
            tag=tag, agency_name=ag.name, repo_slug=args.repo, dry_run=args.dry_run,
            max_shard_bytes=max_shard_bytes, chunk_id=args.chunk_id,
            cleanup_local=args.cleanup_local,
        )
        kind = "下位HTML"
    elif args.bundle:
        tag = args.tag or (f"{ag.release_tag_prefix}-{period}" if args.monthly else f"{ag.release_tag_prefix}-{period}-baseline")
        res = upload_baseline_bundle(
            manifest=ag.files_manifest, files_dir=ag.raw_files_dir,
            tag=tag, agency_name=ag.name, repo_slug=args.repo, dry_run=args.dry_run,
            max_shard_bytes=max_shard_bytes, chunk_id=args.chunk_id,
            cleanup_local=args.cleanup_local,
        )
        kind = "PDF"
    else:
        tag = args.tag or f"{ag.release_tag_prefix}-{period}"
        res = upload_incremental(
            manifest=ag.files_manifest, files_dir=ag.raw_files_dir,
            tag=tag, agency_name=ag.name, repo_slug=args.repo, dry_run=args.dry_run,
            cleanup_local=args.cleanup_local,
        )
        kind = "PDF"

    tag_str = "（dry-run）" if args.dry_run else ""
    print(f"[{ag.agency_id}] {kind} アーカイブ対象: {len(res)} 件{tag_str}")
    for url, rel_url in res[:20]:
        print(f"  {url} -> {rel_url}")
    if len(res) > 20:
        print(f"  ... ほか {len(res) - 20} 件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
