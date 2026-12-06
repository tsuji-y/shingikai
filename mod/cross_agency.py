#!/usr/bin/env python3
"""全省庁（data/<agency>/）の表を横断集計し、data/all/ の横断表を生成する。

出力する表:
- data/all/agencies.csv        : 省庁別の収録件数サマリ（会議体・会議・資料・委員・人物・HTML・PDF）
- data/all/councils.csv        : 全 16 省庁の会議体一覧（最終開催日・回数・所掌概要つき、AI 探査の入口）
- data/all/recent_meetings.csv : 全 16 省庁・直近 2 年の会議サマリ（開催日降順・議題・議事録 Release URL 付き）
- data/all/persons_cross.csv   : 省庁横断の人物名寄せ表（複数省庁の審議会を兼任する有識者等を一覧化）
- data/all/recent_events.csv   : 全省庁の直近更新イベント一覧

使い方:
    python3 mod/cross_agency.py
    python3 mod/cross_agency.py --dry-run
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agencies  # noqa: E402
import build_db  # noqa: E402
import build_index  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
ALL_DIR = REPO / "data" / "all"

AGENCY_SUMMARY_FIELDS = [
    "agency_id", "name", "tier", "stage", "base_url",
    "councils", "meetings", "documents", "members", "persons",
    "pages", "pdfs", "last_fetched_at", "pdfs_target", "subpages", "texts",
]
COUNCIL_ALL_FIELDS = [
    "agency_id", "agency_name", "council_id", "section", "name",
    "n_meetings", "first_date", "last_date", "n_documents",
    "overview", "url",
]
RECENT_MEETING_FIELDS = [
    "date", "agency_id", "agency_name", "council_id", "council_name",
    "meeting_id", "label", "agenda", "n_documents",
    "minutes_url", "minutes_text_path", "minutes_text_release_url", "catalog_file",
]
PERSON_CROSS_FIELDS = [
    "person_id", "name", "agency_count", "agencies",
    "council_count", "councils", "roles", "affiliations",
    "n_meetings",
]
RECENT_EVENT_FIELDS = [
    "detected_at", "agency_id", "event_type", "council_id",
    "meeting_id", "target_key", "before", "after", "source",
]
_OVERVIEW_KEYS = ("所掌事務", "設置趣旨", "目的", "検討事項", "概要", "調査審議事項")
_MINUTES_PRIORITY = {"議事録": 0, "議事要旨": 1, "議事次第": 2}


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _pick_overview(profiles: list[dict[str, str]]) -> dict[str, str]:
    """council_profiles.csv から会議体ごとの短い所掌・概要テキスト（最大 200 文字）を抽出する。"""
    by_cid: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for r in profiles:
        cid = r.get("council_id", "")
        key = r.get("key", "")
        val = " ".join((r.get("value") or "").split())
        if not cid or not val:
            continue
        prio = 99
        for i, kw in enumerate(_OVERVIEW_KEYS):
            if kw in key:
                prio = i
                break
        if prio < 99:
            by_cid[cid].append((prio, val))
    out: dict[str, str] = {}
    for cid, items in by_cid.items():
        items.sort(key=lambda x: x[0])
        txt = items[0][1]
        out[cid] = (txt[:197] + "...") if len(txt) > 200 else txt
    return out


def build_cross_tables(repo: Path = REPO, *, max_events: int = 1000,
                       recent_meeting_days: int = 730,
                       write: bool = True) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    all_cfgs = agencies.load_agencies(repo / "agencies.json", repo=repo)
    agency_rows: list[dict[str, str]] = []
    all_councils: list[dict[str, str]] = []
    all_meetings_dated: list[dict[str, str]] = []
    person_by_id: dict[str, dict] = {}
    all_events: list[dict[str, str]] = []

    for aid, ag in all_cfgs.items():
        councils = _read_csv(ag.data_dir / "councils.csv")
        profiles = _read_csv(ag.data_dir / "council_profiles.csv")
        meetings = _read_csv(ag.data_dir / "meetings.csv")
        documents = _read_csv(ag.data_dir / "documents.csv")
        members = _read_csv(ag.data_dir / "members.csv")
        persons_rows = _read_csv(ag.data_dir / "persons.csv")
        pages_rows = _read_csv(ag.pages_manifest)
        files_rows = _read_csv(ag.files_manifest)
        subpages_rows = _read_csv(ag.subpages_manifest)
        texts_rows = _read_csv(ag.data_dir / "texts.csv")
        events_rows = _read_csv(ag.data_dir / "events.csv")

        if ag.is_manual and not (councils or pages_rows or files_rows or subpages_rows or texts_rows or events_rows):
            continue

        ok_pages = [r for r in pages_rows if r.get("status") == "200"]
        ok_pdfs = [r for r in files_rows if r.get("sha256")]
        ok_subpages = [r for r in subpages_rows if r.get("sha256")]
        ok_texts = [r for r in texts_rows if r.get("text")]
        allowed = set(ag.hosts)
        pdfs_target = len({r["url"] for r in documents if r.get("format") == "pdf" and r.get("host") in allowed})
        last_fetched = max(
            [r.get("fetched_at", "") for r in pages_rows]
            + [r.get("fetched_at", "") for r in files_rows]
            + [r.get("fetched_at", "") for r in subpages_rows],
            default="",
        )

        agency_rows.append({
            "agency_id": aid,
            "name": ag.name,
            "tier": ag.tier,
            "stage": ag.stage,
            "base_url": ag.base_url,
            "councils": str(len(councils)),
            "meetings": str(len(meetings)),
            "documents": str(len(documents)),
            "members": str(len(members)),
            "persons": str(len(persons_rows)),
            "pages": str(len(ok_pages)),
            "pdfs": str(len(ok_pdfs)),
            "last_fetched_at": last_fetched,
            "pdfs_target": str(pdfs_target),
            "subpages": str(len(ok_subpages)),
            "texts": str(len(ok_texts)),
        })

        # 会議体ごとの集計（data/all/councils.csv 用）
        mtg_stats: dict[str, list[str]] = defaultdict(list)
        mtg_counts: dict[str, int] = defaultdict(int)
        for m in meetings:
            cid = m.get("council_id", "")
            if cid:
                mtg_counts[cid] += 1
                if m.get("date"):
                    mtg_stats[cid].append(m["date"])
        doc_counts: dict[str, int] = defaultdict(int)
        texts_by_key = {build_db.doc_key(r["url"]): r for r in texts_rows}
        # 会議ごとの代表議事録・議事要旨リンクを特定（data/all/recent_meetings.csv 用）
        best_minutes: dict[str, tuple[int, int, str, str, str]] = {}
        for d in documents:
            cid = d.get("council_id", "")
            if cid:
                doc_counts[cid] += 1
            mid = d.get("meeting_id", "")
            dt = d.get("doc_type", "")
            if mid and dt in _MINUTES_PRIORITY:
                url = d.get("url", "")
                dk = d.get("doc_key") or build_db.doc_key(url)
                t = texts_by_key.get(dk, {})
                txt_path = d.get("text") or t.get("text", "")
                txt_rel = t.get("release_url", "")
                has_txt = 0 if (txt_rel or txt_path) else 1
                cand = (_MINUTES_PRIORITY[dt], has_txt, url, txt_path, txt_rel)
                prev = best_minutes.get(mid)
                if prev is None or cand[:2] < prev[:2]:
                    best_minutes[mid] = cand

        overviews = _pick_overview(profiles)
        councils_name: dict[str, str] = {}
        for c in councils:
            cid = c.get("council_id", "")
            cname = c.get("name", "")
            councils_name[cid] = cname
            link = (c.get("link") or "").strip()
            full_url = link if link.startswith(("http://", "https://")) else (f"{ag.base_url}{link}" if link else "")
            dates = mtg_stats.get(cid, [])
            all_councils.append({
                "agency_id": aid,
                "agency_name": ag.name,
                "council_id": cid,
                "section": c.get("section", ""),
                "name": cname,
                "n_meetings": str(mtg_counts.get(cid, 0)),
                "first_date": min(dates) if dates else "",
                "last_date": max(dates) if dates else "",
                "n_documents": str(doc_counts.get(cid, 0)),
                "overview": overviews.get(cid, ""),
                "url": full_url,
            })

        for m in meetings:
            md = (m.get("date") or "").strip()
            if len(md) < 10:
                continue
            mid = m.get("meeting_id", "")
            cid = m.get("council_id", "")
            bm = best_minutes.get(mid)
            yr = md[:4] if md[:4].isdigit() else "undated"
            all_meetings_dated.append({
                "date": md,
                "agency_id": aid,
                "agency_name": ag.name,
                "council_id": cid,
                "council_name": councils_name.get(cid, ""),
                "meeting_id": mid,
                "label": m.get("label", ""),
                "agenda": " ".join((m.get("agenda") or "").split()),
                "n_documents": m.get("n_documents", "0"),
                "minutes_url": bm[2] if bm else "",
                "minutes_text_path": bm[3] if bm else "",
                "minutes_text_release_url": bm[4] if bm else "",
                "catalog_file": f"data/{aid}/catalog/{yr}.csv",
            })

        for p in persons_rows:
            pid = p["person_id"]
            if p.get("basis") == "surname_only":
                pid = f"{aid}:{pid}"
            entry = person_by_id.get(pid)
            if entry is None:
                entry = {
                    "person_id": pid,
                    "name": p["name"],
                    "agencies": [],
                    "councils": [],
                    "roles": [],
                    "affiliations": [],
                    "n_meetings": 0,
                }
                person_by_id[pid] = entry
            if " " in p["name"] and " " not in entry["name"]:
                entry["name"] = p["name"]
            if aid not in entry["agencies"]:
                entry["agencies"].append(aid)
            for c in p.get("councils", "").replace(",", " ").split():
                tagged = f"{aid}:{c}"
                if tagged not in entry["councils"]:
                    entry["councils"].append(tagged)
            for r in (x.strip() for x in p.get("roles", "").split("/") if x.strip()):
                if r not in entry["roles"]:
                    entry["roles"].append(r)
            for t in (x.strip() for x in p.get("affiliations", "").split("|") if x.strip()):
                if t not in entry["affiliations"]:
                    entry["affiliations"].append(t)
            entry["n_meetings"] += int(p.get("n_meetings") or "0")

        for ev in events_rows:
            all_events.append({
                "detected_at": ev.get("detected_at", ""),
                "agency_id": aid,
                "event_type": ev.get("event_type", ""),
                "council_id": ev.get("council_id", ""),
                "meeting_id": ev.get("meeting_id", ""),
                "target_key": ev.get("target_key", ""),
                "before": ev.get("before", ""),
                "after": ev.get("after", ""),
                "source": ev.get("source", ""),
            })

    person_cross_rows: list[dict[str, str]] = []
    for entry in sorted(
        person_by_id.values(),
        key=lambda e: (-len(e["agencies"]), -len(e["councils"]), e["person_id"]),
    ):
        person_cross_rows.append({
            "person_id": entry["person_id"],
            "name": entry["name"],
            "agency_count": str(len(entry["agencies"])),
            "agencies": ", ".join(entry["agencies"]),
            "council_count": str(len(entry["councils"])),
            "councils": ", ".join(entry["councils"]),
            "roles": " / ".join(entry["roles"]),
            "affiliations": " | ".join(entry["affiliations"]),
            "n_meetings": str(entry["n_meetings"]),
        })

    all_councils.sort(key=lambda r: (build_index._desc_date_key(r["last_date"]), r["agency_id"], r["council_id"]))

    # 直近 recent_meeting_days 日以内の会議だけを recent_meetings.csv に収録（最新開催日を基準に算出）
    recent_meetings: list[dict[str, str]] = []
    if all_meetings_dated:
        today_iso = date.today().isoformat()
        valid_dates = [r["date"] for r in all_meetings_dated if r["date"] <= today_iso]
        anchor_str = max(valid_dates) if valid_dates else max(r["date"] for r in all_meetings_dated)
        try:
            anchor = date.fromisoformat(anchor_str[:10])
            cutoff = (anchor - timedelta(days=recent_meeting_days)).isoformat()
        except ValueError:
            cutoff = ""
        recent_meetings = [r for r in all_meetings_dated if not cutoff or r["date"] >= cutoff]
        recent_meetings.sort(
            key=lambda r: (build_index._desc_date_key(r["date"]), r["agency_id"], r["council_id"], r["meeting_id"])
        )

    all_events.sort(key=lambda r: (r["detected_at"], r["agency_id"], r["council_id"]), reverse=True)
    if max_events > 0:
        all_events = all_events[:max_events]

    if write:
        out_dir = repo / "data" / "all"
        out_dir.mkdir(parents=True, exist_ok=True)
        build_db.write_csv(out_dir / "agencies.csv", AGENCY_SUMMARY_FIELDS, agency_rows)
        build_db.write_csv(out_dir / "councils.csv", COUNCIL_ALL_FIELDS, all_councils)
        build_db.write_csv(out_dir / "recent_meetings.csv", RECENT_MEETING_FIELDS, recent_meetings)
        build_db.write_csv(out_dir / "persons_cross.csv", PERSON_CROSS_FIELDS, person_cross_rows)
        build_db.write_csv(out_dir / "recent_events.csv", RECENT_EVENT_FIELDS, all_events)
        build_index.build_all_index(repo=repo, rebuild_catalogs=False, write=True)

    return agency_rows, person_cross_rows, all_events


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="ファイルを書き出さず件数だけ表示する")
    ap.add_argument("--max-events", type=int, default=1000, help="recent_events.csv に残す上限件数")
    args = ap.parse_args()

    ag_rows, p_rows, ev_rows = build_cross_tables(max_events=args.max_events, write=not args.dry_run)
    multi_ag_persons = sum(1 for r in p_rows if int(r["agency_count"]) >= 2)
    active_agencies = sum(1 for r in ag_rows if int(r["councils"]) > 0)
    tag = "（dry-run）" if args.dry_run else ""
    print(
        f"横断集計{tag}: 収録省庁 {active_agencies}/{len(ag_rows)} / "
        f"総人物 {len(p_rows)} 人（うち複数省庁兼任 {multi_ag_persons} 人） / "
        f"直近イベント {len(ev_rows)} 件"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
