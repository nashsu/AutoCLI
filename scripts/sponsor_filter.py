#!/usr/bin/env python3
"""Match jobs.jobs companies against the UK Licensed Sponsors register.

Downloads the Gov.uk CSV (or uses a local cache), normalises company names,
and updates jobs.jobs with has_sponsor_licence / sponsor_match_score /
sponsor_match_name.

Usage:
    python scripts/sponsor_filter.py                    # download + match
    python scripts/sponsor_filter.py --csv data/sponsor_register.csv  # use local file
    python scripts/sponsor_filter.py --dry-run           # preview without DB writes
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import pathlib
import re
import sys
import time
from dataclasses import dataclass

# Ensure project root is on sys.path
_project_root = str(pathlib.Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

GOV_UK_PUBLICATION_PAGE = (
    "https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers"
)
_csv_dir = os.environ.get("SPONSOR_CSV_DIR")
DEFAULT_CSV_PATH = (
    pathlib.Path(_csv_dir) / "sponsor_register.csv"
    if _csv_dir
    else pathlib.Path(_project_root) / "data" / "sponsor_register.csv"
)
_META_PATH = DEFAULT_CSV_PATH.with_suffix(".meta.json")
BATCH_SIZE = 50


# ---------------------------------------------------------------------------
# Name normalisation
# ---------------------------------------------------------------------------

_STRIP_SUFFIXES = re.compile(
    r"\s*\b("
    r"ltd|limited|plc|inc|llp|lp|llc|group|holdings|uk|"
    r"co\.?\s*ltd|corporation|corp|gmbh|ag|sa|srl|bv|nv|"
    r"t/a\s+\S+|trading\s+as\s+\S+"
    r")\b\.?\s*",
    re.IGNORECASE,
)

_NOISE_CHARS = re.compile(r"[\"'\(\)\[\]\-–—,\.&!@#]")
_MULTI_SPACE = re.compile(r"\s+")


def normalise_name(raw: str) -> str:
    """Lowercase, strip legal suffixes and punctuation for matching."""
    s = raw.strip().lower()
    s = _STRIP_SUFFIXES.sub(" ", s)
    s = _NOISE_CHARS.sub(" ", s)
    s = _MULTI_SPACE.sub(" ", s).strip()
    return s


# ---------------------------------------------------------------------------
# CSV loading
# ---------------------------------------------------------------------------

def load_sponsor_set(csv_path: pathlib.Path) -> dict[str, str]:
    """Load CSV -> {normalised_name: original_name} for Skilled Worker sponsors."""
    sponsors: dict[str, str] = {}
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            route = row.get("Route", "")
            if "Skilled Worker" not in route:
                continue
            org = row.get("Organisation Name", "").strip()
            if not org:
                continue
            norm = normalise_name(org)
            if norm and norm not in sponsors:
                sponsors[norm] = org
    return sponsors


def _resolve_csv_url() -> str:
    """Find the latest CSV link from the Gov.uk publication page.

    Uses an HTML parser to find <a> tags whose href ends with .csv and
    whose text or URL contains 'Worker'. Falls back to SPONSOR_CSV_URL
    env var if set, or if the page layout changes beyond recognition.
    """
    import httpx
    from html.parser import HTMLParser

    override = os.environ.get("SPONSOR_CSV_URL")
    if override:
        return override

    class _LinkExtractor(HTMLParser):
        def __init__(self):
            super().__init__()
            self.csv_links: list[str] = []

        def handle_starttag(self, tag, attrs):
            if tag != "a":
                return
            href = dict(attrs).get("href", "")
            if href.endswith(".csv") and "worker" in href.lower():
                if href.startswith("/"):
                    href = "https://www.gov.uk" + href
                self.csv_links.append(href)

    print("Resolving latest CSV URL from Gov.uk publication page ...")
    resp = httpx.get(GOV_UK_PUBLICATION_PAGE, follow_redirects=True, timeout=30)
    resp.raise_for_status()

    parser = _LinkExtractor()
    parser.feed(resp.text)

    # Prefer absolute assets.publishing URLs over relative /csv-preview links
    absolute = [u for u in parser.csv_links if "assets.publishing.service.gov.uk" in u]
    url = absolute[0] if absolute else (parser.csv_links[0] if parser.csv_links else None)

    if not url:
        raise RuntimeError(
            f"Could not find CSV link on {GOV_UK_PUBLICATION_PAGE}. "
            "Page layout may have changed - set SPONSOR_CSV_URL manually."
        )
    print(f"  Found: {url}")
    return url


def _read_meta() -> dict:
    """Read the sidecar metadata file (last known URL + download time)."""
    if _META_PATH.exists():
        try:
            return json.loads(_META_PATH.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _write_meta(url: str) -> None:
    _META_PATH.parent.mkdir(parents=True, exist_ok=True)
    _META_PATH.write_text(json.dumps({
        "url": url,
        "downloaded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }))


def download_csv(dest: pathlib.Path, csv_url: str) -> None:
    """Download the register CSV from Gov.uk."""
    import httpx

    print("Downloading sponsor register ...")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with httpx.stream("GET", csv_url, follow_redirects=True, timeout=60) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes(chunk_size=65536):
                f.write(chunk)
    _write_meta(csv_url)
    print(f"  Saved to {dest} ({dest.stat().st_size / 1024 / 1024:.1f} MB)")


def ensure_csv(csv_path: pathlib.Path | None) -> tuple[pathlib.Path, bool]:
    """Return (path, csv_changed).

    csv_changed is True when the Gov.uk register was re-downloaded (new
    publication) or a user-supplied CSV is given (unknown provenance).
    Callers use this to decide incremental vs full-table scan.
    """
    if csv_path:
        print(f"Using user-supplied CSV: {csv_path}")
        return csv_path, True

    path = DEFAULT_CSV_PATH
    current_url = _resolve_csv_url()
    meta = _read_meta()

    if path.exists() and meta.get("url") == current_url:
        print(f"CSV is up-to-date (downloaded {meta.get('downloaded_at', '?')}): {path}")
        return path, False

    if path.exists():
        print(f"New publication detected, re-downloading ...")
    download_csv(path, current_url)
    return path, True


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

@dataclass
class MatchResult:
    has_licence: bool
    score: float
    matched_name: str | None


def _significant_tokens(name: str) -> set[str]:
    """Extract tokens >=3 chars (skip short noise like 'uk', 'it', 'ai')."""
    return {t for t in name.split() if len(t) >= 3}


def _token_overlap(a: str, b: str) -> float:
    """Fraction of tokens in `a` that appear in `b`."""
    tokens_a = _significant_tokens(a)
    tokens_b = _significant_tokens(b)
    if not tokens_a:
        return 0.0
    return len(tokens_a & tokens_b) / len(tokens_a)


def match_company(
    company_name: str,
    sponsor_norm_set: set[str],
    sponsor_lookup: dict[str, str],
) -> MatchResult:
    """Match a single company name against the sponsor register."""
    if not company_name or not company_name.strip():
        return MatchResult(False, 0.0, None)

    norm = normalise_name(company_name)
    if not norm:
        return MatchResult(False, 0.0, None)

    # Pass 1: exact match on normalised name
    if norm in sponsor_norm_set:
        return MatchResult(True, 100.0, sponsor_lookup[norm])

    # Pass 2: prefix match
    norm_tokens = norm.split()
    if len(norm_tokens) == 1 and len(norm) >= 5:
        # Single-word name: high false-positive risk (brand collisions).
        # Return as candidate (has_licence=False, score=80) so downstream
        # can surface it for review without auto-approving.
        candidates = []
        for sponsor_norm, sponsor_orig in sponsor_lookup.items():
            sp_tokens = sponsor_norm.split()
            if sp_tokens and sp_tokens[0] == norm and len(sp_tokens) <= 2:
                candidates.append(sponsor_orig)
        if len(candidates) == 1:
            return MatchResult(False, 80.0, candidates[0])

    elif len(norm_tokens) >= 2:
        # Multi-word name: match sponsor entries that start with ALL our tokens
        for sponsor_norm, sponsor_orig in sponsor_lookup.items():
            sp_tokens = sponsor_norm.split()
            if len(sp_tokens) >= len(norm_tokens):
                if sp_tokens[:len(norm_tokens)] == norm_tokens:
                    return MatchResult(True, 96.0, sponsor_orig)

    return MatchResult(False, 0.0, None)


# ---------------------------------------------------------------------------
# Supabase
# ---------------------------------------------------------------------------

def _load_dotenv(path: str | os.PathLike[str]) -> None:
    """Minimal .env loader — same as sync_autocli_jobs."""
    p = pathlib.Path(path)
    if not p.is_file():
        return
    for raw_line in p.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if not key or key in os.environ:
            continue
        os.environ[key] = value


def _auto_load_env() -> None:
    """Load .env from CWD then project root (no override of existing vars)."""
    _load_dotenv(pathlib.Path.cwd() / ".env")
    _load_dotenv(pathlib.Path(__file__).resolve().parent.parent / ".env")


def _create_supabase_client():
    _auto_load_env()
    # Strip _project_root and CWD from sys.path so the local `supabase/`
    # migrations dir doesn't shadow the PyPI package, then restore after import.
    saved = sys.path[:]
    sys.path = [p for p in sys.path if p not in ("", ".", _project_root, os.getcwd())]
    try:
        from supabase import create_client
    finally:
        sys.path = saved

    url = os.environ.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY", "")
    if not url or not key:
        raise SystemExit(
            "Missing Supabase credentials. Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."
        )
    return create_client(url, key)


def fetch_jobs(client, *, full_scan: bool = False) -> list[dict]:
    """Fetch (company_name, id) pairs from jobs.jobs with pagination.

    full_scan=False (default): only rows where sponsor_match_score IS NULL
        (never been checked). Used on daily runs with unchanged CSV.
    full_scan=True: all rows. Used when CSV changed (new Gov.uk publication)
        or --full flag, so revoked/new licences are reflected.
    """
    all_rows: list[dict] = []
    page_size = 1000
    offset = 0
    while True:
        q = (
            client.schema("jobs")
            .from_("jobs")
            .select("id, company_name")
            .not_.is_("company_name", "null")
        )
        if not full_scan:
            q = q.is_("sponsor_match_score", "null")
        resp = q.range(offset, offset + page_size - 1).execute()
        all_rows.extend(resp.data)
        if len(resp.data) < page_size:
            break
        offset += page_size
    return all_rows


def _batch_update(client, batch: list[tuple[str, MatchResult]]) -> None:
    """Update a batch of job rows. Supabase doesn't support multi-row UPDATE
    in one call, so we loop but keep batches small to show progress."""
    for job_id, match in batch:
        client.schema("jobs").from_("jobs").update({
            "has_sponsor_licence": match.has_licence,
            "sponsor_match_score": match.score,
            "sponsor_match_name": match.matched_name,
        }).eq("id", job_id).execute()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Match jobs against UK Sponsor Register")
    parser.add_argument("--csv", type=pathlib.Path, help="Path to local CSV (skip download)")
    parser.add_argument("--dry-run", action="store_true", help="Preview matches without DB writes")
    parser.add_argument("--full", action="store_true", help="Re-scan all jobs (not just new ones)")
    args = parser.parse_args()

    # 1. Load sponsor data
    csv_path, csv_changed = ensure_csv(args.csv)
    sponsor_lookup = load_sponsor_set(csv_path)
    sponsor_norm_set = set(sponsor_lookup.keys())
    print(f"Loaded {len(sponsor_lookup):,} Skilled Worker sponsors")

    # 2. Fetch jobs — full scan when CSV changed or --full flag
    full_scan = args.full or csv_changed
    client = _create_supabase_client()
    jobs = fetch_jobs(client, full_scan=full_scan)

    mode = "FULL (CSV changed)" if csv_changed else ("FULL (--full)" if args.full else "INCREMENTAL (new jobs only)")
    print(f"Mode: {mode}")
    print(f"Matching {len(jobs):,} jobs ...")

    # 3. Match
    matched = 0
    exact = 0
    prefix = 0
    candidate = 0
    results: list[tuple[dict, MatchResult]] = []

    for job in jobs:
        m = match_company(
            job["company_name"],
            sponsor_norm_set,
            sponsor_lookup,
        )
        results.append((job, m))
        if m.has_licence:
            matched += 1
            if m.score == 100.0:
                exact += 1
            else:
                prefix += 1
        elif m.score > 0:
            candidate += 1

    # 4. Report
    print(f"\n{'='*60}")
    if not jobs:
        print("No jobs to match.")
        return
    pct = matched / len(jobs) * 100
    print(f"Results: {matched}/{len(jobs)} jobs confirmed ({pct:.1f}%)")
    print(f"  Exact matches:  {exact}")
    print(f"  Prefix matches: {prefix}")
    print(f"  Candidates:     {candidate}  (single-word, needs review)")
    print(f"  No match:       {len(jobs) - matched - candidate}")

    # Show some sample matches
    print(f"\nSample CONFIRMED (first 15):")
    shown = 0
    for job, m in results:
        if m.has_licence and shown < 15:
            tag = "EXACT" if m.score == 100.0 else f"PREFIX({m.score:.0f})"
            print(f"  [{tag}] '{job['company_name']}' -> '{m.matched_name}'")
            shown += 1

    if candidate:
        print(f"\nSample CANDIDATE (first 10, has_licence=false, score=80):")
        shown = 0
        for job, m in results:
            if not m.has_licence and m.score > 0 and shown < 10:
                print(f"  '{job['company_name']}' -> '{m.matched_name}'")
                shown += 1

    print(f"\nSample UNMATCHED (first 10):")
    shown = 0
    for job, m in results:
        if not m.has_licence and m.score == 0 and shown < 10:
            print(f"  '{job['company_name']}'")
            shown += 1

    # 5. Update DB
    if args.dry_run:
        print(f"\n[DRY RUN] No DB writes. Re-run without --dry-run to apply.")
        return

    print(f"\nUpdating Supabase ({BATCH_SIZE} rows/batch) ...")
    total = len(results)
    for i in range(0, total, BATCH_SIZE):
        batch = [(job["id"], m) for job, m in results[i:i + BATCH_SIZE]]
        _batch_update(client, batch)
        done = min(i + BATCH_SIZE, total)
        if done % 200 == 0 or done == total:
            print(f"  {done}/{total}")

    print(f"Done. Updated {total} rows.")


if __name__ == "__main__":
    main()
