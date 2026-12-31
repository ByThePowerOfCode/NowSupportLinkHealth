#!/usr/bin/env python3
"""Phase 3: join extraction + verification into results/latest.json and history.

Fails (exit 1) if any unique URL in scope lacks a recorded status.
A --limit run writes latest.json only; history and last_scanned_sha.txt are untouched.

Usage:
    python scripts/build_results.py --extraction work/extraction.json
    python scripts/build_results.py --extraction work/extraction.json --limit 20
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

log = logging.getLogger("build")

RESULT_FIELDS = (
    "status", "partial_gate", "http_status", "final_url", "load_ms",
    "error_message", "detail", "checked_at", "screenshot",
)
HISTORY_INDEX = common.HISTORY_DIR / "index.json"


def load_checkpoint(path: Path) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            log.warning("Ignoring malformed line %d in %s", number, path)
            continue
        results[record["normalized_url"]] = record  # last record for a URL wins
    return results


def unique_history_path(date: str) -> Path:
    candidate = common.HISTORY_DIR / f"{date}.json"
    n = 2
    while candidate.exists():
        candidate = common.HISTORY_DIR / f"{date}-{n}.json"
        n += 1
    return candidate


def rebuild_history_index() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    common.HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    for path in sorted(common.HISTORY_DIR.glob("*.json")):
        if path.name == HISTORY_INDEX.name:
            continue
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))["meta"]
        except (json.JSONDecodeError, KeyError) as exc:
            log.warning("Skipping unreadable history file %s: %s", path.name, exc)
            continue
        entries.append({
            "file": path.name,
            "scan_date": meta["scan_date"],
            "commit_sha": meta["commit_sha"],
            "total_unique_links": meta["total_unique_links"],
            "total_occurrences": meta["total_occurrences"],
            "counts": meta["counts"],
            "partial_gate_count": meta["partial_gate_count"],
        })
    entries.sort(key=lambda e: e["scan_date"])
    common.atomic_write_json(HISTORY_INDEX, entries)
    return entries


def prune_screenshots(referenced: set[str]) -> None:
    if not common.SCREENSHOT_DIR.is_dir():
        return
    removed = 0
    for png in common.SCREENSHOT_DIR.glob("*.png"):
        if png.relative_to(common.REPO_ROOT).as_posix() not in referenced:
            png.unlink()
            removed += 1
    if removed:
        log.info("Removed %d screenshots no longer referenced", removed)


def build(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    extraction = json.loads(args.extraction.read_text(encoding="utf-8"))
    emeta = extraction["meta"]
    sha = emeta["commit_sha"]
    urls: list[str] = extraction["unique_urls"]
    if args.limit:
        urls = urls[: args.limit]
    scope = set(urls)

    checkpoint_path = args.partial or common.partial_path(sha)
    if not checkpoint_path.is_file():
        log.error("Verification checkpoint not found: %s", checkpoint_path)
        return 1
    results = load_checkpoint(checkpoint_path)

    missing = [u for u in urls if u not in results]
    if missing:
        log.error("%d of %d unique URLs have no recorded status. First few:", len(missing), len(urls))
        for url in missing[:20]:
            log.error("  missing: %s", url)
        return 1
    invalid = [u for u in urls if results[u].get("status") not in common.STATUSES]
    if invalid:
        log.error("%d URLs have an invalid status, e.g. %s", len(invalid), invalid[0])
        return 1

    occurrences = [o for o in extraction["occurrences"] if o["normalized_url"] in scope]
    pages: dict[str, set[str]] = defaultdict(set)
    for occ in occurrences:
        pages[occ["normalized_url"]].add(occ["source_file"])

    joined = []
    for occ in occurrences:
        res = results[occ["normalized_url"]]
        row = dict(occ)
        row.update({field: res.get(field) for field in RESULT_FIELDS})
        row["source_page_count"] = len(pages[occ["normalized_url"]])
        joined.append(row)

    counts = {s: 0 for s in common.STATUSES}
    for url in urls:
        counts[results[url]["status"]] += 1
    occurrence_counts = {s: 0 for s in common.STATUSES}
    for row in joined:
        occurrence_counts[row["status"]] += 1
    checked = sorted(results[u]["checked_at"] for u in urls)

    scan_date = common.utc_now_iso()
    meta = {
        "schema_version": 1,
        "target_repo": emeta["target_repo"],
        "default_branch": emeta["default_branch"],
        "commit_sha": sha,
        "commit_url": emeta["commit_url"],
        "commit_date": emeta["commit_date"],
        "scan_date": scan_date,
        "verification_started": checked[0] if checked else None,
        "verification_finished": checked[-1] if checked else None,
        "link_prefix": emeta["link_prefix"],
        "total_occurrences": len(joined),
        "total_unique_links": len(urls),
        "counts": counts,
        "occurrence_counts": occurrence_counts,
        "partial_gate_count": sum(1 for u in urls if results[u].get("partial_gate")),
        "limited": args.limit or None,
        "selector_verified": cfg["selectors"]["article_body_verified"],
    }
    latest = {"meta": meta, "occurrences": joined}
    common.atomic_write_json(common.LATEST_PATH, latest)
    log.info("Wrote %s: %d unique links, %d occurrences, counts %s",
             common.LATEST_PATH.relative_to(common.REPO_ROOT), len(urls), len(joined), counts)

    if args.limit:
        rebuild_history_index()
        log.warning("Limited run (--limit %d): history and last_scanned_sha.txt were not updated.", args.limit)
        return 0

    history_path = unique_history_path(scan_date[:10])
    common.atomic_write_json(history_path, latest)
    entries = rebuild_history_index()
    common.LAST_SHA_PATH.write_text(sha + "\n", encoding="utf-8")
    checkpoint_path.unlink()
    prune_screenshots({r["screenshot"] for u in urls if (r := results[u]).get("screenshot")})
    log.info("Wrote %s (%d runs in history) and updated last_scanned_sha.txt to %s",
             history_path.name, len(entries), sha[:12])
    return 0


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--extraction", type=Path, default=common.DEFAULT_EXTRACTION)
    parser.add_argument("--partial", type=Path, help="Checkpoint path (default results/partial/<sha>.jsonl)")
    parser.add_argument("--limit", type=int, default=0, help="Match the --limit used for verify_links.py (0 = all)")
    args = parser.parse_args(argv)
    if args.limit < 0:
        parser.error("--limit must be >= 0")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    common.setup_logging()
    try:
        cfg = common.load_config()
    except common.ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return 2
    if not args.extraction.is_file():
        log.error("Extraction file not found: %s", args.extraction)
        return 2
    return build(args, cfg)


if __name__ == "__main__":
    sys.exit(main())
