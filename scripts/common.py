"""Shared configuration, logging, path and URL helpers for the KB link checker."""
from __future__ import annotations

import hashlib
import html
import json
import logging
import logging.handlers
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "config.json"
RESULTS_DIR = REPO_ROOT / "results"
SCREENSHOT_DIR = RESULTS_DIR / "screenshots"
PARTIAL_DIR = RESULTS_DIR / "partial"
HISTORY_DIR = RESULTS_DIR / "history"
LATEST_PATH = RESULTS_DIR / "latest.json"
LAST_SHA_PATH = RESULTS_DIR / "last_scanned_sha.txt"
LOG_PATH = RESULTS_DIR / "run.log"
DEFAULT_EXTRACTION = REPO_ROOT / "work" / "extraction.json"

STATUSES: tuple[str, ...] = ("Accessible", "Inaccessible", "Not found", "Error", "Redirect")

# Characters that terminate a URL match: whitespace ) ] " ' < > plus backtick.
_URL_BODY = r"[^\s)\]\"'<>`]*"

log = logging.getLogger("common")


class ConfigError(RuntimeError):
    """config.json is missing, malformed, or violates a hard constraint."""


_NUM = (int, float)
_SCHEMA: dict[str, Any] = {
    "target_repo": str,
    "link_prefix": str,
    "scan.text_extensions": list,
    "scan.skip_dirs": list,
    "scan.max_file_bytes": int,
    "normalize.trailing_punctuation": str,
    "normalize.keep_params": list,
    "normalize.lowercase_value_params": list,
    "normalize.uppercase_value_params": list,
    "locale.folders": list,
    "locale.code_pattern": str,
    "selectors.article_body": list,
    "selectors.article_body_verified": bool,
    "selectors.article_body_min_chars": int,
    "selectors.unauth_container": str,
    "selectors.partial_gate_container": str,
    "texts.login_wall": str,
    "texts.partial_gate": str,
    "texts.not_found": list,
    "timing.total_wait_seconds": _NUM,
    "timing.poll_interval_ms": _NUM,
    "timing.networkidle_cap_ms": _NUM,
    "timing.unauth_grace_seconds": _NUM,
    "timing.delay_min_seconds": _NUM,
    "timing.delay_max_seconds": _NUM,
    "timing.concurrency": int,
    "timing.max_retries": int,
    "timing.backoff_base_seconds": _NUM,
    "timing.rate_limit_cooldown_seconds": _NUM,
    "timing.abort_after_consecutive_errors": int,
    "browser.viewport_width": int,
    "browser.viewport_height": int,
    "browser.locale": str,
    "browser.user_agent_suffix": str,
    "browser.block_resource_types": list,
    "redirect.allowed_host": str,
    "redirect.allowed_paths": list,
    "redirect.compare_params": list,
    "redirect.missing_param_counts_as_change": bool,
}

_NON_EMPTY_LISTS = (
    "scan.text_extensions",
    "normalize.keep_params",
    "selectors.article_body",
    "texts.not_found",
    "redirect.allowed_paths",
    "redirect.compare_params",
)


def _lookup(cfg: dict[str, Any], dotted: str) -> Any:
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            raise ConfigError(f"config.json is missing required key '{dotted}'")
        node = node[part]
    return node


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load and validate config.json. Raises ConfigError on any problem."""
    if not path.is_file():
        raise ConfigError(f"Config file not found: {path}")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON (line {exc.lineno}: {exc.msg})") from exc

    for key, expected in _SCHEMA.items():
        value = _lookup(cfg, key)
        if expected is bool:
            ok = isinstance(value, bool)
        else:
            ok = isinstance(value, expected) and not isinstance(value, bool)
        _require(ok, f"config.json key '{key}' has the wrong type ({type(value).__name__})")

    for key in _NON_EMPTY_LISTS:
        _require(len(_lookup(cfg, key)) > 0, f"config.json key '{key}' must not be empty")
    for sel in cfg["selectors"]["article_body"]:
        _require(isinstance(sel, str) and sel.strip() != "", "selectors.article_body entries must be non-empty strings")

    t = cfg["timing"]
    _require(cfg["link_prefix"].startswith("https://"), "link_prefix must start with https://")
    _require(re.fullmatch(r"[\w.-]+/[\w.-]+", cfg["target_repo"]) is not None, "target_repo must be 'owner/name'")
    _require(1 <= t["concurrency"] <= 3, "timing.concurrency must be between 1 and 3 (politeness limit)")
    _require(t["delay_min_seconds"] >= 1, "timing.delay_min_seconds must be >= 1 (politeness limit)")
    _require(t["delay_max_seconds"] >= t["delay_min_seconds"], "timing.delay_max_seconds must be >= delay_min_seconds")
    _require(0 <= t["max_retries"] <= 2, "timing.max_retries must be between 0 and 2")
    _require(t["total_wait_seconds"] > 0 and t["poll_interval_ms"] > 0, "timing waits must be positive")
    _require(t["abort_after_consecutive_errors"] >= 1, "timing.abort_after_consecutive_errors must be >= 1")
    _require(cfg["texts"]["login_wall"].strip() != "", "texts.login_wall must not be empty")
    try:
        re.compile(cfg["locale"]["code_pattern"])
    except re.error as exc:
        raise ConfigError(f"locale.code_pattern is not a valid regex: {exc}") from exc
    return cfg


def setup_logging(level: int = logging.INFO) -> None:
    """Log to stdout and to results/run.log (rotated at 5 MB)."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%SZ")
    fmt.converter = time.gmtime  # type: ignore[assignment]
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    file_handler = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=5_000_000, backupCount=2, encoding="utf-8")
    file_handler.setFormatter(fmt)
    root.addHandler(stream)
    root.addHandler(file_handler)


def compile_link_regex(prefix: str) -> re.Pattern[str]:
    return re.compile(re.escape(prefix) + _URL_BODY)


def normalize_url(raw: str, cfg: dict[str, Any]) -> tuple[str, list[str]]:
    """Return (normalized_url, dropped_param_names).

    Decodes HTML entities, trims trailing punctuation, keeps only the allow-listed
    query parameters, normalizes their case, de-duplicates and sorts them, and
    drops the fragment.
    """
    n = cfg["normalize"]
    url = html.unescape(raw.strip()).rstrip(n["trailing_punctuation"])
    parts = urlsplit(url)
    keep = {k.lower() for k in n["keep_params"]}
    lower_values = {k.lower() for k in n["lowercase_value_params"]}
    upper_values = {k.lower() for k in n["uppercase_value_params"]}
    kept: set[tuple[str, str]] = set()
    dropped: list[str] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        k = key.strip().lower()
        v = value.strip()
        if k not in keep or v == "":
            dropped.append(key or "(empty)")
            continue
        if k in lower_values:
            v = v.lower()
        elif k in upper_values:
            v = v.upper()
        kept.add((k, v))
    query = urlencode(sorted(kept))
    return urlunsplit(("https", parts.netloc.lower(), parts.path or "/", query, "")), dropped


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def partial_path(sha: str) -> Path:
    return PARTIAL_DIR / f"{sha}.jsonl"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def github_output(key: str, value: str) -> None:
    """Write a step output when running in GitHub Actions."""
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")
