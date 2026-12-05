#!/usr/bin/env python3
"""抜き取り検証用の確認表（checks/attendance_sample.md 等）を作る。

議事要旨・議事録から開催日時・場所・出席者を読み取った会議を無作為に選び、読み取った値と、
読み取り元の本文の冒頭を並べる。人が原資料（PDF）と見比べて、チェック欄に結果を書き込む。

会議体ごとに最低 1 件を選び、残りは全体から選ぶ。乱数の種を固定しているので、同じデータなら
同じ会議が選ばれる。--agency all / non-mod / カンマ区切りで複数省庁横断の確認表も生成でき、
ローカルに本文テキストが無い省庁は GitHub Releases（texts.csv の release_url）から自動取得する。

使い方:
    python3 mod/make_check_sheet.py                                            # 防衛省 30 件
    python3 mod/make_check_sheet.py --agency non-mod --per-agency 2 --out checks/multi_agency_sample.md
    python3 mod/make_check_sheet.py --agency mhlw --n 20 --out checks/mhlw_sample.md
"""
from __future__ import annotations

import argparse
import csv
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agencies  # noqa: E402
import fetch_text  # noqa: E402
import minutes  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "data" / "mod"
OUT = REPO / "checks" / "attendance_sample.md"
EXCERPT_LINES = 35


def read(name: str, data_dir: Path = DATA) -> list[dict[str, str]]:
    p = data_dir / name
    if not p.exists():
        return []
    with p.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def sample(candidates: list[dict[str, str]], n: int, seed: int) -> list[dict[str, str]]:
    """会議体ごとに 1 件ずつ選んでから、残りを全体から選ぶ。戻り値は meetings.csv の順。"""
    if not candidates or n <= 0:
        return []
    rng = random.Random(seed)
    by_council: dict[str, list[dict[str, str]]] = {}
    for m in candidates:
        by_council.setdefault(m["council_id"], []).append(m)
    council_keys = sorted(by_council)
    if len(council_keys) > n:
        rng.shuffle(council_keys)
        council_keys = council_keys[:n]
    picked = {rng.choice(by_council[cid])["meeting_id"] for cid in council_keys}
    rest = [m["meeting_id"] for m in candidates if m["meeting_id"] not in picked]
    rng.shuffle(rest)
    picked.update(rest[:max(0, n - len(picked))])
    return [m for m in candidates if m["meeting_id"] in picked]


def excerpt(text: str) -> list[str]:
    """本文 1 ページ目の冒頭。本文の始まり（「議事」など）の 2 行先までで切る。"""
    lines = [ln for ln in text.split("\f", 1)[0].split("\n") if ln.strip()][:EXCERPT_LINES]
    seen_field = False
    for i, line in enumerate(lines):
        name, _, numbered = minutes._heading(line)
        if name == "body" and (numbered or seen_field):
            return lines[:i + 3]
        seen_field = seen_field or name in ("date", "place", "attendees", "agenda")
    return lines


def _load_excerpt(source: str, texts_by_url: dict[str, dict[str, str]], *,
                  repo: Path = REPO, fetch_releases: bool = True) -> list[str]:
    trow = texts_by_url.get(source, {})
    text_path = trow.get("text", "")
    rel_url = trow.get("release_url", "")
    if text_path and (repo / text_path).is_file():
        return excerpt((repo / text_path).read_text(encoding="utf-8"))
    if fetch_releases and rel_url:
        try:
            body = fetch_text.fetch_text(text_path=text_path, text_release_url=rel_url, repo=repo)
            return excerpt(body)
        except Exception as e:
            return [f"（Release 取得失敗: {e}）"]
    return ["（本文ローカル不在・Release 未取得）"]


def resolve_agencies(spec: str, *, repo: Path = REPO) -> list[str]:
    cfg_path = repo / "agencies.json" if (repo / "agencies.json").exists() else agencies.AGENCIES_JSON
    all_ids = list(agencies.load_agencies(cfg_path, repo=repo).keys())
    s = (spec or "mod").strip()
    if s == "all":
        return all_ids
    if s == "non-mod":
        return [a for a in all_ids if a != "mod"]
    return [a.strip() for a in s.split(",") if a.strip()]


def build_sheet(*, agency_spec: str = "mod", n: int = 30, per_agency: int = 0,
                seed: int = 20261119, repo: Path = REPO,
                fetch_releases: bool = True) -> tuple[str, int, int, int]:
    """確認表 Markdown を生成し、(markdown, 抽出会議数, 候補会議数, 会議体数) を返す。"""
    cfg_path = repo / "agencies.json" if (repo / "agencies.json").exists() else agencies.AGENCIES_JSON
    aids = resolve_agencies(agency_spec, repo=repo)
    multi = len(aids) > 1

    entries: list[tuple[agencies.AgencyConfig, dict[str, str], dict[str, str], list[dict[str, str]], dict[str, dict[str, str]]]] = []
    total_candidates = 0
    for idx, aid in enumerate(aids):
        ag = agencies.get_agency(aid, path=cfg_path, repo=repo)
        councils = {r["council_id"]: r["name"] for r in read("councils.csv", ag.data_dir)}
        attendance: dict[str, list[dict[str, str]]] = {}
        for a in read("attendance.csv", ag.data_dir):
            attendance.setdefault(a["meeting_id"], []).append(a)
        texts_by_url: dict[str, dict[str, str]] = {}
        for r in read("texts.csv", ag.data_dir):
            if r.get("url"):
                texts_by_url[r["url"]] = r
        for d in read("documents.csv", ag.data_dir):
            if d.get("url") and d.get("text") and d["url"] not in texts_by_url:
                texts_by_url[d["url"]] = {"text": d["text"], "release_url": ""}
        candidates = [
            m for m in read("meetings.csv", ag.data_dir)
            if "pdf" in m["found_by"].split("+") and m["meeting_id"] in attendance
        ]
        total_candidates += len(candidates)
        if not candidates:
            continue
        k = per_agency if per_agency > 0 else (max(1, n // max(1, len(aids))) if multi else n)
        chosen = sample(candidates, k, seed + idx)
        for m in chosen:
            entries.append((ag, councils, m, attendance[m["meeting_id"]], texts_by_url))

    title = (
        "# 他省庁横断 抜き取り検証：開催日時・場所・出席者"
        if multi else "# 抜き取り検証：開催日時・場所・出席者"
    )
    scope_desc = f"対象省庁 `{agency_spec}`（{len({e[0].agency_id for e in entries})} 省庁）" if multi else f"`{aids[0]}`"
    out = [
        title, "",
        f"{scope_desc} の議事要旨・議事録から出席者を読み取った {total_candidates} 会議のうち "
        f"{len(entries)} 会議を無作為に選んだ（乱数の種 {seed}）。", "",
        "各会議について、「読み取った値」が「原資料」のリンク先の PDF と合っているかを確かめ、チェック欄に印を付ける。"
        "「本文の冒頭」は PDF から機械的に抽出したテキストで、読み取りはこのテキストに対して行っている。"
        "PDF とテキストが違っていれば、それも誤りとして記録する。", "",
    ]
    for i, (ag, councils, m, rows, texts_by_url) in enumerate(entries, 1):
        source = rows[0]["source"]
        heading = f"## {i}. [{ag.agency_id}] {m['meeting_id']}" if multi else f"## {i}. {m['meeting_id']}"
        cname = councils.get(m["council_id"], m["council_id"])
        prefix = f"{ag.name} / " if multi else ""
        out += [
            heading, "",
            f"{prefix}{cname}" + (f"（{m['body']}）" if m["body"] else ""), "",
            f"原資料：<{source}>", "",
            "| 項目 | 読み取った値 |", "|---|---|",
            f"| 開催日 | {m['date']} |", f"| 時刻 | {m['time']} |", f"| 場所 | {m['place']} |",
            f"| 出席者 | {len(rows)} 人 |", "",
        ]
        group = None
        for a in rows:
            if a["group"] != group:
                group = a["group"]
                out.append(f"- **{group or '（区分なし）'}**")
            detail = " / ".join(x for x in (a["surname"], a["role"]) if x)
            out.append(f"  - {a['name_raw']}" + (f" → {detail}" if detail else ""))
        out += ["", "本文の冒頭：", "", "```text"]
        out += _load_excerpt(source, texts_by_url, repo=repo, fetch_releases=fetch_releases)
        out += [
            "```", "",
            "- [ ] 開催日・時刻・場所が原資料と一致",
            "- [ ] 出席者が過不足なく一致（区分・姓・役職を含む）",
            "- メモ：", "",
        ]
    n_councils = len({(e[0].agency_id, e[2]["council_id"]) for e in entries})
    return "\n".join(out), len(entries), total_candidates, n_councils


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agency", default="mod", help="対象省庁 ID（既定: mod。all / non-mod / カンマ区切り可）")
    ap.add_argument("--n", type=int, default=30, help="抽出件数（単一省庁または --per-agency 未指定時）")
    ap.add_argument("--per-agency", type=int, default=0, help="複数省庁時に各省庁から抽出する件数")
    ap.add_argument("--seed", type=int, default=20261119)
    ap.add_argument("--no-fetch-releases", action="store_true", help="Release からのテキスト取得を無効化")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()

    md, n_chosen, n_cands, n_councils = build_sheet(
        agency_spec=args.agency, n=args.n, per_agency=args.per_agency,
        seed=args.seed, repo=REPO, fetch_releases=not args.no_fetch_releases,
    )
    target = args.out.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(md, encoding="utf-8", newline="\n")
    try:
        rel = target.relative_to(REPO).as_posix()
    except ValueError:
        rel = str(target)
    print(f"{rel}: {n_chosen} 会議（候補 {n_cands} 会議、{n_councils} 会議体）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
