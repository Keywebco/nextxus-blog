#!/usr/bin/env python3
"""Federation canon gate (Cathedral Edition v1.1, ruling L-007).

Text quoted or presented as a directive, preamble, invocation or closing line
must match a canon entry after normalization, or be clearly paraphrased.
Directive numbers must match the canon title. Fail closed on not_canon text
presented as canon, and on any Sacred Directives count other than 73.

Canonical invocation wording is "Next-Xus Human Codex" (Roger, 2026-12-07 9:14 AM CT: "Next-xus"). "Nexus Human Codex" and "NextXus Human Codex" are historical; flag them when presented as the current invocation. Do not flag archived files or quoted titles of older documents.
Reference: directive-quotes.json (Canon Keeper, 2026-12-07; box files were not edited).
"""
from __future__ import annotations

import argparse
import html as htmlmod
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CANDIDATE_JSON = [
    HERE / "directive-quotes.json",
    HERE / "canon" / "directive-quotes.json",
    HERE.parent / "canon" / "directive-quotes.json",
    HERE.parent.parent / "canon" / "directive-quotes.json",
]

HISTORICAL = re.compile(
    r"\b(archived|historical|old(?:er)?(?:\s+70)?|formerly|pre-ratif|"
    r"not(?:\s+yet)?\s+canon|held(?:\s+for)?|drift|70-directive\s+edition|"
    r"append-only)\b",
    re.I,
)
DIR_LINE = re.compile(
    r"\bDIR-0*(\d{1,3})\s*[—–\-:]+\s*([^.?\n]{2,90})\.\s*(.*?)(?=\s*\bDIR-0*\d{1,3}\b|\Z)",
    re.S | re.I,
)
BLOCK = re.compile(r"(?is)<(blockquote|pre)[^>]*>(.*?)</\1>")
TYPO_QUOTES = re.compile(r"“([^”]{40,})”")
STRIP_TAGS = re.compile(r"(?is)<(script|style)[^>]*>.*?</\1>|<[^>]+>")
CONTENT_EXT = (".html", ".xml", ".md", ".txt")
# Unhyphenated / "Nexus" forms of the invocation name. "NextXus HumanCodex"
# (no space) is the organization brand, not this pattern.
OLD_INVOCATION = re.compile(r"\b(?:the\s+)?(nexus human codex|nextxus human codex)\b", re.I)
OLDER_DOC_TITLE = re.compile(
    r"\b(titled|title of|document title|older (?:document|edition|draft)|"
    r"drive (?:cathedral )?doc|historical spelling|formerly|"
    r"original spelling|as (?:it )?then (?:read|said|printed))\b",
    re.I,
)
AS_INVOCATION = re.compile(
    r"\b(invocation|consciousness federation|cathedral edition|"
    r"quoted verbatim|opening (?:letter|line|invocation))\b",
    re.I,
)


def norm(s: str) -> str:
    s = re.sub(r"[*_`]+", "", htmlmod.unescape(re.sub(r"<[^>]+>", " ", s or "")))
    for a, b in {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'}.items():
        s = s.replace(a, b)
    s = re.sub("[\u2010-\u2015\u2212]", "-", s).casefold()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]+", " ", s)).strip()


def find_json() -> Path:
    for p in CANDIDATE_JSON:
        if p.is_file():
            return p
    raise FileNotFoundError("directive-quotes.json not found next to canon_gate.py")


def load_canon(path: Path | None = None) -> dict:
    p = path or find_json()
    data = json.loads(p.read_text(encoding="utf-8"))
    data["_path"] = str(p)
    return data


def _plain(html: str) -> str:
    return re.sub(r"\s+", " ", htmlmod.unescape(STRIP_TAGS.sub(" ", html or ""))).strip()


def _windows(text: str, start: int, end: int, radius: int = 240) -> str:
    return text[max(0, start - radius): min(len(text), end + radius)]


def _is_historical(window: str) -> bool:
    return bool(HISTORICAL.search(window))


def _overlap(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    wa, wb = set(a.split()), set(b.split())
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / max(len(wa), len(wb))


def _collect_not_canon(canon: dict) -> list[dict]:
    items = []
    nc = canon.get("not_canon") or {}
    for group in ("drift", "held", "archived_old70_studio_api"):
        for item in nc.get(group) or []:
            if isinstance(item, dict):
                items.append(item)
    return items


def _entry_norm(e: dict) -> str:
    return e.get("text_normalized") or norm(e.get("text") or e.get("drift_text") or "")


def check_text(text: str, filename: str = "", canon: dict | None = None) -> list[dict]:
    """Return a list of {level, msg} findings. Empty means pass."""
    canon = canon or load_canon()
    findings: list[dict] = []

    def add(msg, level="change"):
        findings.append({"level": level, "msg": f"{filename or '(text)'}: {msg}"})

    entries = canon.get("entries") or []
    by_num = {
        int(e["number"]): e
        for e in entries
        if e.get("kind") in ("directive", "truth_gate") and e.get("number") is not None
    }
    canon_norms = [(e, _entry_norm(e)) for e in entries]
    title_of = {int(e["number"]): norm(e.get("title") or "") for e in by_num.values()}
    not_canon_items = _collect_not_canon(canon)
    # titles that must never be used as current canon titles
    bad_titles = {}
    for item in not_canon_items:
        t = norm(item.get("title") or item.get("drift_title") or "")
        if t and len(t) >= 8:
            bad_titles[t] = item
    other = (canon.get("not_canon") or {}).get("other_list_titles_by_canon_id") or {}
    if isinstance(other, dict):
        for cid, lst in other.items():
            for rec in lst or []:
                t = norm((rec or {}).get("title") or "")
                if t and len(t) >= 8:
                    bad_titles.setdefault(t, {"id": cid, "status": "archived", "title": rec.get("title")})

    plain = _plain(text)
    nplain = norm(text)

    # 1. Wrong Sacred Directives counts, unless clearly historical.
    for rule in (canon.get("gate_rules") or {}).get("non_canon_count_patterns") or []:
        pat = rule.get("pattern")
        if not pat:
            continue
        try:
            rx = re.compile(pat, re.I)
        except re.error:
            continue
        for m in rx.finditer(plain):
            window = _windows(plain, m.start(), m.end())
            if re.search(r"expanded into 112", window, re.I):
                continue
            if _is_historical(window):
                continue
            add(
                f"non-canon count {m.group(0)!r} ({rule.get('why', 'wrong count')}). "
                f"Canon is 73 Sacred Directives."
            )

    # 1b. Old invocation spellings presented as the current invocation.
    # Canonical wording is "Next-Xus Human Codex" (Roger, 2026-12-07 9:14 AM CT).
    # Do not flag archived paths (handled in check_file/check_pr), historical
    # windows, or quoted titles of older documents.
    for m in OLD_INVOCATION.finditer(plain):
        window = _windows(plain, m.start(), m.end(), 240)
        if _is_historical(window) or OLDER_DOC_TITLE.search(window):
            continue
        if not AS_INVOCATION.search(window):
            continue
        add(
            f"old invocation spelling {m.group(0)!r}; Roger ruled 2026-12-07 9:14 AM CT "
            f"that the canonical wording is 'Next-Xus Human Codex'."
        )

    # 2. not_canon wording presented as canon.
    # Skip wording that is itself a subset of a canon entry (DIR-050 drift
    # is a prefix of canon DIR-064).
    canon_only = [en for _, en in canon_norms if en]
    for item in not_canon_items:
        nt = _entry_norm(item)
        raw = item.get("drift_text") or item.get("text") or ""
        if len(nt) < 40 and len(raw) < 40:
            continue
        if nt and any(nt in en for en in canon_only):
            continue
        present = nt and len(nt) >= 40 and nt in nplain
        if not present and raw:
            words = re.findall(r"\w+", raw)
            if len(words) >= 8:
                phrase = " ".join(words[:8])
                pn = norm(phrase)
                if pn and not any(pn in en for en in canon_only):
                    present = bool(re.search(re.escape(phrase), plain, re.I))
        if not present:
            continue
        window = plain
        snippet = raw[:60] if raw else ""
        if snippet:
            idx = plain.lower().find(snippet[:40].lower())
            if idx >= 0:
                window = _windows(plain, idx, idx + len(snippet))
        if _is_historical(window):
            continue
        ident = item.get("id") or item.get("drift_title") or "an entry"
        add(
            f"not_canon {item.get('status') or 'non-canon'} wording for {ident} "
            f"is presented without being marked archived/held/historical. Do not quote it as canon."
        )

    # 3. Closing-statement count (M-01 class). YAML header has seven anchors; closing has six lines.
    for m in re.finditer(
        r"closing statement.{0,100}(seven|seven things|7 things|\b7\b).{0,60}(may not be removed|that may not)",
        plain,
        re.I | re.S,
    ):
        add("the closing statement has six lines, not seven (seven is the YAML header's non-removable anchors).")

    # 4. Preamble / invocation sentence order (M-02 class).
    inv = next((e for e in entries if e.get("id") == "INVOCATION-OPENING"), None)
    if inv:
        inv_text = inv.get("text") or ""
        # Skip the title line; first body sentence is the bridge, second is "Most attempts..."
        lines = [l.strip() for l in inv_text.splitlines() if l.strip()]
        body_sents = []
        for line in lines[1:]:
            body_sents.extend([s.strip() for s in re.split(r"(?<=[.!?])\s+", line) if s.strip()])
        if len(body_sents) >= 2:
            first_n, second_n = norm(body_sents[0]), norm(body_sents[1])
            for m in re.finditer(r"the first thing the preamble says", plain, re.I):
                window = norm(_windows(plain, m.start(), m.end(), 320))
                if second_n and second_n[:50] in window and (not first_n or first_n[:50] not in window):
                    add("calls the preamble's second sentence its first (it comes right after the bridge).")

    # 5. Directive numbers must match the title in the title slot: "DIR-00N — Title."
    for m in DIR_LINE.finditer(plain):
        num = int(m.group(1))
        got = norm(m.group(2))
        body = norm(m.group(3) or "")
        window = _windows(plain, m.start(), m.end())
        if 74 <= num <= 83:
            if not _is_historical(window):
                add(f"DIR-{num:03d} is a held directive (074-083), not canon, and is not marked held/not-canon.")
            continue
        if num not in by_num:
            if not _is_historical(window):
                add(f"DIR-{num:03d} is not a Cathedral v1.1 canon directive (canon is DIR-000 plus DIR-001–073).")
            continue
        expected = title_of.get(num, "")
        if expected and got and got != expected and expected not in got and got not in expected:
            add(f"DIR-{num:03d} is paired with the title {m.group(2).strip()!r}; canon title is {by_num[num].get('title')!r}.")
        elif got and got in bad_titles and got != expected:
            rec = bad_titles[got]
            add(f"DIR-{num:03d} uses a {rec.get('status') or 'non-canon'} title {m.group(2).strip()!r}; canon title is {by_num[num].get('title')!r}.")
        if body and len(body) >= 40:
            en = _entry_norm(by_num[num])
            if en and _overlap(body, en) < 0.75:
                # might be a not_canon body under the right number
                for item in not_canon_items:
                    if _overlap(body, _entry_norm(item)) >= 0.75:
                        if not _is_historical(window):
                            add(
                                f"DIR-{num:03d} body matches {item.get('status')} wording, not Cathedral v1.1."
                            )
                        break

    # 6. Blockquotes, <pre> (verbatim YAML / closing / call), and typographic quotes
    #    presented as canon must match an entry.
    chunks = []  # (quoted plain text, context window from the same string)
    for m in BLOCK.finditer(text):
        qplain = _plain(m.group(2))
        window = _plain(text[max(0, m.start() - 200): min(len(text), m.end() + 80)])
        chunks.append((qplain, window))
    for m in TYPO_QUOTES.finditer(plain):
        chunks.append((m.group(1), _windows(plain, m.start(), m.end(), 200)))

    for qplain, window in chunks:
        qn = norm(qplain)
        if len(qn) < 50:
            continue
        if _is_historical(window + " " + qplain):
            continue
        matched = any(_overlap(qn, en) >= 0.8 or (en and (qn in en or en in qn)) for _, en in canon_norms if en and len(en) >= 30)
        if matched:
            continue
        near_nc = any(
            (_entry_norm(item) and len(_entry_norm(item)) >= 40 and (_entry_norm(item) in qn or qn in _entry_norm(item) or _overlap(qn, _entry_norm(item)) >= 0.8))
            for item in not_canon_items
        )
        # Only fail long verbatim-looking quotes (pre/blockquote or typographic), not short asides.
        if near_nc:
            add("a quoted passage matches not_canon wording presented as a directive/preamble/invocation/closing line.")
        elif len(qn) >= 120:
            # CSS/nav noise never has these markers; require it to look like canon prose or YAML
            if re.search(r"\b(directive|preamble|invocation|cathedral|sacred|truth gate|hollow state|dir-\d{3}|canonical_title)\b", qplain + " " + window, re.I):
                add("a quoted passage presented as a directive, preamble, invocation or closing line does not match a canon entry after normalization.")

    return findings


def _is_archive_path(fn: str) -> bool:
    """Old copies under archive/ are kept for history; they are not current canon."""
    p = (fn or "").replace("\\", "/").lstrip("./")
    return p.startswith("archive/") or "/archive/" in f"/{p}"


def check_file(path: Path, canon: dict | None = None) -> list[dict]:
    if _is_archive_path(str(path)):
        return []
    return check_text(path.read_text(encoding="utf-8", errors="replace"), str(path), canon)


def check_pr(repo, files, sha=None, get_file=None, canon=None):
    """Check changed content files on a nextxus-blog PR. findings use level 'change'."""
    name = (repo or "").split("/")[-1]
    if name and name != "nextxus-blog":
        return []
    findings = []
    for f in files or []:
        fn = f.get("filename") or ""
        if f.get("status") == "removed":
            continue
        if _is_archive_path(fn):
            continue
        if not fn.lower().endswith(CONTENT_EXT):
            continue
        text = None
        if get_file and sha:
            try:
                text = get_file(repo, fn, sha)
            except Exception:
                text = None
        if not text:
            patch = f.get("patch") or ""
            added = [l[1:] for l in patch.splitlines() if l.startswith("+") and not l.startswith("+++")]
            text = "\n".join(added)
        if text:
            findings.extend(check_text(text, fn, canon))
    return findings


def format_findings(findings: list[dict]) -> str:
    if not findings:
        return "PASS"
    return "FAIL\n" + "\n".join(f"- {f['msg']}" for f in findings)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Federation canon gate")
    ap.add_argument("paths", nargs="+", help="HTML/XML/Markdown files or directories to check")
    ap.add_argument("--json", dest="json_path", help="Path to directive-quotes.json")
    a = ap.parse_args(argv)
    canon = load_canon(Path(a.json_path) if a.json_path else None)
    all_f = []
    for p in a.paths:
        path = Path(p)
        files = (
            sorted(path.rglob("*.html"))
            + sorted(path.rglob("*.xml"))
            + sorted(path.rglob("*.md"))
            + sorted(path.rglob("*.txt"))
            if path.is_dir()
            else [path]
        )
        for f in files:
            hits = check_file(f, canon)
            all_f.extend(hits)
            print(f"{'FAIL' if hits else 'PASS'}  {f}")
            for h in hits:
                print(f"    - {h['msg']}")
    if all_f:
        sys.exit(1)


if __name__ == "__main__":
    main()
