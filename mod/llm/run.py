#!/usr/bin/env python3
"""Phase 3（Gemini）処理の統合 CLI。

使い方:
    # 日次の新規・変更分のみ処理（既定: --max-llm-calls 20）
    python3 -m mod.llm.run --task all --events-since 2026-11-21T00:00:00+00:00

    # 既存 421 件のさかのぼり要約・補完（明示的に --backfill を指定）
    python3 -m mod.llm.run --task all --backfill --max-llm-calls 100

    # 1 会議体だけ少数テスト（docs/update_plan.md Phase 3 手順 4）
    python3 -m mod.llm.run --task all --council rinri --backfill --max-llm-calls 5

    # 30 件の精度評価
    python3 -m mod.llm.run --task evaluate --out checks/llm_eval_30.md
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build_db  # noqa: E402
import build_index  # noqa: E402
import cross_agency  # noqa: E402
import events  # noqa: E402
import update  # noqa: E402

from .client import GeminiClient, LLMError
from .config import DATA, DEFAULT_MAX_CALLS, DEFAULT_MODEL, LLM_EXTRACTIONS_CSV, REPO, SUMMARIES_CSV
from .evaluate import evaluate, format_report
from .tasks import (
    CallBudget,
    extract_missing_attendance,
    ocr_image_pdfs,
    review_changes,
    summarize_documents,
)


def _recent_events(events_csv: Path, since_iso: str) -> list[dict[str, str]]:
    if not events_csv.exists():
        return []
    with events_csv.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    if not since_iso:
        return []
    return [r for r in rows if r.get("detected_at", "") >= since_iso]


def _urls_from_events(ev_rows: list[dict[str, str]], documents_csv: Path) -> set[str]:
    if not ev_rows or not documents_csv.exists():
        return set()
    target_dks = {
        e["target_key"] for e in ev_rows
        if e.get("event_type") in ("document_added", "document_replaced")
    }
    if not target_dks:
        return set()
    urls: set[str] = set()
    with documents_csv.open(encoding="utf-8", newline="") as f:
        for d in csv.DictReader(f):
            dk = d.get("doc_key") or build_db.doc_key(d["url"])
            if dk in target_dks:
                urls.add(d["url"])
    return urls


def resolve_agency_ids(spec: str, *, repo: Path = REPO) -> list[str]:
    """--agency 指定（単一・カンマ区切り・all）を処理対象の省庁 ID リストに展開する。"""
    import agencies

    raw = (spec or "mod").strip()
    if raw == "all":
        cfg_path = repo / "agencies.json" if (repo / "agencies.json").exists() else agencies.AGENCIES_JSON
        return [
            aid for aid in agencies.load_agencies(cfg_path, repo=repo)
            if (repo / "data" / aid / "documents.csv").exists()
        ]
    return [a.strip() for a in raw.split(",") if a.strip()]


def run_for_agencies(client: Any, agency_ids: list[str], *,
                     repo: Path = REPO, task: str = "all",
                     max_llm_calls: int = DEFAULT_MAX_CALLS,
                     council: str = "", doc_types: set[str] | None = None,
                     events_since: str = "", backfill: bool = False,
                     dry_run: bool = False, text_loader=None) -> tuple[CallBudget, list[str]]:
    """指定された 1 つ以上の省庁に対して Phase 3（Gemini）処理を実行する。"""
    import agencies

    budget = CallBudget(limit=max_llm_calls)
    multi = len(agency_ids) > 1
    review_sections: list[str] = []
    any_rebuilt = False

    cfg_path = repo / "agencies.json" if (repo / "agencies.json").exists() else agencies.AGENCIES_JSON
    for aid in agency_ids:
        if budget.remaining() <= 0:
            break
        ag = agencies.get_agency(aid, path=cfg_path, repo=repo)
        data_dir = ag.data_dir
        if not (data_dir / "documents.csv").exists():
            continue
        raw_files_dir = ag.raw_files_dir
        text_llm_dir = data_dir / "text_llm"
        extractions_csv = data_dir / "llm_extractions.csv"
        summaries_csv = data_dir / "summaries.csv"

        ev_rows = _recent_events(data_dir / "events.csv", events_since)
        if multi and not backfill and events_since and not ev_rows:
            continue
        target_urls = _urls_from_events(ev_rows, data_dir / "documents.csv") if not backfill else None

        if task in ("all", "ocr"):
            st = ocr_image_pdfs(
                client, budget, repo=repo, data_dir=data_dir, raw_files_dir=raw_files_dir,
                text_llm_dir=text_llm_dir, extractions_csv=extractions_csv,
                council=council, target_urls=target_urls, backfill=backfill, dry_run=dry_run,
            )
            if not multi or st.processed or st.errors:
                print(f"[{ag.agency_id}][ocr] 処理 {st.processed} / 採用 {st.accepted} / 却下 {st.rejected} / スキップ {st.skipped}")
            for err in st.errors:
                print(f"  {err}", file=sys.stderr)

        extracted_accepted = 0
        if task in ("all", "extract"):
            st = extract_missing_attendance(
                client, budget, repo=repo, data_dir=data_dir, extractions_csv=extractions_csv,
                council=council, target_urls=target_urls,
                backfill=backfill, dry_run=dry_run, text_loader=text_loader,
            )
            extracted_accepted = st.accepted
            if not multi or st.processed or st.errors:
                print(f"[{ag.agency_id}][extract] 処理 {st.processed} / 採用 {st.accepted} / 却下 {st.rejected} / スキップ {st.skipped}")
            for err in st.errors:
                print(f"  {err}", file=sys.stderr)

        if extracted_accepted > 0 and not dry_run:
            built = build_db.build(
                ag.councils_csv, ag.pages_manifest, ag.raw_pages_dir, data_dir / "texts.csv",
                repo=repo, base_url=ag.base_url, hosts=ag.hosts, write_cache=True,
            )
            update._write_built_tables(built, data_dir)
            build_index.build_agency_index(ag, write=True)
            any_rebuilt = True
            print(f"[{ag.agency_id}][build_db] 検証済み LLM 抽出 {extracted_accepted} 件を本体表へ反映")

        if task in ("all", "summarize"):
            st = summarize_documents(
                client, budget, repo=repo, data_dir=data_dir, summaries_csv=summaries_csv,
                extractions_csv=extractions_csv, council=council, target_urls=target_urls,
                doc_types=doc_types, backfill=backfill, dry_run=dry_run, text_loader=text_loader,
            )
            if not multi or st.processed or st.errors:
                print(f"[{ag.agency_id}][summarize] 処理 {st.processed} / 採用 {st.accepted} / 却下 {st.rejected} / スキップ {st.skipped}")
            for err in st.errors:
                print(f"  {err}", file=sys.stderr)

        if task in ("all", "review") and ev_rows:
            label = f"[{ag.agency_id}] {ag.name}" if multi else ""
            memo = review_changes(
                client, budget, ev_rows, summaries_csv=summaries_csv,
                dry_run=dry_run, agency_label=label,
            )
            if memo:
                review_sections.append(memo.rstrip())

    if any_rebuilt and not dry_run:
        cross_agency.build_cross_tables(repo=repo, write=True)

    return budget, review_sections


def main() -> int:
    import agencies

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agency", default="mod", help="対象の省庁 ID（カンマ区切りまたは all 可。既定: mod）")
    ap.add_argument("--task", choices=("all", "ocr", "extract", "summarize", "review", "evaluate"),
                    default="all", help="実行するタスク")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="使用する Gemini モデル")
    ap.add_argument("--max-llm-calls", type=int, default=DEFAULT_MAX_CALLS,
                    help="1 回の実行での API 呼び出し上限（既定 20）")
    ap.add_argument("--council", default="", help="対象の会議体 ID を絞る")
    ap.add_argument("--doc-types", default="",
                    help="要約対象の資料種別（カンマ区切り。例: 議事録,議事要旨,報告書。空なら全種別）")
    ap.add_argument("--backfill", action="store_true",
                    help="既存の未処理本文も対象に含める")
    ap.add_argument("--events-since", default="",
                    help="この日時（UTC ISO）以降のイベントを対象に新規資料・検討メモを処理する")
    ap.add_argument("--review-out", type=Path, default=None,
                    help="変更検討メモ（Markdown）の出力先")
    ap.add_argument("--out", type=Path, default=REPO / "checks" / "llm_eval_30.md",
                    help="--task evaluate の出力先")
    ap.add_argument("--dry-run", action="store_true", help="API 呼び出しや書き込みを行わない")
    args = ap.parse_args()

    agency_ids = resolve_agency_ids(args.agency, repo=REPO)
    doc_types = {t.strip() for t in args.doc_types.split(",") if t.strip()} or None

    if args.task == "evaluate":
        ag = agencies.get_agency(agency_ids[0])
        if args.dry_run:
            print("evaluate（dry-run）: 実行をスキップしました")
            return 0
        try:
            client = GeminiClient(model=args.model)
        except LLMError as e:
            print(f"エラー: {e}", file=sys.stderr)
            return 1
        items = evaluate(
            client,
            n=min(30, args.max_llm_calls) if args.max_llm_calls < 30 else 30,
            repo=REPO,
            data_dir=ag.data_dir,
        )
        report = format_report(items, model=args.model, seed=20261119)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8", newline="\n")
        print(f"[{ag.agency_id}] 評価レポート出力: {args.out} ({len(items)} 会議)")
        return 0

    if args.dry_run:
        class _DryClient:
            model = args.model
        client = _DryClient()
    else:
        try:
            client = GeminiClient(model=args.model)
        except LLMError as e:
            print(f"エラー: {e}", file=sys.stderr)
            return 1

    budget, review_sections = run_for_agencies(
        client, agency_ids, repo=REPO, task=args.task,
        max_llm_calls=args.max_llm_calls, council=args.council,
        doc_types=doc_types, events_since=args.events_since,
        backfill=args.backfill, dry_run=args.dry_run,
    )

    if review_sections:
        combined = "\n\n".join(review_sections) + "\n"
        if args.review_out:
            args.review_out.parent.mkdir(parents=True, exist_ok=True)
            args.review_out.write_text(combined, encoding="utf-8", newline="\n")
            print(f"[review] 検討メモ出力: {args.review_out} ({len(review_sections)} 省庁)")
        else:
            print(combined)

    scope = args.agency if len(agency_ids) > 1 else (agency_ids[0] if agency_ids else "none")
    print(f"[{scope}] LLM 呼び出し合計: {budget.used} / {budget.limit}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
