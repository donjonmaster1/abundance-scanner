"""Congress.gov source: federal bills that hit a major milestone this week.

Free API key from https://api.congress.gov/sign-up/ (api.data.gov, 5,000
requests/hour). If CONGRESS_API_KEY is unset this source is skipped with a
log line, so the rest of the weekly run is unaffected.

Two-tier fetch, like LegiScan:
1. `/bill` list filtered by updateDate (~600 bills/week in session, 250 per
   call). Each row carries `latestAction`, which is enough to classify a
   milestone locally, with no per-bill calls.
2. For milestone bills only, `/bill/{congress}/{type}/{number}/summaries`
   fetches the CRS summary as filter/triage text. Short bill titles ("SPEED
   Act") rarely contain any keyword on their own.

Only a bill's *latest* action is checked, so a bill that passed the House and
then had another action in the same week is caught by the follow-on pattern
("Received in the Senate"). Bills whose latest action is a minor one after a
milestone earlier in the week can be missed; acceptable for v1.

The candidate ID includes the milestone (`congress:119-hr-1234:passed-house`),
so the same bill can surface again when it reaches a later stage.
"""

import html
import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests

from src.models import Candidate

API_BASE = "https://api.congress.gov/v3"
PAGE_SIZE = 250
MAX_PAGES = 20  # 5,000 bills; a normal week is ~3 pages
MAX_SUMMARY_LOOKUPS = 150  # cap on per-bill calls in one run
REQUEST_DELAY_SECONDS = 0.2

# Joint resolutions can carry law (e.g. CRA disapprovals); simple and concurrent
# resolutions are symbolic, so they are skipped.
BILL_TYPES = {"HR", "S", "HJRES", "SJRES"}

URL_TYPE_SLUGS = {
    "HR": "house-bill",
    "S": "senate-bill",
    "HJRES": "house-joint-resolution",
    "SJRES": "senate-joint-resolution",
}

# Checked in order against latestAction.text; the first match wins. Later-stage
# milestones come first, since one action line can mention several.
MILESTONES: list[tuple[str, str, re.Pattern]] = [
    ("law", "Became law", re.compile(r"became public law|signed by president", re.I)),
    ("to-president", "Sent to President", re.compile(r"presented to president", re.I)),
    (
        "passed-senate",
        "Passed Senate",
        re.compile(r"passed senate|passed/agreed to in senate|received in the house", re.I),
    ),
    (
        "passed-house",
        "Passed House",
        re.compile(
            r"passed house|passed/agreed to in house|on passage passed|"
            r"suspend the rules and pass the bill.*agreed to|received in the senate",
            re.I,
        ),
    ),
    (
        "reported",
        "Reported by committee",
        re.compile(r"ordered to be reported|\breported\b", re.I),
    ),
]


def _api_key() -> str | None:
    return os.environ.get("CONGRESS_API_KEY") or None


def _get(path: str, key: str, **params) -> dict:
    resp = requests.get(
        f"{API_BASE}{path}",
        params={"api_key": key, "format": "json", **params},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def classify_milestone(action_text: str) -> tuple[str, str] | None:
    """(slug, label) for a milestone action, or None for routine actions."""
    for slug, label, pattern in MILESTONES:
        if pattern.search(action_text or ""):
            return slug, label
    return None


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def public_url(congress: int, bill_type: str, number: str) -> str:
    return (
        f"https://www.congress.gov/bill/{_ordinal(congress)}-congress/"
        f"{URL_TYPE_SLUGS[bill_type]}/{number}"
    )


def _plain_text(markup: str) -> str:
    text = re.sub(r"<[^>]+>", " ", markup or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _latest_summary(congress: int, bill_type: str, number: str, key: str) -> str:
    data = _get(f"/bill/{congress}/{bill_type.lower()}/{number}/summaries", key)
    summaries = data.get("summaries") or []
    if not summaries:
        return ""
    latest = max(summaries, key=lambda s: s.get("updateDate", ""))
    return _plain_text(latest.get("text", ""))


def get_recent_candidates(days: int = 7) -> list[Candidate]:
    key = _api_key()
    if not key:
        print("[congress] CONGRESS_API_KEY not set; skipping Congress.gov source")
        return []

    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).date()
    params = {
        "fromDateTime": f"{cutoff.isoformat()}T00:00:00Z",
        "toDateTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sort": "updateDate desc",
        "limit": PAGE_SIZE,
    }

    candidates: list[Candidate] = []
    seen_bills: set[str] = set()
    for page in range(MAX_PAGES):
        try:
            data = _get("/bill", key, offset=page * PAGE_SIZE, **params)
        except requests.RequestException as exc:
            # Keep what earlier pages found rather than losing the whole source.
            print(f"[congress] stopped paging at offset {page * PAGE_SIZE}: {exc}")
            break
        bills = data.get("bills") or []
        for bill in bills:
            bill_type = (bill.get("type") or "").upper()
            if bill_type not in BILL_TYPES:
                continue
            action = bill.get("latestAction") or {}
            action_date = action.get("actionDate") or ""
            if not action_date or action_date < cutoff.isoformat():
                continue
            milestone = classify_milestone(action.get("text", ""))
            if not milestone:
                continue

            congress = int(bill["congress"])
            number = str(bill["number"])
            bill_key = f"{congress}-{bill_type.lower()}-{number}"
            if bill_key in seen_bills:
                continue
            seen_bills.add(bill_key)

            slug, label = milestone
            candidates.append(
                Candidate(
                    id=f"congress:{bill_key}:{slug}",
                    source="congress",
                    title=f"{_display_number(bill_type, number)}: {bill.get('title', '').strip()}",
                    jurisdiction="US Congress",
                    url=public_url(congress, bill_type, number),
                    text=f"Latest action: {action.get('text', '')}",
                    date=action_date,
                    status=label,
                )
            )
        if not data.get("pagination", {}).get("next") or len(bills) < PAGE_SIZE:
            break
        time.sleep(REQUEST_DELAY_SECONDS)

    # Second tier: CRS summaries for milestone bills only.
    for c in candidates[:MAX_SUMMARY_LOOKUPS]:
        congress, bill_type, number = c.id.split(":")[1].split("-")
        try:
            summary = _latest_summary(int(congress), bill_type, number, key)
        except requests.RequestException as exc:
            print(f"[congress] no summary for {c.id}: {exc}")
            if getattr(exc.response, "status_code", None) == 429:
                break  # rate-limited: the rest would fail too
            continue
        if summary:
            c.text = f"{summary}\n{c.text}"
        time.sleep(REQUEST_DELAY_SECONDS)

    return candidates


def _display_number(bill_type: str, number: str) -> str:
    return {
        "HR": "H.R.",
        "S": "S.",
        "HJRES": "H.J.Res.",
        "SJRES": "S.J.Res.",
    }[bill_type] + f" {number}"
