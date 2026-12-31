#!/usr/bin/env python3
"""Phase 1: shallow-clone ServiceNowDocs on its default branch and extract KB links.

Usage:
    python scripts/extract_links.py --out work/extraction.json
    python scripts/extract_links.py --local-repo /path/to/ServiceNowDocs   # skip the clone
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

log = logging.getLogger("extract")

# Matches the text just before a URL that sits inside a markdown link: "[anchor](" or "[anchor](<".
MD_LINK_PREFIX = re.compile(r"\[((?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]\(\s*<?\s*$")
BINARY_SNIFF_BYTES = 8192

# Markdown backslash escapes: \_  \*  \(  \)  \[  \]  etc.
MD_ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|~<>&])")

def unescape_markdown(url: str) -> str:
    """Turn Markdown-escaped characters back into literals, e.g. kb\\_article\\_view -> kb_article_view."""
    return MD_ESCAPE_RE.sub(r"\1", url)

def github_api(path: str) -> dict[str, Any]:
    url = f"https://api.github.com/{path.lstrip('/')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "servicenowdocs-kb-link-check",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        body = exc.read()[:300].decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API {url} returned HTTP {exc.code}: {body}") from exc


def resolve_default_branch(repo: str) -> str:
    branch = github_api(f"repos/{repo}").get("default_branch")
    if not branch:
        raise RuntimeError(f"GitHub API did not return a default_branch for {repo}")
    return str(branch)


def run_git(args: list[str], cwd: Path | None = None) -> str:
    try:
        completed = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"git {' '.join(args)} failed: {exc.stderr.strip()}") from exc
    return completed.stdout.strip()


def shallow_clone(repo: str, branch: str, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    log.info("Cloning %s (branch %s, depth 1) into %s", repo, branch, dest)
    run_git([
        "clone", "--depth", "1", "--single-branch", "--no-tags",
        "--branch", branch, f"https://github.com/{repo}.git", str(dest),
    ])


def iter_candidate_files(root: Path, cfg: dict[str, Any], stats: Counter[str]) -> Iterator[Path]:
    extensions = {e.lower() for e in cfg["scan"]["text_extensions"]}
    skip_dirs = set(cfg["scan"]["skip_dirs"])
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix.lower() not in extensions:
                stats["skipped_extension"] += 1
                continue
            if path.is_symlink():
                stats["skipped_symlink"] += 1
                continue
            yield path


def read_text(path: Path, rel: str, cfg: dict[str, Any], stats: Counter[str]) -> str | None:
    size = path.stat().st_size
    if size > cfg["scan"]["max_file_bytes"]:
        stats["skipped_too_large"] += 1
        log.warning("Skipping %s: %d bytes exceeds scan.max_file_bytes", rel, size)
        return None
    data = path.read_bytes()
    if b"\x00" in data[:BINARY_SNIFF_BYTES]:
        stats["skipped_binary"] += 1
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        stats["decoded_with_replacement"] += 1
        log.warning("%s is not valid UTF-8; decoding with replacement characters", rel)
        return data.decode("utf-8", errors="replace")


def locale_hint(rel: Path, cfg: dict[str, Any]) -> str:
    folders = {f.lower() for f in cfg["locale"]["folders"]}
    pattern = re.compile(cfg["locale"]["code_pattern"])
    for part in rel.parts[:-1]:
        lowered = part.lower()
        if lowered in folders or pattern.fullmatch(lowered):
            return lowered
    return "default"


def markdown_link_text(line: str, start: int) -> str:
    match = MD_LINK_PREFIX.search(line[:start])
    return match.group(1).strip() if match else ""


def github_blob_url(repo: str, sha: str, rel_posix: str, line: int) -> str:
    return f"https://github.com/{repo}/blob/{sha}/{quote(rel_posix)}#L{line}"


def extract(root: Path, repo: str, sha: str, cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], Counter[str]]:
    prefix = cfg["link_prefix"]
    pattern = common.compile_link_regex(prefix)
    stats: Counter[str] = Counter()
    dropped_params: Counter[str] = Counter()
    occurrences: list[dict[str, Any]] = []

    for path in iter_candidate_files(root, cfg, stats):
        rel = path.relative_to(root)
        rel_posix = rel.as_posix()
        text = read_text(path, rel_posix, cfg, stats)
        if text is None:
            continue
        stats["files_scanned"] += 1
        if prefix not in text:
            continue
        stats["files_with_links"] += 1
        hint = locale_hint(rel, cfg)
        for line_number, line in enumerate(text.split("\n"), start=1):
            if prefix not in line:
                continue
            for match in pattern.finditer(line):
                raw = match.group(0)
                normalized, dropped = common.normalize_url(unescape_markdown(raw), cfg)  # CHANGED
                dropped_params.update(dropped)
                if "?" not in normalized:
                    log.warning("%s:%d link has no article identifier after normalization: %s", rel_posix, line_number, raw)
                occurrences.append({
                    "source_file": rel_posix,
                    "source_url": github_blob_url(repo, sha, rel_posix, line_number),
                    "line_number": line_number,
                    "column": match.start() + 1,
                    "link_url": raw,
                    "normalized_url": normalized,
                    "link_text": markdown_link_text(line, match.start()),
                    "locale_hint": hint,
                })

    if dropped_params:
        log.info("Query parameters dropped during normalization: %s", dict(dropped_params.most_common(20)))
    return occurrences, stats


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=common.DEFAULT_EXTRACTION, help="Output JSON path")
    parser.add_argument("--workdir", type=Path, default=common.REPO_ROOT / "work" / "upstream", help="Clone destination")
    parser.add_argument("--local-repo", type=Path, help="Scan an existing local clone instead of cloning")
    parser.add_argument("--keep-clone", action="store_true", help="Do not delete the clone afterwards")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    common.setup_logging()
    try:
        cfg = common.load_config()
    except common.ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return 2

    repo = cfg["target_repo"]
    cloned = False
    try:
        if args.local_repo:
            root = args.local_repo.resolve()
            if not (root / ".git").exists():
                log.error("--local-repo %s is not a git checkout", root)
                return 2
            branch = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=root)
        else:
            branch = resolve_default_branch(repo)
            log.info("Default branch of %s is '%s'", repo, branch)
            root = args.workdir.resolve()
            shallow_clone(repo, branch, root)
            cloned = True

        sha = run_git(["rev-parse", "HEAD"], cwd=root)
        commit_date = run_git(["log", "-1", "--format=%cI"], cwd=root)
        log.info("Scanning commit %s (%s)", sha, commit_date)

        occurrences, stats = extract(root, repo, sha, cfg)
        occurrences.sort(key=lambda o: (o["source_file"], o["line_number"], o["column"]))
        unique_urls = sorted({o["normalized_url"] for o in occurrences})

        if not occurrences:
            log.error("No links starting with %s were found. Check link_prefix and scan.text_extensions.", cfg["link_prefix"])
            return 1

        result = {
            "meta": {
                "target_repo": repo,
                "default_branch": branch,
                "commit_sha": sha,
                "commit_date": commit_date,
                "commit_url": f"https://github.com/{repo}/commit/{sha}",
                "extracted_at": common.utc_now_iso(),
                "link_prefix": cfg["link_prefix"],
                "files_scanned": stats["files_scanned"],
                "files_with_links": stats["files_with_links"],
                "files_skipped": {k: v for k, v in stats.items() if k.startswith("skipped_") or k.startswith("decoded_")},
                "total_occurrences": len(occurrences),
                "total_unique_links": len(unique_urls),
            },
            "unique_urls": unique_urls,
            "occurrences": occurrences,
        }
        common.atomic_write_json(args.out, result)
        log.info("Wrote %s: %d occurrences, %d unique links, %d files scanned",
                 args.out, len(occurrences), len(unique_urls), stats["files_scanned"])
        common.github_output("sha", sha)
        common.github_output("unique_links", str(len(unique_urls)))
        return 0
    except RuntimeError as exc:
        log.error("%s", exc)
        return 1
    finally:
        if cloned and not args.keep_clone:
            shutil.rmtree(args.workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
