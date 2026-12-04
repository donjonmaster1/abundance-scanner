"""Machine-readable export of published wins for the Abundance Hub website.

Writes exports/wins.json: every digest entry ever published, newest first,
merged with the previous file so it accumulates across runs. The hub repo
pulls this file (see its scripts/fetch-wins.ts); its format is the contract
between the two repos, so bump SCHEMA_VERSION on any breaking change.

    {
      "schema_version": 1,
      "generated_at": "2026-12-04T15:01:12Z",
      "wins": [
        {
          "id": "legistar:alexandria:19674",   # stable; "group:<hash>" for grouped entries
          "title": "...",
          "level": "federal" | "state" | "local",
          "source": "congress" | "federal_register" | "legiscan" | "legistar",
          "source_label": "Legistar (municipal)",
          "jurisdiction": "City of Alexandria, VA",
          "date": "2026-12-03",               # action / publication date
          "status": "Agenda Ready",
          "url": "https://...",
          "summary": "...",                   # LLM-written, 2-4 sentences
          "significance": "...",
          "categories": ["housing_supply"],   # first is the primary one
          "digest_date": "2026-12-04",        # run that published it
          "items": [                          # non-empty only for grouped entries
            {"title": "...", "url": "...", "status": "...", "date": "..."}
          ]
        }
      ]
    }

Best-effort like email_digest: export_wins() never raises, so a problem here
can't affect the digest file, the email, or seen-state.

Run `python -m src.publish.wins_export --backfill` once to rebuild the file
from the markdown digests in digests/ (for runs from before this export
existed). Live entries take precedence over backfilled ones with the same id.
"""

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from src.models import Candidate
from src.publish.digest import CATEGORY_LABELS, DIGESTS_DIR, SOURCE_LABELS

EXPORT_PATH = Path(__file__).resolve().parents[2] / "exports" / "wins.json"
SCHEMA_VERSION = 1
MAX_ENTRIES = 2000

SOURCE_LEVELS = {
    "congress": "federal",
    "federal_register": "federal",
    "legiscan": "state",
    "legistar": "local",
}


def _hash(parts: list[str]) -> str:
    return hashlib.sha1("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:16]


def entry_from_candidate(c: Candidate, run_date: str) -> dict:
    if c.grouped_items:
        entry_id = "group:" + _hash([i.id for i in c.grouped_items])
    else:
        entry_id = c.id
    return {
        "id": entry_id,
        "title": c.title.strip(),
        "level": SOURCE_LEVELS.get(c.source, "other"),
        "source": c.source,
        "source_label": SOURCE_LABELS.get(c.source, c.source),
        "jurisdiction": c.jurisdiction,
        "date": c.date,
        "status": "" if c.grouped_items else c.status,
        "url": c.url,
        "summary": c.summary,
        "significance": c.significance,
        "categories": list(c.matched_categories),
        "digest_date": run_date,
        "items": [
            {"title": i.title.strip(), "url": i.url, "status": i.status, "date": i.date}
            for i in c.grouped_items
        ],
    }


def _load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("wins", [])


def _write(entries: list[dict], path: Path) -> Path:
    by_id: dict[str, dict] = {}
    for e in entries:  # later entries win
        by_id[e["id"]] = e
    merged = sorted(by_id.values(), key=lambda e: (e["digest_date"], e["date"], e["id"]), reverse=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "wins": merged[:MAX_ENTRIES],
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def export_wins(candidates: list[Candidate], run_date: str, path: Path = EXPORT_PATH) -> Path | None:
    """Merge this run's digest entries into exports/wins.json. Never raises."""
    if not candidates:
        return None  # leave the file (and its generated_at) untouched on empty weeks
    try:
        new = [entry_from_candidate(c, run_date) for c in candidates]
        out = _write(_load(path) + new, path)
        print(f"[wins_export] {len(new)} entr(ies) exported to {out}")
        return out
    except Exception as exc:  # noqa: BLE001 — best-effort by design
        print(f"[wins_export] failed to export wins: {exc}")
        return None


# ── Backfill from markdown digests ───────────────────────────────────────────

_LABEL_TO_CATEGORY = {v: k for k, v in CATEGORY_LABELS.items()}
_LABEL_TO_SOURCE = {v: k for k, v in SOURCE_LABELS.items()}

_RE_SOURCE_LINK = re.compile(r"^- \*\*Source:\*\* \[(.+)\]\((\S+)\)$")
_RE_SOURCE_GROUP = re.compile(r"^- \*\*Source:\*\* (.+), \d+ individual actions:$")
_RE_STATUS = re.compile(r"^- \*\*Status:\*\* (.*) \(as of (\d{4}-\d{2}-\d{2})\)$")
_RE_ITEM = re.compile(r"^\s+- \[(.*)\]\((\S+)\) \(status: (.*), (\d{4}-\d{2}-\d{2})\)$")
_RE_FIELD = re.compile(r"^- \*\*(Jurisdiction|Summary|Why it matters):\*\* (.*)$")


def parse_digest(text: str, digest_date: str) -> list[dict]:
    """Parse one digests/<date>.md file (format from digest.build_digest_markdown)."""
    entries: list[dict] = []
    category = "uncategorized"
    cur: dict | None = None

    def flush():
        if cur is None:
            return
        if cur["items"]:
            cur["id"] = "group:" + _hash([i["url"] for i in cur["items"]])
            cur["url"] = cur["items"][0]["url"]
            cur["date"] = max(i["date"] for i in cur["items"])
        else:
            cur["id"] = "digest:" + _hash([cur["url"]])
        cur["level"] = SOURCE_LEVELS.get(cur["source"], "other")
        entries.append(cur)

    for line in text.splitlines():
        if line.startswith("## "):
            flush()
            cur = None
            category = _LABEL_TO_CATEGORY.get(line[3:].strip(), "uncategorized")
        elif line.startswith("### "):
            flush()
            cur = {
                "id": "",
                "title": line[4:].strip(),
                "level": "",
                "source": "",
                "source_label": "",
                "jurisdiction": "",
                "date": "",
                "status": "",
                "url": "",
                "summary": "",
                "significance": "",
                "categories": [category],
                "digest_date": digest_date,
                "items": [],
            }
        elif cur is not None:
            if m := _RE_SOURCE_LINK.match(line):
                cur["source_label"], cur["url"] = m.group(1), m.group(2)
                cur["source"] = _LABEL_TO_SOURCE.get(m.group(1), m.group(1))
            elif m := _RE_SOURCE_GROUP.match(line):
                cur["source_label"] = m.group(1)
                cur["source"] = _LABEL_TO_SOURCE.get(m.group(1), m.group(1))
            elif m := _RE_STATUS.match(line):
                cur["status"], cur["date"] = m.group(1), m.group(2)
            elif m := _RE_ITEM.match(line):
                cur["items"].append(
                    {"title": m.group(1), "url": m.group(2), "status": m.group(3), "date": m.group(4)}
                )
            elif m := _RE_FIELD.match(line):
                key = {"Jurisdiction": "jurisdiction", "Summary": "summary", "Why it matters": "significance"}
                cur[key[m.group(1)]] = m.group(2).strip()
    flush()
    return entries


def backfill(digests_dir: Path = DIGESTS_DIR, path: Path = EXPORT_PATH) -> Path:
    """Rebuild the export from all markdown digests, keeping any live entries."""
    parsed: list[dict] = []
    for md in sorted(digests_dir.glob("*.md")):
        parsed.extend(parse_digest(md.read_text(encoding="utf-8"), md.stem))
    incomplete = [e["title"] for e in parsed if not (e["url"] and e["date"] and e["summary"])]
    if incomplete:
        raise ValueError(f"could not fully parse {len(incomplete)} digest entr(ies): {incomplete[:3]}")
    out = _write(parsed + _load(path), path)
    print(f"[wins_export] backfilled {len(parsed)} entr(ies) from {digests_dir} into {out}")
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export wins for the Abundance Hub site.")
    parser.add_argument("--backfill", action="store_true", help="Rebuild from digests/*.md")
    args = parser.parse_args()
    if args.backfill:
        backfill()
    else:
        parser.print_help()
