#!/usr/bin/env python3
"""Phase 2: open each unique KB link in headless Chromium and classify it.

Results stream to a JSONL checkpoint (results/partial/<sha>.jsonl), one line per
unique URL, so an interrupted or time-boxed run can be resumed.

Usage:
    python scripts/verify_links.py --limit 20
    python scripts/verify_links.py --resume --max-minutes 320
    python scripts/verify_links.py --probe "https://support.servicenow.com/kb?sys_kb_id=...&id=kb_article_view"

Exit codes: 0 complete, 2 configuration error, 3 aborted (possible blocking),
75 time budget reached with URLs still pending (resume to continue).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

try:
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import TimeoutError as PlaywrightTimeout
    from playwright.async_api import async_playwright

    PLAYWRIGHT_IMPORT_ERROR: str | None = None
except ImportError as _exc:  # classify() stays importable without Playwright
    PLAYWRIGHT_IMPORT_ERROR = str(_exc)
    PlaywrightError = PlaywrightTimeout = Exception  # type: ignore[assignment,misc]

log = logging.getLogger("verify")

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_ABORTED = 3
EXIT_INCOMPLETE = 75

# Evaluated in the page on every poll. Returns a small state object; text matching
# happens in the page so the full body text never crosses the bridge.
PROBE_JS = r"""
(cfg) => {
  const isVisible = (el) => {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const visibleAll = (sel) => Array.from(document.querySelectorAll(sel)).filter(isVisible);
  const out = {
    selectorError: null, bodyVisible: false, bodySelector: null, unauthContainer: false,
    partialContainer: false, loginWall: false, notFoundText: null, title: document.title || ''
  };
  let bodyEl = null;
  for (const sel of cfg.bodySelectors) {
    let found;
    try { found = visibleAll(sel); } catch (e) { out.selectorError = sel + ': ' + e.message; return out; }
    const hit = found.find((el) => (el.innerText || '').trim().length >= cfg.minBodyChars);
    if (hit) { bodyEl = hit; out.bodyVisible = true; out.bodySelector = sel; break; }
  }
  for (const sel of [cfg.unauthSelector, cfg.partialSelector]) {
    try { document.querySelector(sel); } catch (e) { out.selectorError = sel + ': ' + e.message; return out; }
  }
  out.unauthContainer = visibleAll(cfg.unauthSelector).length > 0;
  const needle = (cfg.partialText || '').toLowerCase();
  out.partialContainer = visibleAll(cfg.partialSelector)
    .some((el) => !needle || (el.innerText || '').toLowerCase().includes(needle));
  const fullText = document.body ? (document.body.innerText || '') : '';
  const fullLower = fullText.toLowerCase();
  out.loginWall = fullLower.includes(cfg.loginWallText.toLowerCase());
  // Not-found phrases are matched outside the article body so articles that
  // merely mention "not found" are not misclassified.
  let chrome = fullText;
  if (bodyEl && bodyEl.innerText) chrome = fullText.split(bodyEl.innerText).join(' ');
  const chromeLower = chrome.toLowerCase();
  out.notFoundText = cfg.notFoundTexts.find((t) => chromeLower.includes(t.toLowerCase())) || null;
  return out;
}
"""

# Used by --probe to suggest article-body selectors.
CANDIDATES_JS = r"""
() => {
  const isVisible = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const describe = (el) => {
    let s = el.tagName.toLowerCase();
    if (el.id) s += '#' + el.id;
    const cls = (typeof el.className === 'string' ? el.className : '').trim().split(/\s+/).filter(Boolean);
    if (cls.length) s += '.' + cls.slice(0, 3).join('.');
    return s;
  };
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    const key = (el.id || '') + ' ' + (typeof el.className === 'string' ? el.className : '');
    if (!/article|kb|content/i.test(key) || !isVisible(el)) continue;
    const text = (el.innerText || '').trim();
    if (text.length < 200) continue;
    out.push({ selector: describe(el), text_length: text.length, sample: text.slice(0, 120).replace(/\s+/g, ' ') });
  }
  out.sort((a, b) => a.text_length - b.text_length);
  return out.slice(0, 25);
}
"""


@dataclass
class Observation:
    requested_url: str
    http_status: int | None = None
    final_url: str = ""
    load_ms: int = 0
    nav_error: str | None = None
    timed_out: bool = False
    signal: str | None = None
    body_visible: bool = False
    body_selector: str | None = None
    login_wall: bool = False
    unauth_container: bool = False
    partial_container: bool = False
    not_found_text: str | None = None
    retry_after: float | None = None
    title: str = ""


@dataclass
class Verdict:
    status: str
    partial_gate: bool = False
    error_message: str | None = None
    detail: str | None = None


def redirect_reason(requested: str, final: str, cfg: dict[str, Any]) -> str | None:
    """Return why the final URL counts as a redirect, or None."""
    if not final:
        return None
    r = cfg["redirect"]
    fin = urlsplit(final)
    if fin.netloc.lower() != r["allowed_host"].lower() or fin.path not in r["allowed_paths"]:
        return f"Final URL is outside {r['allowed_host']}/kb"
    req_q = parse_qs(urlsplit(requested).query)
    fin_q = {k.lower(): v for k, v in parse_qs(fin.query).items()}
    for param in r["compare_params"]:
        wanted = req_q.get(param)
        if not wanted:
            continue
        got = fin_q.get(param.lower())
        if not got:
            if r["missing_param_counts_as_change"]:
                return f"'{param}' missing from final URL"
            continue
        if got[0].strip().lower() != wanted[0].strip().lower():
            return f"'{param}' changed from {wanted[0]} to {got[0]}"
    return None


def classify(obs: Observation, cfg: dict[str, Any]) -> Verdict:
    """Apply the classification rules in the required order."""
    # 1. Not found
    if obs.http_status == 404:
        return Verdict("Not found", detail="HTTP 404")
    if obs.not_found_text:
        return Verdict("Not found", detail=f"Page shows '{obs.not_found_text}'")
    # 2. Error
    if obs.nav_error:
        return Verdict("Error", error_message=obs.nav_error)
    if obs.http_status is not None and (obs.http_status >= 500 or obs.http_status == 429):
        return Verdict("Error", error_message=f"HTTP {obs.http_status}")
    if obs.timed_out:
        wait = cfg["timing"]["total_wait_seconds"]
        return Verdict("Error", error_message=f"No article body, login wall, or not-found message within {wait}s")
    # 3. Redirect
    reason = redirect_reason(obs.requested_url, obs.final_url, cfg)
    if reason:
        return Verdict("Redirect", detail=reason)
    # 4. Inaccessible
    if obs.login_wall:
        return Verdict("Inaccessible", detail="Login-wall text visible")
    if obs.unauth_container and not obs.body_visible:
        return Verdict("Inaccessible", detail="Sign-in container visible and no article body")
    # 5. Accessible
    if obs.body_visible:
        detail = f"Article body matched '{obs.body_selector}'"
        if obs.partial_container:
            detail += "; restricted sections behind sign-in"
        return Verdict("Accessible", partial_gate=obs.partial_container, detail=detail)
    return Verdict("Error", error_message="Unclassifiable page state (no body, login wall, or not-found signal)")


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0][:300] if text.strip() else "unknown error"


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _probe_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    s, t = cfg["selectors"], cfg["texts"]
    return {
        "bodySelectors": s["article_body"],
        "minBodyChars": s["article_body_min_chars"],
        "unauthSelector": s["unauth_container"],
        "partialSelector": s["partial_gate_container"],
        "partialText": t["partial_gate"],
        "loginWallText": t["login_wall"],
        "notFoundTexts": t["not_found"],
    }


async def _probe(page: Any, probe_cfg: dict[str, Any]) -> dict[str, Any] | None:
    try:
        state = await page.evaluate(PROBE_JS, probe_cfg)
    except PlaywrightError as exc:
        # Typically "execution context was destroyed" during a client-side navigation.
        log.debug("Probe failed, retrying on next poll: %s", _first_line(str(exc)))
        return None
    if state.get("selectorError"):
        raise common.ConfigError(f"Invalid CSS selector in config.json: {state['selectorError']}")
    return state


def _apply(obs: Observation, state: dict[str, Any]) -> None:
    obs.body_visible = bool(state["bodyVisible"])
    obs.body_selector = state["bodySelector"]
    obs.login_wall = bool(state["loginWall"])
    obs.unauth_container = bool(state["unauthContainer"])
    obs.partial_container = bool(state["partialContainer"])
    obs.not_found_text = state["notFoundText"]
    obs.title = state.get("title") or ""


async def _wait_for_signal(page: Any, obs: Observation, cfg: dict[str, Any], deadline: float) -> None:
    t = cfg["timing"]
    poll = t["poll_interval_ms"] / 1000
    probe_cfg = _probe_cfg(cfg)
    unauth_since: float | None = None
    while True:
        if obs.http_status == 404:
            obs.signal = "not_found"
            return
        state = await _probe(page, probe_cfg)
        if state is not None:
            _apply(obs, state)
            if obs.not_found_text:
                obs.signal = "not_found"
                break
            if obs.body_visible:
                obs.signal = "body"
                break
            if obs.login_wall:
                obs.signal = "login_wall"
                break
            if obs.unauth_container:
                unauth_since = unauth_since or time.monotonic()
                if time.monotonic() - unauth_since >= t["unauth_grace_seconds"]:
                    obs.signal = "unauth_container"
                    break
            else:
                unauth_since = None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            obs.timed_out = True
            return
        await asyncio.sleep(min(poll, remaining))

    if obs.signal == "body":
        try:
            await page.wait_for_load_state("networkidle", timeout=t["networkidle_cap_ms"])
        except PlaywrightError:
            pass  # cap reached; continue with whatever has rendered
        state = await _probe(page, probe_cfg)
        if state is not None:
            _apply(obs, state)


async def observe(page: Any, url: str, cfg: dict[str, Any]) -> Observation:
    total = float(cfg["timing"]["total_wait_seconds"])
    obs = Observation(requested_url=url)
    started = time.monotonic()
    deadline = started + total
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=total * 1000)
        if response is not None:
            obs.http_status = response.status
            obs.retry_after = _retry_after(response.headers.get("retry-after"))
    except PlaywrightTimeout:
        obs.nav_error = f"Navigation timeout after {total:.0f}s waiting for domcontentloaded"
    except PlaywrightError as exc:
        obs.nav_error = "Navigation failed: " + _first_line(str(exc))

    transient_http = obs.http_status is not None and (obs.http_status >= 500 or obs.http_status == 429)
    if obs.nav_error is None and not transient_http:
        await _wait_for_signal(page, obs, cfg, deadline)

    obs.final_url = "" if page.url in ("", "about:blank") else page.url
    obs.load_ms = int((time.monotonic() - started) * 1000)
    return obs


class Coordinator:
    """Shared politeness state: global rate-limit cooldown and an error circuit breaker."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cooldown_until = 0.0
        self.consecutive_errors = 0
        self.threshold = cfg["timing"]["abort_after_consecutive_errors"]
        self.abort = asyncio.Event()

    async def wait_cooldown(self) -> None:
        while (remaining := self.cooldown_until - time.monotonic()) > 0:
            await asyncio.sleep(min(remaining, 5))

    def rate_limited(self, seconds: float) -> None:
        self.cooldown_until = max(self.cooldown_until, time.monotonic() + seconds)
        log.warning("HTTP 429 received; pausing all workers for %.0fs", seconds)

    def record(self, status: str) -> None:
        if status == "Error":
            self.consecutive_errors += 1
            if self.consecutive_errors >= self.threshold and not self.abort.is_set():
                log.error("%d consecutive errors; aborting (the site may be blocking or down)", self.consecutive_errors)
                self.abort.set()
        else:
            self.consecutive_errors = 0


def make_record(url: str, obs: Observation, verdict: Verdict, attempts: int, screenshot: str | None) -> dict[str, Any]:
    return {
        "normalized_url": url,
        "status": verdict.status,
        "partial_gate": verdict.partial_gate,
        "http_status": obs.http_status,
        "final_url": obs.final_url,
        "load_ms": obs.load_ms,
        "error_message": verdict.error_message,
        "detail": verdict.detail,
        "checked_at": common.utc_now_iso(),
        "screenshot": screenshot,
        "attempts": attempts,
    }


async def _install_blocking(context: Any, resource_types: list[str]) -> None:
    if not resource_types:
        return
    blocked = set(resource_types)

    async def handler(route: Any) -> None:
        if route.request.resource_type in blocked:
            await route.abort()
        else:
            await route.continue_()

    await context.route("**/*", handler)


async def _screenshot(page: Any, url: str) -> str | None:
    common.SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = common.SCREENSHOT_DIR / f"{common.url_hash(url)}.png"
    try:
        await page.screenshot(path=str(path), full_page=False, scale="css", timeout=10_000)
    except PlaywrightError as exc:
        log.warning("Screenshot failed for %s: %s", url, _first_line(str(exc)))
        return None
    return path.relative_to(common.REPO_ROOT).as_posix()


async def _new_context(browser: Any, cfg: dict[str, Any], user_agent: str | None) -> Any:
    b = cfg["browser"]
    kwargs: dict[str, Any] = {
        "viewport": {"width": b["viewport_width"], "height": b["viewport_height"]},
        "locale": b["locale"],
        "timezone_id": "UTC",
    }
    if user_agent:
        kwargs["user_agent"] = user_agent
    context = await browser.new_context(**kwargs)
    await _install_blocking(context, b["block_resource_types"])
    return context


async def check_url(browser: Any, url: str, cfg: dict[str, Any], coord: Coordinator, user_agent: str) -> dict[str, Any]:
    t = cfg["timing"]
    attempts = t["max_retries"] + 1
    for attempt in range(1, attempts + 1):
        await coord.wait_cooldown()
        await asyncio.sleep(random.uniform(t["delay_min_seconds"], t["delay_max_seconds"]))
        context = await _new_context(browser, cfg, user_agent)
        try:
            page = await context.new_page()
            try:
                obs = await observe(page, url, cfg)
            except common.ConfigError:
                raise
            except Exception as exc:  # never lose a URL to an unexpected checker failure
                log.exception("Unexpected error while checking %s", url)
                obs = Observation(requested_url=url, nav_error=f"Checker error: {type(exc).__name__}: {_first_line(str(exc))}")
            verdict = classify(obs, cfg)
            if obs.http_status == 429:
                coord.rate_limited(obs.retry_after or t["rate_limit_cooldown_seconds"])
            if verdict.status != "Error" or attempt == attempts:
                shot = await _screenshot(page, url) if verdict.status in ("Inaccessible", "Error") else None
                return make_record(url, obs, verdict, attempt, shot)
            delay = t["backoff_base_seconds"] * (2 ** (attempt - 1)) * random.uniform(1.0, 1.5)
            log.warning("Attempt %d/%d failed for %s (%s); retrying in %.0fs",
                        attempt, attempts, url, verdict.error_message, delay)
        finally:
            await context.close()
        await asyncio.sleep(delay)
    raise RuntimeError("unreachable: retry loop exited without a result")


def error_record(url: str, message: str) -> dict[str, Any]:
    obs = Observation(requested_url=url)
    return make_record(url, obs, Verdict("Error", error_message=message), 0, None)


class Checkpoint:
    """Append-only JSONL store of per-URL results for the current commit."""

    def __init__(self, path: Path, resume: bool, retry_errors: bool) -> None:
        self.path = path
        self.done: dict[str, dict[str, Any]] = {}
        path.parent.mkdir(parents=True, exist_ok=True)
        if resume and path.exists():
            self._load(retry_errors)
        elif path.exists():
            log.info("Not resuming: discarding existing checkpoint %s", path)
            path.unlink()
        self._fh = path.open("a", encoding="utf-8")

    def _load(self, retry_errors: bool) -> None:
        raw = self.path.read_text(encoding="utf-8")
        if raw and not raw.endswith("\n"):
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write("\n")  # isolate a line truncated by a crash
        for number, line in enumerate(raw.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                log.warning("Ignoring malformed checkpoint line %d in %s", number, self.path)
                continue
            if record.get("status") not in common.STATUSES or "normalized_url" not in record:
                log.warning("Ignoring invalid checkpoint record on line %d", number)
                continue
            if retry_errors and record["status"] == "Error":
                self.done.pop(record["normalized_url"], None)
                continue
            self.done[record["normalized_url"]] = record
        log.info("Resuming: %d URLs already recorded in %s", len(self.done), self.path)

    def write(self, record: dict[str, Any]) -> None:
        self._fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._fh.flush()
        self.done[record["normalized_url"]] = record

    def close(self) -> None:
        self._fh.close()


async def _user_agent(browser: Any, cfg: dict[str, Any]) -> str:
    context = await browser.new_context()
    try:
        page = await context.new_page()
        base = await page.evaluate("navigator.userAgent")
    finally:
        await context.close()
    return f"{base} {cfg['browser']['user_agent_suffix']}".strip()


async def run(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    extraction = json.loads(Path(args.input).read_text(encoding="utf-8"))
    sha = extraction["meta"]["commit_sha"]
    urls: list[str] = extraction["unique_urls"]
    if args.limit:
        urls = urls[: args.limit]
        log.info("Test run: limited to the first %d unique URLs", len(urls))

    checkpoint = Checkpoint(Path(args.output) if args.output else common.partial_path(sha), args.resume, args.retry_errors)
    pending = [u for u in urls if u not in checkpoint.done]
    log.info("Commit %s: %d unique URLs in scope, %d already recorded, %d to check",
             sha[:12], len(urls), len(urls) - len(pending), len(pending))
    if not cfg["selectors"]["article_body_verified"]:
        log.warning("selectors.article_body_verified is false: confirm the article body selector "
                    "against a known public article before trusting Accessible/Inaccessible counts.")

    coord = Coordinator(cfg)
    queue: asyncio.Queue[str] = asyncio.Queue()
    for url in pending:
        queue.put_nowait(url)
    budget_end = time.monotonic() + args.max_minutes * 60 if args.max_minutes else None
    done_count = 0

    if pending:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                user_agent = await _user_agent(browser, cfg)
                log.info("User agent: %s", user_agent)

                async def worker() -> None:
                    nonlocal done_count
                    while not coord.abort.is_set():
                        if budget_end is not None and time.monotonic() >= budget_end:
                            return
                        try:
                            url = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            return
                        try:
                            record = await check_url(browser, url, cfg, coord, user_agent)
                        except common.ConfigError:
                            coord.abort.set()
                            raise
                        except Exception as exc:  # browser crash etc.: record, never skip
                            log.exception("Checker failed for %s", url)
                            record = error_record(url, f"Checker failure: {type(exc).__name__}: {_first_line(str(exc))}")
                        checkpoint.write(record)
                        coord.record(record["status"])
                        done_count += 1
                        suffix = f" [{record['error_message'] or record['detail']}]" if record["status"] != "Accessible" else ""
                        log.info("[%d/%d] %-12s %s (%d ms)%s", done_count, len(pending),
                                 record["status"], url, record["load_ms"], suffix)

                outcomes = await asyncio.gather(*(worker() for _ in range(cfg["timing"]["concurrency"])),
                                                return_exceptions=True)
                for outcome in outcomes:
                    if isinstance(outcome, BaseException):
                        raise outcome
            finally:
                await browser.close()
                checkpoint.close()
    else:
        checkpoint.close()

    remaining = [u for u in urls if u not in checkpoint.done]
    counts = {s: sum(1 for u in urls if checkpoint.done.get(u, {}).get("status") == s) for s in common.STATUSES}
    log.info("Status counts so far: %s", counts)
    if coord.abort.is_set():
        log.error("Run aborted with %d URLs unchecked. Resume later with --resume (add --retry-errors to recheck errors).",
                  len(remaining))
        return EXIT_ABORTED
    if remaining:
        log.warning("Time budget reached: %d URLs still pending. Re-run with --resume.", len(remaining))
        return EXIT_INCOMPLETE
    log.info("All %d unique URLs have a recorded status.", len(urls))
    return EXIT_OK


async def probe(url: str, cfg: dict[str, Any]) -> int:
    """Check one URL without retries, print diagnostics, save a full-page screenshot."""
    normalized, _ = common.normalize_url(url, cfg)
    out_dir = common.RESULTS_DIR / "probe"
    out_dir.mkdir(parents=True, exist_ok=True)
    shot = out_dir / f"{common.url_hash(normalized)}.png"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            context = await _new_context(browser, cfg, await _user_agent(browser, cfg))
            page = await context.new_page()
            obs = await observe(page, normalized, cfg)
            verdict = classify(obs, cfg)
            try:
                candidates = await page.evaluate(CANDIDATES_JS)
            except PlaywrightError:
                candidates = []
            await page.screenshot(path=str(shot), full_page=True)
            await context.close()
        finally:
            await browser.close()
    print(json.dumps({
        "requested_url": normalized,
        "verdict": asdict(verdict),
        "observation": asdict(obs),
        "configured_body_selectors": cfg["selectors"]["article_body"],
        "candidate_body_selectors": candidates,
        "screenshot": shot.relative_to(common.REPO_ROOT).as_posix(),
    }, indent=2))
    return EXIT_OK


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, default=common.DEFAULT_EXTRACTION, help="extraction.json from extract_links.py")
    parser.add_argument("--output", type=Path, help="Checkpoint path (default results/partial/<sha>.jsonl)")
    parser.add_argument("--limit", type=int, default=0, help="Check only the first N unique URLs (0 = all)")
    parser.add_argument("--resume", action="store_true", help="Skip URLs already in the checkpoint")
    parser.add_argument("--retry-errors", action="store_true", help="With --resume, recheck URLs recorded as Error")
    parser.add_argument("--max-minutes", type=float, default=0, help="Stop starting new URLs after N minutes (0 = no limit)")
    parser.add_argument("--probe", metavar="URL", help="Diagnose a single URL and exit")
    args = parser.parse_args(argv)
    if args.limit < 0 or args.max_minutes < 0:
        parser.error("--limit and --max-minutes must be >= 0")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    common.setup_logging()
    try:
        cfg = common.load_config()
    except common.ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return EXIT_CONFIG
    if PLAYWRIGHT_IMPORT_ERROR:
        log.error("Playwright is not installed (%s). Run: pip install -r requirements.txt && "
                  "python -m playwright install chromium", PLAYWRIGHT_IMPORT_ERROR)
        return EXIT_CONFIG
    try:
        if args.probe:
            return asyncio.run(probe(args.probe, cfg))
        if not args.input.is_file():
            log.error("Extraction file not found: %s (run extract_links.py first)", args.input)
            return EXIT_CONFIG
        return asyncio.run(run(args, cfg))
    except common.ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
