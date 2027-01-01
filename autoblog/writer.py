#!/usr/bin/env python3
"""NextXus daily blog writer (builder side).

Picks a Federation topic, writes a short AI-assisted post from the live source
page, runs the quality gate, and on a pass opens a pull request. It never
commits to main. Merging is the advisor's job (a different AI); see README.

LLM rules (Roger, Dec 6 2026): Federation providers only, never Grok/xAI.
The writer and the claim checker must be DIFFERENT providers.
  - Writer:  the Federation Gatekeeper /ask (MiMo, or a direct MIMO_API_KEY /
             DEEPSEEK_API_KEY secret if set).
  - Checkers: TWO different providers, neither the writer's own, must both
             return a clean PASS (no unsupported claim listed). Default:
             gatekeeper POST /ask pinned to DeepSeek and to Gemini
             (raw=true, no vault text). DeepAI is not used (its text API is
             retired). Any FAIL, or a checker that does not answer,
             fails the gate closed and nothing is published. Optional
             GEMINI_API_KEY / DEEPSEEK_API_KEY repo secrets are used directly
             for that provider. Never Grok.
Secrets are read from the environment only and never printed.
"""
import datetime as dt
import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
AB = ROOT / "autoblog"
POSTS = ROOT / "posts"
TEMPLATE_POST = POSTS / "look-up-in-december.html"
BLOG_BASE = "https://next-xus.net/nextxus-blog/"
GATEKEEPER = os.getenv("GATEKEEPER_URL", "https://federation-gatekeeper.onrender.com")
UA = "Mozilla/5.0 (NextXus-Blog-Writer; +https://next-xus.net/nextxus-blog/)"
CT = ZoneInfo("America/Chicago")

FED_HOSTS = {"next-xus.net", "next-xus.org", "next-xus.info", "next-xus.biz"}
# Third-party hosts allowed in a post (template footer + citations).
ALLOW_HOSTS = {"github.com", "keywebster.gumroad.com"}
FORBIDDEN_TEXT = [
    re.compile(r"(?<![\w-])nextxus\.(?:online|studio|tech|org|help|space|net|info|com|biz)\b", re.I),
    re.compile(r"next-xus\.com", re.I),
    re.compile(r"keywebco\.github\.io", re.I),
    re.compile(r"emergentagent|onrender\.com", re.I),
]
BANNED_MENTION = re.compile(r"\b(?:grok|x\.?ai)\b", re.I)


def has_banned_mention(value):
    """Match Grok, xAI and x.ai in text or nested metadata."""
    if value is None:
        return False
    if isinstance(value, dict):
        return any(has_banned_mention(k) or has_banned_mention(v) for k, v in value.items())
    if isinstance(value, (list, tuple, set)):
        return any(has_banned_mention(v) for v in value)
    return bool(BANNED_MENTION.search(str(value)))


def topic_metadata_mentions_banned_provider(topic):
    """Check published topic metadata, not the unpublished source text."""
    fields = ("id", "url", "description", "summary", "tags", "keywords", "categories",
              "front_matter", "frontmatter", "metadata")
    return (has_banned_mention(topic.get("source_title") or topic.get("label"))
            or any(has_banned_mention(topic.get(k)) for k in fields))


SECRETISH = re.compile(r"(sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{30,})")
# Public legacy site names that Roger ordered swapped to the four next-xus domains.
# Applied to source text before the model sees it, so a draft does not copy them.
LEGACY_SITE = re.compile(
    r"(?<![\w-])(?:https?://)?(?:www\.)?(?:"
    r"nextxus\.(?:online|studio|tech|org|help|space|net|info|com|biz)"
    r"|next-xus\.com"
    r"|keywebco\.github\.io"
    r"|[\w.-]*onrender\.com"
    r"|emergentagent[\w.-]*)(?![\w-])",
    re.I,
)
MIN_WORDS, MAX_WORDS = 380, 720
MIN_WORDS_FLOOR = 200


def source_words(topic):
    return len(re.findall(r"\b\w+\b", topic["source_text"][:SRC_WRITER_CAP]))


def min_words_for(topic):
    """Minimum post length. Normally 380; a short source gets a shorter minimum
    (80% of the source's word count, never below 250) so the writer is not
    pushed to pad a short entry with filler."""
    return min(MIN_WORDS, max(MIN_WORDS_FLOOR, int(source_words(topic) * 0.8)))


def length_plan(topic):
    """(minimum for the gate, target, aim_low, aim_high, writer_floor, ceiling)."""
    lo = min_words_for(topic)
    if lo >= MIN_WORDS:
        return lo, 550, 500, 650, 420, 700
    target = max(lo + 30, min(550, (source_words(topic) // 10) * 10))
    return lo, target, lo + 20, target + 60, lo + 20, 700


def log(msg):
    print(f"[autoblog] {msg}", flush=True)


# ---------------------------------------------------------------- fetching
def fetch(url, timeout=40, data=None, headers=None, method=None):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def status_of(url):
    for attempt in range(3):
        try:
            st, _ = fetch(url, timeout=25)
            return st
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(3)
                continue
            return e.code
        except Exception:
            if attempt < 2:
                time.sleep(3)
                continue
            return 0
    return 0


class TextExtractor(HTMLParser):
    SKIP = {"script", "style", "nav", "footer", "header", "noscript", "svg", "form", "button", "select", "template"}

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.parts = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.depth += 1
        if tag == "title":
            self._in_title = True
        if tag in ("p", "li", "h1", "h2", "h3", "br", "div", "section", "td"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.depth:
            self.depth -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if not self.depth:
            self.parts.append(data)


BOILERPLATE_LINE = re.compile(
    r"^(skip to (main )?content|menu|close|home|back to .{0,40}|buy on \w+|open product page|read more|learn more|"
    r"click here|voice (on|off)|log ?in|sign ?(in|up)|search|loading\W*|copyright.*|all rights reserved.*|[\W_]+)$", re.I)


def _keep_line(l):
    """Keep titles, prices and other short lines; drop empty or boilerplate ones."""
    if len(l) < 3 or BOILERPLATE_LINE.match(l):
        return False
    return bool(re.search(r"[A-Za-z0-9]", l))


def page_text(url):
    st, raw = fetch(url)
    if st != 200:
        raise RuntimeError(f"source {url} returned {st}")
    p = TextExtractor()
    p.feed(raw.decode("utf-8", "replace"))
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.parts))
    lines = [l.strip() for l in text.split("\n")]
    lines = [l for l in lines if _keep_line(l)]
    # Short lines (titles, prices, labels) that repeat 3+ times are page
    # boilerplate (button labels, tab names); drop them. Everything else keeps
    # its place so a description stays right under its title.
    counts = {}
    for l in lines:
        counts[l] = counts.get(l, 0) + 1
    seen, out = set(), []
    for l in lines:
        short = len(l) <= 40
        if short and counts[l] >= 3:
            continue
        if out and out[-1] == l:
            continue  # consecutive duplicate
        if not short:
            if l in seen:
                continue
            seen.add(l)
        out.append(l)
    return p.title.strip(), "\n".join(out)


# ---------------------------------------------------------------- topics
def load_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def pick_topic(cfg, used_ids, kind):
    if kind == "pages":
        pool = [p for p in cfg["pages"] if p["id"] not in used_ids]
        if not pool:  # every page used once: allow a fresh angle on the oldest
            pool = cfg["pages"]
        t = random.choice(pool)
        title, text = page_text(t["url"])
        return {"id": t["id"], "kind": "page", "url": t["url"], "label": t["label"], "source_title": title, "source_text": text}
    # Galactic Library entry
    lib = cfg["library"]
    st, raw = fetch(lib["list"], timeout=60)
    items = json.loads(raw)
    titles = {it.get("n"): it for it in items}
    files = [n for n in json.loads(fetch(lib["revised_files_api"], headers=gh_headers())[1]) if n["name"].startswith("revised-") and n["name"].endswith(".json")]
    random.shuffle(files)
    for f in files[:12]:
        try:
            data = json.loads(fetch(lib["base"] + "data/" + f["name"], timeout=60)[1])
        except Exception:
            continue
        keys = [k for k in data if f"lib-{k}" not in used_ids and isinstance(data[k], dict)]
        random.shuffle(keys)
        for k in keys:
            rv = data[k]
            fields = [str(rv[x]).strip() for x in ("event", "context", "worldview", "significance", "legacy") if rv.get(x)]
            text = "\n".join(fields)
            if len(text) < 700:
                continue
            meta = titles.get(k, {})
            label = meta.get("t") or f"Library entry {k}"
            return {"id": f"lib-{k}", "kind": "library", "url": lib["base"] + "#" + k,
                    "check_url": lib["base"], "label": label, "source_title": f"Galactic Library entry {k}: {label}",
                    "source_text": text, "entry": k, "date_hint": meta.get("d", ""), "region": meta.get("r", "")}
    raise RuntimeError("no unused Galactic Library entry found")


# ---------------------------------------------------------------- LLMs
OPENAI_COMPAT = {
    "mimo": ("https://api.xiaomimimo.com/v1/chat/completions", "mimo-v2.6-flash", "MIMO_API_KEY"),
    "deepseek": ("https://api.deepseek.com/v1/chat/completions", "deepseek-chat", "DEEPSEEK_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-2.5-flash", "GEMINI_API_KEY"),
}
BANNED_PROVIDERS = {"grok", "xai"}


def direct_call(name, system, user, max_tokens=1400, temperature=0.4):
    url, model, env = OPENAI_COMPAT[name]
    key = os.environ.get(env, "")
    if not key:
        raise RuntimeError(f"{env} not set")
    body = json.dumps({"model": model, "temperature": temperature, "max_tokens": max_tokens,
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}).encode()
    st, raw = fetch(url, timeout=120, data=body, method="POST",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    d = json.loads(raw)
    text = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    if not text:
        raise RuntimeError(f"{name}: empty reply")
    return text, f"{name}:{model}"


def gatekeeper_headers():
    """Auth for the gatekeeper's /ask (lockdown live 2026-12-08).

    Why X-GitHub-Actions-Token is sent: federation-gatekeeper app/ask_guard.py
    classifies a caller as ACTIONS only when this header holds the job's own
    ${{ github.token }}. The gatekeeper checks that token with GitHub
    GET /installation/repositories and accepts it only when the repositories
    belong to the Keywebco org. It does not use the token to change the repo.
    A GitHub Actions runner has no Federation Origin/Referer, so without this
    header (and without the optional GATEKEEPER_ASK_KEY secret) the call is
    anonymous and shares the 20-requests-per-hour per-IP cap. The token is
    minted for this job and expires when the job ends. It is never logged.
    """
    h = {}
    key = os.environ.get("GATEKEEPER_ASK_KEY", "").strip()
    if key:
        h["X-Gatekeeper-Key"] = key
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        h["X-GitHub-Actions-Token"] = tok
    return h


def gatekeeper_post_ask(system, user, provider, max_tokens=900, backoff=(12, 12), attempts=3, timeout=200):
    """POST /ask with a pinned provider and no fallback.

    raw=true means the gatekeeper adds no vault text. The named provider
    is the only one tried; a failure does not roll to the next one.
    """
    if provider in BANNED_PROVIDERS:
        raise RuntimeError(f"banned provider {provider}")
    body = json.dumps({
        "q": user,
        "system": system,
        "provider": provider,
        "raw": True,
        "max_tokens": max_tokens,
    }).encode()
    url = GATEKEEPER.rstrip("/") + "/ask"
    last = None
    for attempt in range(attempts):
        try:
            headers = {"Content-Type": "application/json"}
            headers.update(gatekeeper_headers())
            st, raw = fetch(url, timeout=timeout, data=body, method="POST", headers=headers)
            d = json.loads(raw)
            if not d.get("ok"):
                raise RuntimeError(d.get("answer") or d.get("error") or "ok=false")
            ans = (d.get("answer") or "").strip()
            if d.get("sources"):
                raise RuntimeError("gatekeeper attached vault context; refusing")
            if not ans or ans.startswith("(LLM"):
                raise RuntimeError(ans or "empty answer")
            prov = (d.get("provider") or "").lower()
            if prov != provider:
                raise RuntimeError(f"wanted provider {provider}, got {prov or 'none'}")
            if prov in BANNED_PROVIDERS:
                raise RuntimeError(f"banned provider {prov}")
            return ans, f"gatekeeper:{prov}"
        except Exception as e:
            last = e
            log(f"gatekeeper POST {provider} attempt {attempt + 1} failed: {str(e)[:120]}")
            if re.search(r"\bHTTP (401|402|403)\b|\b(401|402|403) (Unauthorized|Payment Required|Forbidden)|^HTTP Error 429", str(e)):
                break  # a payment/key problem or the gatekeeper's own hourly limit does not clear in 20 seconds; save calls
            if attempt < attempts - 1:
                time.sleep(backoff[min(attempt, len(backoff) - 1)])
    raise RuntimeError(f"gatekeeper POST {provider} failed: {last}")


def gatekeeper_call(prompt):
    """Gatekeeper /ask (MiMo -> DeepSeek -> Gemini, no Grok).
    Words are joined with U+2060 so the gatekeeper's vault search matches
    nothing: no private-vault text is ever mixed into a public post."""
    # Every whitespace run becomes U+2060 (word joiner); line breaks become a
    # joined pilcrow. The gatekeeper splits on whitespace, so the whole prompt
    # is one search term that matches no vault file.
    lines = [("\u2060".join(l.split())) for l in prompt.split("\n")]
    q = "\u2060\u00b6\u2060".join(lines)
    # difficulty=hard: the gatekeeper's default chain is free-OpenRouter-first for easy
    # tasks (Dec 10); a blog post must be written by MiMo, then DeepSeek, then Gemini.
    url = GATEKEEPER.rstrip("/") + "/ask?difficulty=hard&q=" + urllib.parse.quote(q)
    last = None
    for attempt in range(3):
        try:
            st, raw = fetch(url, timeout=200, headers=gatekeeper_headers())
            d = json.loads(raw)
            ans = (d.get("answer") or "").strip()
            if d.get("sources"):
                raise RuntimeError("gatekeeper attached vault context; refusing")
            if not ans or ans.startswith("(LLM"):
                raise RuntimeError(ans or "empty answer")
            try:
                prov = json.loads(fetch(GATEKEEPER.rstrip("/") + "/status", timeout=30)[1])["llm"].get("last_provider") or "unknown"
            except Exception:
                prov = "unknown"
            if prov in BANNED_PROVIDERS:
                raise RuntimeError(f"gatekeeper answered with banned provider {prov}")
            return ans.replace("\u2060\u00b6\u2060", "\n").replace("\u2060", " "), f"gatekeeper:{prov}"
        except Exception as e:
            last = e
            log(f"gatekeeper attempt {attempt + 1} failed: {str(e)[:120]}")
            time.sleep(10)
    raise RuntimeError(f"gatekeeper failed: {last}")


CHECKER_MAX_TOKENS = int(os.environ.get("AUTOBLOG_CHECKER_MAX_TOKENS", "2500"))
SRC_WRITER_CAP, SRC_CHECK_CAP = 5000, 8000
WRITER_MAX_TOKENS = int(os.environ.get("AUTOBLOG_WRITER_MAX_TOKENS", "4000"))


def writer_call(system, user):
    """Writer model call.

    MiMo (mimo-v2.6-flash) is a reasoning model: its hidden reasoning counts
    against max_tokens. The gatekeeper's GET /ask always sends max_tokens=1024,
    so MiMo used most of that budget thinking and returned either a cut-off
    draft (the 254-280 word failures) or no text at all (gatekeeper logs
    "Provider failed: mimo empty reply" while MiMo itself answered HTTP 200).
    POST /ask lets the caller set max_tokens (up to 4000) and pins MiMo with
    raw=true, so no vault text is mixed in. Tested 2026-12-08: same prompt,
    1024 tokens -> 18 words; 4000 tokens -> 538 words.
    """
    for name in ("mimo", "deepseek"):
        if os.environ.get(OPENAI_COMPAT[name][2]):
            return direct_call(name, system, user, max_tokens=WRITER_MAX_TOKENS, temperature=0.6)
    try:
        return gatekeeper_post_ask(system, user, "mimo", max_tokens=WRITER_MAX_TOKENS, backoff=(15, 30))
    except Exception as e:
        log(f"writer POST mimo failed ({str(e)[:120]}); trying the GET /ask chain")
    return gatekeeper_call(system + "\n\n" + user + "\n\n(The prompt uses \u00b6 for line breaks. Answer with normal line breaks.)")


def writer_provider(writer_model):
    return writer_model.split(":")[1] if writer_model.startswith("gatekeeper:") else writer_model.split(":")[0]


def required_checkers(writer_model):
    """Eligible checker providers, best first: DeepSeek, Gemini, OpenRouter (free
    models only, added 2026-12-10 once the gatekeeper is deployed with it), never the
    writer's own provider and never Grok. (DeepAI was dropped 2026-12-10: its
    text API is retired and the gatekeeper no longer offers it.) claim_check needs TWO of them to
    answer PASS; a provider that is unavailable is skipped for the next one."""
    wprov = writer_provider(writer_model)
    return [p for p in ("deepseek", "gemini", "openrouter") if p != wprov and p not in BANNED_PROVIDERS]


def checker_call_one(provider, system, user):
    """One checker, one provider, no fallback to any other provider."""
    if provider in OPENAI_COMPAT and os.environ.get(OPENAI_COMPAT[provider][2]):
        try:
            return direct_call(provider, system, user, max_tokens=900, temperature=0.0)
        except Exception as e:
            log(f"direct checker {provider} failed ({str(e)[:80]}); trying gatekeeper {provider}")
    if provider == "openrouter":
        # up to three free models behind one call, each allowed 70 s by the gatekeeper
        return gatekeeper_post_ask(system, user, provider, max_tokens=CHECKER_MAX_TOKENS, backoff=(20, 40), attempts=2, timeout=250)
    return gatekeeper_post_ask(system, user, provider, max_tokens=CHECKER_MAX_TOKENS, backoff=(20, 40))


# ---------------------------------------------------------------- writing
WRITER_SYSTEM = (
    "You write short, warm, plain-language blog posts for the NextXus HumanCodex Federation blog. "
    "Rules: use ONLY facts found in the SOURCE TEXT. Never invent numbers, dates, names, quotes or features. "
    "If the source is unclear, say less. No hype. No links or URLs. No markdown except '## ' headings. "
    "Spell the project 'Next-Xus' when naming it in new prose. Do not mention Grok, xAI or Emergent. Never use the label 'Living Library'; call the library the Galactic Library."
)


def _clean_labels(text):
    """Undo common model decoration around the format labels.

    Models often answer "**TITLE:** x", "## TITLE: x", "Title: x" or
    "BODY: first paragraph" on one line. The content rules are unchanged;
    only the label markup is normalized so a good draft is not thrown away.
    """
    t = (text or "").replace("\r\n", "\n").strip()
    t = re.sub(r"^```[a-zA-Z]*\n|\n```\s*$", "", t)
    t = re.sub(r"(?im)^[ \t]*[#>*_ ]*(TITLE|SUMMARY|BODY)[*_ ]*:[*_]*[ \t]*",
               lambda m: m.group(1).upper() + ": ", t)
    # "BODY: text on the same line" -> "BODY:\ntext"
    t = re.sub(r"(?m)^BODY: +(\S)", r"BODY:\n\1", t)
    t = re.sub(r"(?m)^BODY: *$", "BODY:", t)
    return t


def parse_draft(text):
    t = _clean_labels(text)
    m_t = re.search(r"^TITLE:\s*(.+)$", t, re.M)
    m_s = re.search(r"^SUMMARY:\s*(.+)$", t, re.M)
    m_b = re.search(r"^BODY:\s*\n(.*)$", t, re.S | re.M)
    if m_t and m_s and not m_b:
        # Some replies drop the BODY: label and simply continue after the
        # SUMMARY line. Take the text after it as the body; every gate check
        # (length, numbers, cut-off, claim check) still applies to it.
        m_b = re.search(r"^SUMMARY:[^\n]*\n\s*(\S.*)$", t, re.S | re.M)
    return m_t, m_s, m_b


def format_hint(text):
    """Short, safe description of a reply that failed the format, for the log
    and issue #10. Public draft text only; anything secret-shaped is masked."""
    t = text or ""
    labels = [l for l in ("TITLE", "SUMMARY", "BODY") if re.search(rf"(?im)^\W*{l}\W*:", t)]
    head = SECRETISH.sub("[masked]", " ".join(t.split())[:120])
    return f"{word_count(t)} words, labels found: {','.join(labels) or 'none'}, starts: {head!r}"


def write_post(topic):
    src = topic["source_text"][:SRC_WRITER_CAP]
    kind_note = ("The source is a poem with a researched description. Retell the history plainly for a general reader. "
                 "Where the source says historians disagree, say so.") if topic["kind"] == "library" else \
                ("Explain plainly what the source page offers. Say who it helps or how to try it only if the source says so.")
    kind_note += (" Paraphrase and summarize ONLY what the source states. No reflection, lessons, morals, "
                  "generalizations, or commentary on what it means (never write things like 'it is easy to read the "
                  "night as...', 'a plain lesson', 'reminds us', 'teaches us'). No framing, background or scene-setting "
                  "that is not in the source (for example 'The roots of the clash lay in...'). Do not describe or "
                  "introduce the source itself (never 'this text is an entry titled', 'the source says', 'this page is'), "
                  "do not say what series, library or site it belongs to, and give no prices, counts or numbers that are "
                  "not written in the source. Do not make statements about what is NOT on the page or what the reader will "
                  "feel or find. A short closing that restates one point from the source is fine.")
    plan = length_plan(topic)
    user = (f"TOPIC: {topic['label']}\n{kind_note}\n"
            "Work in two steps. STEP 1: under the label FACTS:, list 6 to 10 key facts copied or closely paraphrased "
            "from the SOURCE TEXT, one per line starting with '- '. STEP 2: write the post using ONLY those facts and "
            "wording from the source; every sentence must trace back to a listed fact. "
            f"Write about {plan[1]} words. Aim for {plan[2]} to {plan[3]} words. Do not write fewer than {plan[4]} words, "
            f"and do not write more than {plan[5]} words. Develop each fact in plain sentences "
            "instead of stopping early, but never add filler: if the source is short, a shorter post is right. Output EXACTLY this format:\n"
            "FACTS:\n- <fact>\n- <fact>\nTITLE: <title under 80 characters>\nSUMMARY: <one sentence under 200 characters>\nBODY:\n<paragraphs, optional ## headings>\n\n"
            f"SOURCE TEXT:\n{src}")
    text, model = writer_call(WRITER_SYSTEM, user)
    m_t, m_s, m_b = parse_draft(text)
    if not (m_t and m_s and m_b):
        raise RuntimeError(f"writer output did not follow the format ({model}, {format_hint(text)})")
    title = m_t.group(1).strip().strip('"*# ')
    summary = m_s.group(1).strip().strip('"* ')
    body = m_b.group(1).strip()
    body = re.sub(r"https?://\S+", "", body)  # links are added by the writer script only
    facts = extract_facts(text)
    if facts:
        log(f"writer listed {len(facts)} facts; {facts_grounded(facts, topic['source_text'])}% found in the source (list not published)")
    else:
        log("writer returned no FACTS list")
    return title, summary, body, model


def extract_facts(text):
    """The unpublished FACTS list: lines starting '- ' between FACTS: and TITLE:."""
    m = re.search(r"(?im)^[#*_ ]*FACTS[*_ ]*:[*_]*[ \t]*\n(.*?)(?=^[#*_ ]*TITLE[*_ ]*:)", text or "", re.S | re.M)
    if not m:
        return []
    return [re.sub(r"^[-*\u2022\s]+", "", l).strip() for l in m.group(1).splitlines() if l.strip().startswith(("-", "*", "\u2022"))]


def facts_grounded(facts, source):
    """Percent of listed facts whose content words (5+ letters) are 80%+ present in the source. Logged only."""
    src = set(re.findall(r"[a-z0-9']+", (source or "").lower()))
    ok = 0
    for f in facts:
        words = [w for w in re.findall(r"[a-z0-9']+", f.lower()) if len(w) >= 5]
        if not words or sum(w in src for w in words) / len(words) >= 0.8:
            ok += 1
    return round(100 * ok / max(1, len(facts)))


def word_count(body):
    return len(re.findall(r"\b\w+\b", body or ""))


def expand_post(topic, title, summary, body, writer_model):
    """One expansion pass when the draft is under the minimum (380 words, less for a short source; see min_words_for).

    Uses the same writer provider. Does not invent facts: the prompt says
    to add only material that is in the source.
    """
    src = topic["source_text"][:SRC_WRITER_CAP]
    plan = length_plan(topic)
    user = (
        f"TOPIC: {topic['label']}\n"
        f"The draft below is {word_count(body)} words. Expand it to about {plan[1]} words "
        f"(at least {plan[4]}, no more than {plan[5]}). Keep the same title and summary. "
        "Add detail only from the SOURCE TEXT. Do not invent numbers, dates, names, quotes or features. "
        "Do not describe or introduce the source itself, and do not add counts or prices that are not written in it. "
        "No reflection, lessons, morals or commentary on meaning. "
        "No links or URLs. No markdown except '## ' headings. End on a complete sentence.\n"
        "Output EXACTLY this format:\n"
        "TITLE: <title>\nSUMMARY: <summary>\nBODY:\n<paragraphs>\n\n"
        f"DRAFT BODY:\n{body}\n\nSOURCE TEXT:\n{src}"
    )
    text, model = writer_call(WRITER_SYSTEM, user)
    m_t, m_s, m_b = parse_draft(text)
    if not (m_t and m_b):
        log(f"expand pass did not follow the format ({model}, {format_hint(text)}); keeping the short draft")
        return title, summary, body, writer_model
    new_title = m_t.group(1).strip().strip('"*# ') or title
    new_summary = (m_s.group(1).strip().strip('"* ') if m_s else summary) or summary
    new_body = re.sub(r"https?://\S+", "", m_b.group(1).strip())
    if word_count(new_body) <= word_count(body):
        log(f"expand pass did not grow the draft ({word_count(body)} -> {word_count(new_body)} words); keeping original")
        return title, summary, body, writer_model
    log(f"expand pass: {word_count(body)} -> {word_count(new_body)} words ({model})")
    return new_title, new_summary, new_body, model


def quick_problems(title, summary, body, topic):
    """The deterministic checks, so one repair pass can be tried before the gate."""
    out = []
    date_ct = dt.datetime.now(CT).strftime("%Y-%m-%d")
    nums = numbers_unsupported(f"{title}\n{summary}\n{body}", topic["source_text"][:SRC_CHECK_CAP], date_ct)
    if nums:
        out.append("These numbers are NOT in the source text, so every sentence using them must be removed or "
                   "reworded without them: " + ", ".join(nums[:15]))
    if re.search(r"\b(the|this) source\b", f"{title} {summary} {body}", re.I):
        out.append("Do not write 'the source' or 'this source'; just state the facts.")
    mor = moralizing_phrases(f"{title}\n{summary}\n{body}", topic["source_text"])
    if mor:
        out.append("Remove every reflective, moralising or generalizing sentence (no lessons, morals, 'it is easy to...', "
                   "'reminds us'); keep only sentences that restate the source. Found: " + "; ".join(mor[:8]))
    count = word_count(body)
    if count > MAX_WORDS:
        plan = length_plan(topic)
        out.append(f"The body is {count} words; the maximum is {MAX_WORDS}. Shorten it to about "
                   f"{plan[2]} to {plan[3]} words by removing repetition and less important detail.")
    if has_banned_mention([title, summary]):
        out.append("Remove every mention of Grok or xAI from the title, summary and body.")
    elif BANNED_MENTION.search(body):
        out.append("Remove every body sentence that mentions Grok or xAI.")
    if not ends_cleanly(body):
        out.append("The draft is cut off. It must end on a complete sentence.")
    return out


def repair_post(topic, title, summary, body, problems, writer_model):
    """One rewrite pass that fixes the listed problems. Adds nothing new:
    only source material may stay. Returns the original draft if the reply is unusable."""
    src = topic["source_text"][:SRC_WRITER_CAP]
    user = (
        f"TOPIC: {topic['label']}\nFix the DRAFT below. Problems found by the checker:\n- " + "\n- ".join(problems) + "\n"
        "Keep only what the SOURCE TEXT supports. Do not add numbers, dates, names or claims from outside the source. "
        f"Keep about {length_plan(topic)[2]} to {length_plan(topic)[3]} words, no links, no markdown except '## ' headings, and end on a complete sentence.\n"
        "Output EXACTLY this format:\nTITLE: <title>\nSUMMARY: <summary>\nBODY:\n<paragraphs>\n\n"
        f"DRAFT TITLE: {title}\nDRAFT SUMMARY: {summary}\nDRAFT BODY:\n{body}\n\nSOURCE TEXT:\n{src}"
    )
    try:
        text, model = writer_call(WRITER_SYSTEM, user)
    except Exception as e:
        log(f"repair pass could not run ({str(e)[:100]}); keeping the draft")
        return title, summary, body, writer_model
    m_t, m_s, m_b = parse_draft(text)
    if not (m_t and m_b):
        log(f"repair pass did not follow the format ({model}); keeping the draft")
        return title, summary, body, writer_model
    new_body = re.sub(r"https?://\S+", "", m_b.group(1).strip())
    log(f"repair pass: {word_count(body)} -> {word_count(new_body)} words ({model})")
    return (m_t.group(1).strip().strip('"*# ') or title,
            (m_s.group(1).strip().strip('"* ') if m_s else summary) or summary, new_body, model)


_DEPENDENT_START = re.compile(
    r'["\u201c\u2018\']?(?:he|she|it|they|him|her|them|his|its|their|this|that|these|those|'
    r'however|but|and|or|so|then|thus|therefore|also|later|afterward|afterwards|instead|'
    r'such|both|neither|nor|yet|finally|subsequently|consequently)\b', re.I)
_ABBREVIATION = re.compile(
    r'(?:\b(?:Mr|Mrs|Ms|Dr|Prof|St|Jr|Sr|vs|etc|No|Mt|Gen|Gov|Sen|Rep|Rev|Col|Capt|Lt)|'
    r'\b[A-Z])\.$')


def _sentences(text):
    """Split one paragraph into complete sentences, keeping common abbreviations together."""
    text = " ".join(text.split())
    parts, start = [], 0
    for m in re.finditer(r'[.!?]+["\u201d\u2019\')\]]*\s+', text):
        nxt = text[m.end():m.end() + 1]
        if not nxt or not (nxt.isupper() or nxt.isdigit() or nxt in '"\u201c('):
            continue
        part = text[start:m.end()].strip()
        if _ABBREVIATION.search(part):
            continue
        parts.append(part)
        start = m.end()
    if text[start:].strip():
        parts.append(text[start:].strip())
    return parts


def prune_draft(topic, title, summary, body):
    """No-call fallback after the one repair pass. Delete whole body sentences
    that carry unsupported numbers or Grok/xAI, and shorten an overlong body.
    Never adds or rewrites text. The full gate, including two claim checkers,
    still runs on the result."""
    if not ends_cleanly(body):
        return body  # do not hide a cut-off draft by deleting its ending
    source = topic["source_text"][:SRC_CHECK_CAP]
    date_ct = dt.datetime.now(CT).strftime("%Y-%m-%d")

    def bad(text):
        return bool(numbers_unsupported(text, source, date_ct)
                    or BANNED_MENTION.search(text))

    blocks = []
    for block in re.split(r"\n\s*\n", body.strip()):
        block = block.strip()
        if not block:
            continue
        heading, rest = None, block
        if block.startswith("## "):
            heading, _, rest = block.partition("\n")
        blocks.append([heading, _sentences(rest) if rest.strip() else []])
    original_words = word_count(body)

    def render_blocks(bs):
        out = []
        for heading, sentences, emptied in bs:
            if emptied:
                continue
            text = " ".join(sentences)
            if heading is not None:
                out.append(heading + ("\n" + text if text else ""))
            elif text:
                out.append(text)
        return "\n\n".join(out)

    def finish(new):
        balanced_before = (body.count('"') % 2 == 0, body.count("\u201c") == body.count("\u201d"))
        balanced_after = (new.count('"') % 2 == 0, new.count("\u201c") == new.count("\u201d"))
        if any(a and not b for a, b in zip(balanced_before, balanced_after)):
            return None
        if word_count(new) < min_words_for(topic) or not ends_cleanly(new):
            return None
        return new

    return_body = body
    if bad(body):
        # If the title or summary is itself unsupported, deleting body text
        # cannot make the post pass; leave the draft for the gate to reject.
        if not bad(f"{title}\n{summary}") and not topic_metadata_mentions_banned_provider(topic):
            kept, safe = [], True
            deleted_previous = False
            for heading, sentences in blocks:
                new_heading = heading
                if heading is not None and bad(heading):
                    new_heading = None
                new_sents = []
                for sent in sentences:
                    if bad(sent):
                        deleted_previous = True
                        continue
                    if deleted_previous and _DEPENDENT_START.match(sent):
                        safe = False
                    deleted_previous = False
                    new_sents.append(sent)
                kept.append([new_heading, new_sents, bool(sentences) and not new_sents])
            candidate = finish(render_blocks(kept)) if safe else None
            if (candidate is not None and not bad(candidate)
                    and original_words - word_count(candidate) <= max(1, int(original_words * 0.25))):
                log(f"removed unsupported body text: {original_words} -> {word_count(candidate)} words")
                return_body = candidate
            else:
                log("unsupported body text could not be removed safely; keeping the draft for the gate")

    if word_count(return_body) > MAX_WORDS:
        # Re-read the body in case unsupported sentences were removed above.
        blocks = []
        for block in re.split(r"\n\s*\n", return_body.strip()):
            heading, rest = None, block.strip()
            if rest.startswith("## "):
                heading, _, rest = rest.partition("\n")
            blocks.append([heading, _sentences(rest) if rest.strip() else []])
        # Remove complete sentences from the end, preserving the opening.
        items = [[h, list(ss), False] for h, ss in blocks]
        while items and word_count(render_blocks(items)) > MAX_WORDS:
            if not items[-1][1]:
                items.pop()
                continue
            items[-1][1].pop()
            if not items[-1][1]:
                items.pop()
        candidate = finish(render_blocks(items))
        if candidate is not None and word_count(candidate) <= MAX_WORDS:
            log(f"shortened overlong body: {word_count(return_body)} -> {word_count(candidate)} words")
            return_body = candidate
    return return_body


def slugify(s):
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:70].rstrip("-") or "post"


def body_to_html(body):
    out = []
    for block in re.split(r"\n\s*\n", body):
        block = block.strip()
        if not block:
            continue
        if block.startswith("## "):
            first, _, rest = block.partition("\n")
            out.append(f"<h2>{html.escape(first[3:].strip().strip('*'))}</h2>")
            if rest.strip():
                rest = re.sub(r"\*\*(.+?)\*\*", r"\1", rest.strip())
                out.append(f"<p>{html.escape(' '.join(rest.split()))}</p>")
        else:
            block = re.sub(r"\*\*(.+?)\*\*", r"\1", block)
            out.append(f"<p>{html.escape(' '.join(block.split()))}</p>")
    return "\n".join(out)


def render(topic, title, summary, body, slug, date_ct, writer_model):
    tpl = TEMPLATE_POST.read_text(encoding="utf-8")
    head, rest = tpl.split('<main id="main">', 1)
    _, tail = rest.split("</main>", 1)
    canon = f"{BLOG_BASE}posts/{slug}.html"
    t_esc, s_esc = html.escape(title, quote=True), html.escape(summary, quote=True)
    head = re.sub(r"<title>.*?</title>", f"<title>{t_esc} — NextXus Blog</title>", head, flags=re.S)
    head = re.sub(r'<meta name="description" content="[^"]*"\s*/>', f'<meta name="description" content="{s_esc}"/>', head)
    head = re.sub(r'\s*<meta name="keywords" content="[^"]*"\s*/>', "", head)
    head = re.sub(r'<meta name="robots" content="[^"]*"\s*/>', '<meta name="robots" content="index,follow"/>', head)
    head = re.sub(r'<link rel="canonical" href="[^"]*"\s*/>', f'<link rel="canonical" href="{canon}"/>', head)
    head = re.sub(r'<meta property="og:title" content="[^"]*"\s*/>', f'<meta property="og:title" content="{t_esc} — NextXus Blog"/>', head)
    head = re.sub(r'<meta property="og:description" content="[^"]*"\s*/>', f'<meta property="og:description" content="{s_esc}"/>', head)
    head = re.sub(r'<meta property="og:url" content="[^"]*"\s*/>', f'<meta property="og:url" content="{canon}"/>', head)
    series = "From the Galactic Library" if topic["kind"] == "library" else "Federation Tour"
    src_label = html.escape(topic["source_title"] or topic["label"])
    main = (
        f'<main id="main">\n<p class="series">{series}</p>\n<h1>{t_esc}</h1>\n'
        f'<p class="post-meta"><time datetime="{date_ct}">{date_ct}</time> &middot; {series} &middot; AI-assisted</p>\n'
        f'<p class="lead">{s_esc}</p>\n{body_to_html(body)}\n'
        f'<p><strong>Source:</strong> <a href="{html.escape(topic["url"], quote=True)}">{src_label}</a></p>\n'
        '<p class="post-meta">AI-assisted post. A Federation AI wrote it from the source page above; a different AI '
        'checked every claim against that page, and every link was tested before it went live.</p>\n'
        f'<!-- autoblog: topic={topic["id"]} writer={writer_model} -->\n'
        '<p><a href="../index.html">&larr; Back to the Next-Xus Blog</a></p>\n</main>'
    )
    return head + main + tail


# ---------------------------------------------------------------- gate
CHECK_SYSTEM = (
    "You are a strict fact checker for a public blog. Compare the POST with the SOURCE TEXT. "
    "Every number, price, count, date, title-to-description pairing (which item has which description), "
    "named person, product or place, quote and feature in the POST must be directly and literally supported by the SOURCE TEXT. "
    "Check each one against the source; do not assume. If an item is described with words the source gives to a different item, that is UNSUPPORTED. "
    "If the POST states a total or a count (for example 'two cost $5') recount it from the source; a wrong or uncheckable count is UNSUPPORTED. "
    "Claims about what the source page, series, library or site is, who it is for, or what it is called are UNSUPPORTED unless the source says so. "
    "Anything not literally supported is UNSUPPORTED. The spellings Next-Xus and NextXus are the same name. "
    "Next-Xus (with the hyphen) is the required spelling of the Federation name; it is correct and must never be listed. "
    "Also check spelling: list a word as UNSUPPORTED only if it is a clear typo or wrong word form of an ordinary English word "
    "(for example 'outliven' where 'outlived' is meant, or 'teh') and that word does NOT appear in the SOURCE TEXT. "
    "Any word or spelling that appears in the SOURCE TEXT is correct, even if unusual (for example 'corvee'). "
    "List only things that are actually wrong; never list an item you also call supported or 'no issue'. "
    "The only things you may accept without a source line are plain connective wording and an invitation to read or visit. "
    "Answer in this format only:\nVERDICT: PASS or VERDICT: FAIL\nUNSUPPORTED:\n- <claim> (one per line, or 'none')\n"
    "Use VERDICT: PASS only if UNSUPPORTED is 'none'."
)


def parse_verdict(text):
    """True only for 'VERDICT: PASS' with an UNSUPPORTED list that is empty or 'none'."""
    t = text or ""
    v = re.search(r"VERDICT:\s*\**\s*(PASS|FAIL)", t, re.I)
    if not v or v.group(1).upper() != "PASS":
        return False
    u = re.search(r"UNSUPPORTED:\s*(.*)$", t, re.I | re.S)
    if not u:
        return False  # a PASS must carry an explicit UNSUPPORTED list ('none')
    items = [re.sub(r"^[-*\u2022\s]+", "", l).strip() for l in (u.group(1) if u else "").splitlines()]
    items = [i for i in items if i]
    return all(re.fullmatch(r"\W*none\W*(\(.*\))?\W*", i, re.I) for i in items)


def unsupported_items(text):
    """The claims a checker listed under UNSUPPORTED (empty when it says 'none')."""
    u = re.search(r"UNSUPPORTED:\s*(.*)$", text or "", re.I | re.S)
    items = [re.sub(r"^[-*\u2022\s]+", "", l).strip() for l in (u.group(1) if u else "").splitlines()]
    return [i for i in items if i and not re.fullmatch(r"\W*none\W*(\(.*\))?\W*", i, re.I)]


NOISE_ITEM = re.compile(r"\bno (issue|problem)\b|\bclaim as stated is supported\b", re.I)
SPELLING_ITEM = re.compile(r"misspell|spelling|typo|non-?standard|non-?existent word|wrong word", re.I)


def clean_items(items, source):
    """Drop checker items that are not real objections: lines the checker itself
    calls 'no issue' or 'supported', complaints about the required Next-Xus
    spelling, and spelling flags on a word the source itself contains."""
    src_words = set(re.findall(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)?", (source or "").lower()))
    out = []
    for it in items:
        low = it.lower()
        if NOISE_ITEM.search(it):
            continue
        if re.search(r"next-?xus", low) and re.search(r"spell|hyphen", low):
            continue
        if SPELLING_ITEM.search(it):
            quoted = re.findall(r"['\"\u2018\u201c]([^'\"\u2019\u201d]{2,30})['\"\u2019\u201d]", it)
            first = re.findall(r"[^\W\d_]+", low)[:1]
            words = [w for q in quoted[:1] for w in re.findall(r"[^\W\d_]+", q.lower())] or first
            if words and all(w in src_words for w in words):
                continue
        out.append(it)
    return out


def judge_verdict(text, source):
    """(ok, items): parse_verdict, except a FAIL whose every listed item is noise
    (see clean_items) counts as a PASS. A FAIL with no listed items stays a FAIL."""
    raw = unsupported_items(text)
    items = clean_items(raw, source)
    if parse_verdict(text):
        return True, []
    v = re.search(r"VERDICT:\s*\**\s*(PASS|FAIL)", text or "", re.I)
    if v and v.group(1).upper() == "FAIL" and raw and not items:
        return True, []
    if v and v.group(1).upper() == "PASS" and not items:
        return True, []
    return False, items


def claim_check(topic, title, summary, body, writer_model, need_two_answers=False):
    """Two different non-writer providers must both return a clean PASS.

    Providers are tried in order (DeepSeek, Gemini, OpenRouter). A checker that is
    unavailable after its own retries (429, 503, empty reply) is skipped and the
    next provider is tried. Any FAIL ends the check at once, unless
    need_two_answers is set: then the next provider is still asked, so a
    disagreement (one PASS, one FAIL) can be told apart from two FAILs.
    The gate fails closed unless two providers have answered PASS.
    """
    src = topic["source_text"][:SRC_CHECK_CAP]
    post = f"TITLE: {title}\nSUMMARY: {summary}\n{body}"
    user = f"SOURCE TEXT:\n{src}\n\nPOST:\n{post}"
    models, reports, skipped, verdicts = [], [], [], []
    for prov in required_checkers(writer_model):
        try:
            text, model = checker_call_one(prov, CHECK_SYSTEM, user)
        except Exception as e:
            skipped.append(f"{prov}: {str(e)[:100]}")
            log(f"claim checker {prov} unavailable; trying the next provider")
            continue
        ok, items = judge_verdict(text, src)
        models.append(model)
        verdicts.append({"provider": prov, "model": model, "ok": ok, "items": items})
        reports.append(f"[{model}] " + text.strip()[:700])
        if not ok and not need_two_answers:
            return False, "+".join(models), "\n\n".join(reports)[:1500]
        if len(verdicts) == 2:
            break
    passes = sum(1 for v in verdicts if v["ok"])
    all_ok = len(verdicts) == 2 and passes == 2
    detail = {"verdicts": verdicts, "skipped": skipped, "passes": passes,
              "disagreement": need_two_answers and len(verdicts) == 2 and passes == 1
              and any(v["items"] for v in verdicts if not v["ok"])}
    claim_check.last_detail = detail
    if not all_ok and passes < len(verdicts):
        return False, "+".join(models), "\n\n".join(reports)[:1500]
    if not all_ok:
        raise RuntimeError("claim check failed closed; fewer than two checkers answered PASS"
                           + (" (unavailable: " + "; ".join(skipped) + ")" if skipped else ""))
    return True, "+".join(models), "\n\n".join(reports)[:1500]


def flagged_claims(detail):
    out = []
    for v in (detail or {}).get("verdicts", []):
        if not v["ok"]:
            out += v["items"]
    return out


# ---------------------------------------------------------------- deterministic checks
NUM_WORDS = {
    "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13", "fourteen": "14", "fifteen": "15",
    "sixteen": "16", "seventeen": "17", "eighteen": "18", "nineteen": "19", "twenty": "20", "thirty": "30",
    "forty": "40", "fifty": "50", "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90",
    "hundred": "100", "thousand": "1000", "million": "1000000", "billion": "1000000000",
}
NUM_RE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")


def _norm_num(tok):
    return tok.replace(",", "").rstrip(".")


# Spelled-out numbers and years, e.g. "two hundred", "two hundred and nine",
# "two oh nine" (209 BCE, Galactic Library 1237), "nineteen forty-five".
_NW_UNITS = {"zero": 0, "oh": 0, "o": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
             "six": 6, "seven": 7, "eight": 8, "nine": 9}
_NW_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
             "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_NW_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
            "eighty": 80, "ninety": 90}
_NW_SCALES = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9}
_NW_ALL = set(_NW_UNITS) | set(_NW_TEENS) | set(_NW_TENS) | set(_NW_SCALES)
_NW_RUN = re.compile(r"\b(?:" + "|".join(sorted(_NW_ALL | {"and"}, key=len, reverse=True)) + r")\b(?:[\s-]+\b(?:"
                     + "|".join(sorted(_NW_ALL | {"and"}, key=len, reverse=True)) + r")\b)*", re.I)


_NW_SMALL = set(_NW_UNITS) | set(_NW_TEENS) | set(_NW_TENS)
_NW_MULT = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9}


def _nw_valid_cardinal(ws):
    """True if the words form one ordinary number in English order:
    (thousands/millions) (hundreds) (tens + unit | teen | unit)."""
    i, n = 0, len(ws)

    def small(i):  # tens+unit | teen | unit
        if i < n and ws[i] in _NW_TENS:
            i += 1
            if i < n and ws[i] in _NW_UNITS and ws[i] not in ("oh", "o", "zero"):
                i += 1
            return i
        if i < n and (ws[i] in _NW_TEENS or ws[i] in _NW_UNITS):
            return i + 1
        return i
    # big scales
    while True:
        j = small(i)
        if j < n and ws[j] in ("thousand", "million", "billion"):
            if j == i:
                return False
            i = j + 1
            continue
        break
    j = small(i)
    if j < n and ws[j] == "hundred":
        if j == i:
            return False
        i = j + 1
        i = small(i)
    elif j > i:
        i = j
    return i == n and n > 0


def _nw_add(ws):
    total, cur = 0, 0
    for w in ws:
        if w in _NW_UNITS:
            cur += _NW_UNITS[w]
        elif w in _NW_TEENS:
            cur += _NW_TEENS[w]
        elif w in _NW_TENS:
            cur += _NW_TENS[w]
        elif w == "hundred":
            cur = (cur or 1) * 100
        else:
            total += (cur or 1) * _NW_MULT[w]
            cur = 0
    return total + cur


def _nw_readings(words):
    """Values a run of number words (no 'and') can stand for.
    'two hundred nine' {209}; 'two oh nine' {209}; 'nineteen forty five' {1945};
    'twenty two' {22}; 'twenty twenty six' {2026}."""
    out = set()
    if not words or words == ["o"]:
        return out
    has_oh = any(w in ("oh", "o") for w in words)
    if not has_oh and _nw_valid_cardinal(words):
        out.add(str(_nw_add(words)))
        return out
    if has_oh:
        # digit-by-digit with 'oh' = 0: 'two oh nine' = 209, 'nineteen oh five' = 1905
        parts, cur = [], []
        for w in words:
            if w in ("oh", "o", "zero"):
                if cur:
                    parts.append(str(_nw_add(cur)))
                parts.append("0")
                cur = []
                continue
            if cur and w in _NW_SMALL and cur[-1] in _NW_SMALL and not (
                    cur[-1] in _NW_TENS and w in _NW_UNITS):
                parts.append(str(_nw_add(cur)))
                cur = []
            cur.append(w)
        if cur:
            parts.append(str(_nw_add(cur)))
        if len(parts[0]) >= 2:
            digits = parts[0] + "".join(x[-1] for x in parts[1:])
        else:
            digits = "".join(parts)
        return {str(int(digits))}
    # spoken year in two halves: 'nineteen | forty five', 'twenty | twenty six'
    for k in range(1, len(words)):
            a, b = words[:k], words[k:]
            if _nw_valid_cardinal(a) and _nw_valid_cardinal(b):
                va, vb = _nw_add(a), _nw_add(b)
                if 1 <= va <= 99 and 0 <= vb <= 99:
                    out.add(str(int(f"{va}{vb:02d}")))
    return out


def spelled_numbers(text):
    """Digit strings for every spelled-out number or year in `text`."""
    out = set()
    for m in _NW_RUN.finditer(text or ""):
        words = [w.lower() for w in re.findall(r"[A-Za-z]+", m.group(0))]
        groups, g = [], []
        for w in words:
            if w == "and":
                if g:
                    groups.append(g)
                g = []
            else:
                g.append(w)
        if g:
            groups.append(g)
        groups = [g for g in groups if g != ["o"]]
        if len(groups) > 1 and all(_nw_valid_cardinal(x) and not any(w in ("oh", "o") for w in x) for x in groups):
            # 'and' joins one number: 'two hundred and nine' = 209 only
            out.add(str(sum(_nw_add(x) for x in groups)))
            continue
        for grp in groups:
            out |= _nw_readings(grp)
    return out


def numbers_unsupported(text, source, date_ct):
    """Numbers in `text` (digits, and spelled-out counts two and up) that the
    source does not contain. The current year and the post date are allowed.
    'one' is not checked: it is ordinary prose, not a count."""
    allowed = {date_ct[:4], str(int(date_ct[:4]) - 1), str(int(date_ct[5:7])), str(int(date_ct[8:10]))}
    # looser than NUM_RE: "v1.1" or "(3-in-1)" in the source still supply 1.1, 3, 1
    src_digits = {_norm_num(m) for m in re.findall(r"\d[\d,]*(?:\.\d+)?", source)}
    src_words = {w.lower() for w in re.findall(r"[A-Za-z]+", source)}
    # spelled-out numbers and years in the source count as their digit forms
    src_spelled = spelled_numbers(source)
    src_digits |= src_spelled
    text_spelled = spelled_numbers(text)
    missing = []
    for m in NUM_RE.findall(text):
        n = _norm_num(m)
        if n in allowed or n in src_digits:
            continue
        # the source may write the same count as a word (e.g. 3 / three)
        w = next((k for k, v in NUM_WORDS.items() if v == n), None)
        if w and w in src_words:
            continue
        missing.append(n)
    # words inside a spelled-out number ('two hundred') are judged by that
    # number's value below, not one word at a time
    in_phrase = set()
    for m in _NW_RUN.finditer(text):
        if spelled_numbers(m.group(0)):
            in_phrase.update(range(m.start(), m.end()))
    for m in re.finditer(r"[A-Za-z]+", text):
        w = m.group(0)
        lw = w.lower()
        if m.start() in in_phrase and lw != "one":
            continue
        if lw in NUM_WORDS and lw not in src_words and NUM_WORDS[lw] not in src_digits:
            missing.append(w)
    # a spelled-out number in the draft is supported if its value is in the source
    for v in text_spelled:
        if v == "1":
            continue  # 'one' is ordinary prose ('no one'), not checked
        if v not in allowed and v not in src_digits and not any(
                w in src_words for w, d in NUM_WORDS.items() if d == v):
            missing.append(v)
    return sorted(set(missing), key=str.lower)


MORALIZING = [
    r"\ba (plain|simple|clear|quiet|real|hard|useful|good) (lesson|reminder|truth)\b",
    r"\b(reminds?|teaches|taught|tells|shows|reminding) us\b",
    r"\bit is (easy|tempting|natural|fair|worth noting|worth remembering) (to|that)\b",
    r"\beasy to (read|see|say|forget|assume|imagine|mistake)\b",
    r"\bserves? as (a|an) (reminder|lesson|testament|warning)\b",
    r"\bstands? as (a|an) (plain |quiet |lasting )?(lesson|reminder|testament|warning|symbol)\b",
    r"\bworth remembering\b",
    r"\bthe (real|true|deeper|larger|bigger|wider) (lesson|point|meaning|story|question)\b",
    r"\bwe (can|should|must|might) (learn|remember|ask|take)\b",
    r"\blesson (of|from|in) (this|the|that|it)\b",
    r"\b(a|the) moral\b",
    r"\bin the end,? what\b",
    r"\bwhat (it|this|that) (really )?(means|shows|teaches)\b",
    r"\bleaves? (the event|the story|it|us) in an odd place\b",
    r"\bthis (gap|contrast|tension) (is|shows|says)\b",
]
MORALIZING_RX = [re.compile(p, re.I) for p in MORALIZING]


def moralizing_phrases(text, source):
    """Reflective or moralising phrases in `text` that the source does not
    itself contain (a phrase the source uses may be repeated)."""
    low_src = re.sub(r"\s+", " ", (source or "").lower())
    out = []
    for rx in MORALIZING_RX:
        for m in rx.finditer(text or ""):
            phrase = re.sub(r"\s+", " ", m.group(0).lower())
            if phrase not in low_src and phrase not in out:
                out.append(phrase)
    return out


def ends_cleanly(body):
    """False only when the draft looks cut off: its last text line is a bare
    heading, or the last text line does not end with sentence-ending
    punctuation. A heading followed by a complete paragraph is a clean ending
    (a single newline between them does not split the block)."""
    lines = [l.strip() for l in (body or "").splitlines() if l.strip()]
    if not lines:
        return False
    last = re.sub(r"[\s*_]+$", "", lines[-1])
    if last.startswith("#"):
        return False
    return bool(re.search(r"[.!?][\"\'\u201d\u2019)\]]*$", last))


def hyphenate_federation_name(text, source):
    """Write the Federation's name as Next-Xus in generated text. Titles that
    the source itself prints on their own line (book and product titles such as
    'The Immutable HumanCodex NextXus') are left exactly as the source spells them."""
    protected = []
    for line in (source or "").splitlines():
        line = re.sub(r"\s*\$\d[\d.,]*\s*$", "", line.strip())  # drop a trailing price
        if (len(line.split()) >= 3 and len(line) <= 120 and "NextXus" in line
                and not re.search(r"\b(Store|Federation|Blog|Hub|Portal|Network|Home)\b", line)):
            protected.append(line)  # a multi-word title line, not the site or Federation name
    protected.sort(key=len, reverse=True)
    stash = {}
    for i, line in enumerate(protected):
        key = f"\u0001{i}\u0001"
        if line in text:
            text = text.replace(line, key)
            stash[key] = line
    text = re.sub(r"(?<![\w-])Next[Xx]us(?![\w-])", "Next-Xus", text)
    for key, line in stash.items():
        text = text.replace(key, line)
    return text


def date_slug_prefix():
    return dt.datetime.now(CT).strftime("%Y-%m-%d") + "-"


def links_in(page):
    return re.findall(r'href="([^"]+)"', page)


def gate(page_html, title, summary, body, topic, writer_model):
    reasons = []
    words = len(re.findall(r"\b\w+\b", body))
    min_w = min_words_for(topic)
    if not (min_w <= words <= MAX_WORDS):
        reasons.append(f"length {words} words, outside {min_w}-{MAX_WORDS}")
    if not (10 <= len(title) <= 90):
        reasons.append(f"title length {len(title)}")
    if re.search(r"\bDRAFT\b", page_html) or re.search(r"noindex", page_html, re.I):
        reasons.append("DRAFT or noindex present")
    if 'content="index,follow"' not in page_html:
        reasons.append("robots index,follow missing")
    for rx in FORBIDDEN_TEXT:
        m = rx.search(page_html)
        if m:
            reasons.append(f"forbidden domain text: {m.group(0)}")
    # The rendered page includes the title, description, tags and any front matter.
    if (has_banned_mention([title, summary, body, page_html, html.unescape(page_html)])
            or topic_metadata_mentions_banned_provider(topic)):
        reasons.append("mentions Grok/xAI")
    if re.search(r"\b(the|this) source\b", f"{title} {summary} {body}", re.I):
        reasons.append("draft talks about 'the source' instead of the subject")
    mor = moralizing_phrases(f"{title}\n{summary}\n{body}", topic["source_text"])
    if mor:
        reasons.append("reflective or moralising wording not in the source: " + "; ".join(mor[:6]))
    if not ends_cleanly(body):
        reasons.append("draft ends mid-sentence or on a heading (cut off)")
    date_ct = dt.datetime.now(CT).strftime("%Y-%m-%d")
    bad_nums = numbers_unsupported(f"{title}\n{summary}\n{body}", topic["source_text"][:SRC_CHECK_CAP], date_ct)
    if bad_nums:
        reasons.append("numbers not found in the source: " + ", ".join(bad_nums[:12]))
    if SECRETISH.search(page_html):
        reasons.append("secret-like string present")
    try:
        if str(AB) not in sys.path:
            sys.path.insert(0, str(AB))
        import canon_gate
        for finding in canon_gate.check_text(page_html, "post.html"):
            msg = finding["msg"]
            if ": " in msg:
                msg = msg.split(": ", 1)[1]
            reasons.append("canon: " + msg)
    except Exception as e:
        reasons.append(f"canon gate could not run: {e}")
    for href in sorted(set(links_in(page_html))):
        if href.startswith(("#", "mailto:")):
            continue
        url = urllib.parse.urljoin(f"{BLOG_BASE}posts/x.html", href)
        host = urllib.parse.urlparse(url).hostname or ""
        if host not in FED_HOSTS and host not in ALLOW_HOSTS:
            reasons.append(f"link host not allowed: {host}")
            continue
        if url.split("#")[0] == f"{BLOG_BASE}posts/x.html" or url.startswith(f"{BLOG_BASE}posts/{date_slug_prefix()}"):
            continue  # the post's own canonical/og URL goes live with the merge
        st = status_of(url.split("#")[0])
        if st != 200:
            reasons.append(f"link {url} returned {st}")
    checker_model, checker_report = "none", ""
    claim_check.last_detail = {}
    if not reasons:
        try:
            ok, checker_model, checker_report = claim_check(topic, title, summary, body, writer_model, need_two_answers=True)
            if not ok:
                reasons.append("claim check FAILED (unsupported claims)")
        except Exception as e:
            reasons.append(f"claim check could not run: {e}")
    return reasons, checker_model, checker_report, words


# ---------------------------------------------------------------- index/feed
def add_card(index_html, slug, title, summary, date_ct, series):
    card = (f'<li class="card"><p class="meta"><time datetime="{date_ct}">{date_ct}</time> &middot; {html.escape(series)} &middot; AI-assisted</p>'
            f'<h3><a href="posts/{slug}.html">{html.escape(title)}</a></h3><p>{html.escape(summary)}</p></li>\n')
    marker = '<ul class="grid">\n'
    i = index_html.find(marker, index_html.find('id="latest"'))
    if i < 0:
        raise RuntimeError("index.html: Latest posts grid not found")
    i += len(marker)
    return index_html[:i] + card + index_html[i:]


def add_feed_item(feed, slug, title, summary, now_utc):
    rfc = now_utc.strftime("%a, %d %b %Y %H:%M:%S +0000")
    item = (f"  <item>\n    <title>{html.escape(title)}</title>\n    <link>{BLOG_BASE}posts/{slug}.html</link>\n"
            f"    <guid isPermaLink=\"true\">{BLOG_BASE}posts/{slug}.html</guid>\n    <pubDate>{rfc}</pubDate>\n"
            f"    <description>{html.escape(summary)}</description>\n  </item>\n")
    feed = re.sub(r"<lastBuildDate>.*?</lastBuildDate>", f"<lastBuildDate>{rfc}</lastBuildDate>", feed, count=1)
    i = feed.find("  <item>")
    if i < 0:
        i = feed.find("</channel>")
    return feed[:i] + item + feed[i:]


# ---------------------------------------------------------------- GitHub
def gh_headers():
    tok = os.environ.get("GITHUB_TOKEN", "")
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


def gh(method, path, payload=None):
    repo = os.environ.get("GITHUB_REPOSITORY", "Keywebco/nextxus-blog")
    url = f"https://api.github.com/repos/{repo}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    h = gh_headers()
    if data:
        h["Content-Type"] = "application/json"
    try:
        st, raw = fetch(url, data=data, headers=h, method=method, timeout=60)
        return st, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        return e.code, {"message": e.read().decode("utf-8", "replace")[:300]}


def report_failure(topic_id, reasons, writer_model, checker_model, checker_report):
    """Record one failed topic in the job log and the run's step summary only.

    Roger, Dec 10 2026, 3:29 AM CT: "I get an email every time something fails.
    There's a whole slew of them in my inbox." Each comment on the autoblog-gate
    issue (#10) sends him an email, so per-topic comments stopped. The issue gets
    at most one comment per day, from daily_zero_post_note()."""
    when = dt.datetime.now(CT).strftime("%Y-%m-%d %I:%M %p CT")
    summary_line(f"**{when}**: topic `{topic_id}` was NOT published. "
                 f"Writer: `{writer_model}` · Checker: `{checker_model}`")
    for r in reasons:
        summary_line(f"- {r}")
    if checker_report:
        summary_line("\n<details><summary>Checker report</summary>\n\n```\n"
                     + str(checker_report)[:4000] + "\n```\n</details>\n")


# ------------------------------------------------- daily zero-post note
DAILY_MARKER = "daily-zero-post-note"


def posts_published_on(day_ct):
    """Count posts the writer published on a CT date (YYYY-MM-DD).
    topics-log.json is updated on the proposal branch and reaches main when the
    post PR is merged; writer post files are named posts/<date>-<slug>.html."""
    tlog = load_json(AB / "topics-log.json", {"used": []})
    slugs = {u.get("slug") for u in tlog.get("used", []) if u.get("date") == day_ct}
    files = {p.stem for p in POSTS.glob(f"{day_ct}-*.html")}
    return len({x for x in slugs | files if x})


def daily_zero_post_note(now_utc):
    """At most one comment per day on the autoblog-gate issue, and only when a
    whole CT day has passed with zero posts published. Never opens a new issue."""
    try:
        yesterday = (now_utc.astimezone(CT).date() - dt.timedelta(days=1)).isoformat()
        n = posts_published_on(yesterday)
        if n:
            summary_line(f"Daily check: {n} post(s) published on {yesterday} (CT). No daily note needed.")
            return
        marker = f"<!-- {DAILY_MARKER}:{yesterday} -->"
        st, found = gh("GET", "/issues?state=open&labels=autoblog-gate&per_page=5")
        if st != 200 or not found:
            summary_line(f"Daily check: no posts published on {yesterday} (CT); no open autoblog-gate issue, so no comment.")
            return
        num = found[0]["number"]
        stc, comments = gh("GET", f"/issues/{num}/comments?per_page=100&page=1")
        # Walk to the last page (comments are oldest first).
        if stc == 200:
            page = 1
            while isinstance(comments, list) and len(comments) == 100:
                page += 1
                stc, more = gh("GET", f"/issues/{num}/comments?per_page=100&page={page}")
                if stc != 200 or not more:
                    break
                comments = comments + more
        if stc != 200 or not isinstance(comments, list):
            summary_line(f"Daily check: could not read comments on issue #{num} (HTTP {stc}); no comment posted, to avoid duplicates.")
            return
        if any(marker in (c.get("body") or "") for c in comments if isinstance(c, dict)):
            summary_line(f"Daily check: no posts published on {yesterday} (CT); daily note already posted.")
            return
        body = (f"{marker}\n**Daily note for {yesterday} (CT):** the daily blog writer published no posts that day. "
                "Per-topic gate failures are no longer posted here, so this issue sends at most one email a day. "
                "The reasons for each failed topic are in the job log and step summary of each "
                "[Daily blog writer run](https://github.com/Keywebco/nextxus-blog/actions/workflows/daily-blog-writer.yml).")
        stp, _ = gh("POST", f"/issues/{num}/comments", {"body": body})
        summary_line(f"Daily check: no posts published on {yesterday} (CT); posted one daily note on issue #{num} (HTTP {stp}).")
    except Exception as e:
        log(f"daily check skipped: {str(e)[:150]}")


def summary_line(s):
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(s + "\n")
    log(s)


# ---------------------------------------------------------------- missed-run note
# Cron slots in UTC (workflow file): 7:47 AM, 12:47 PM and 5:47 PM CST. Off :00 on purpose,
# because GitHub delays or drops scheduled runs at the start of the hour.
SLOTS_UTC = [(13, 47), (18, 47), (23, 47)]


def missed_slots(prev_started, now_utc, grace_min=60):
    """Expected cron slots after the previous scheduled run and more than
    `grace_min` minutes before now (so a slightly late run is not 'missed')."""
    out = []
    day = (prev_started - dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= now_utc:
        for h, m in SLOTS_UTC:
            slot = day.replace(hour=h, minute=m)
            if prev_started < slot < now_utc - dt.timedelta(minutes=grace_min):
                out.append(slot)
        day += dt.timedelta(days=1)
    return out


def note_missed_slots(now_utc):
    """Scheduled runs only. If the previous scheduled run left earlier slots
    unserved, say so in the run summary and as a ::warning:: (no issue comment). Read-only. Never touches the blog."""
    if os.environ.get("GITHUB_EVENT_NAME") != "schedule":
        return
    try:
        st, data = gh("GET", "/actions/workflows/daily-blog-writer.yml/runs?event=schedule&per_page=10")
        runs = data.get("workflow_runs", []) if isinstance(data, dict) else []
        cur = str(os.environ.get("GITHUB_RUN_ID", ""))
        prev = [r for r in runs if str(r.get("id")) != cur and r.get("created_at")]
        if st != 200 or not prev:
            return
        prev_started = max(dt.datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) for r in prev)
        lost = missed_slots(prev_started, now_utc)
        if not lost:
            return
        when = ", ".join(x.strftime("%b %d %H:%M UTC") for x in lost)
        msg = (f"Missed scheduled slot(s): {when}. The previous scheduled run started "
               f"{prev_started.strftime('%b %d %H:%M UTC')}. GitHub can delay or drop scheduled runs; "
               "nothing was published for the missed slot(s).")
        print(f"::warning title=Missed scheduled run::{msg}", flush=True)
        summary_line("MISSED SLOT: " + msg)
        # No issue comment: the missed-slot note stays in the run log, the
        # ::warning:: annotation and the step summary (Roger, Dec 10 2026).
    except Exception as e:
        log(f"missed-run check skipped: {str(e)[:100]}")


# ---------------------------------------------------------------- main
def main():
    cfg = load_json(AB / "topics.json", {})
    tlog = load_json(AB / "topics-log.json", {"used": []})
    used_ids = {u["id"] for u in tlog.get("used", [])}
    rotation = cfg.get("rotation", ["library", "pages"])
    forced = os.environ.get("AUTOBLOG_KIND", "").strip()
    kind = forced or rotation[len(tlog.get("used", [])) % len(rotation)]
    attempts = int(os.environ.get("AUTOBLOG_ATTEMPTS", "3"))
    now_utc = dt.datetime.now(dt.timezone.utc)
    date_ct = now_utc.astimezone(CT).strftime("%Y-%m-%d")
    note_missed_slots(now_utc)
    daily_zero_post_note(now_utc)

    for n in range(1, attempts + 1):
        topic, writer_model, checker_model, report = None, "none", "none", ""
        try:
            topic = pick_topic(cfg, used_ids, kind)
            used_ids.add(topic["id"])
            log(f"attempt {n}: topic {topic['id']} ({topic['label']}), {len(topic['source_text'])} source chars")
            if len(topic["source_text"]) < 600:
                raise RuntimeError("source text too thin to write from")
            topic["source_text"] = LEGACY_SITE.sub("next-xus.net", topic["source_text"])
            leftover = None
            for rx in FORBIDDEN_TEXT:
                m = rx.search(topic["source_text"])
                if m:
                    leftover = m.group(0)
                    break
            if leftover:
                summary_line(f"SKIP attempt {n} topic {topic['id']}: source still names a legacy domain ({leftover}); trying another topic")
                kind = "pages" if kind == "library" else "library"
                continue
            title, summ, body, writer_model = write_post(topic)
            if word_count(body) < min_words_for(topic):
                title, summ, body, writer_model = expand_post(topic, title, summ, body, writer_model)
            src_all = topic["source_text"]
            title, summ, body = (hyphenate_federation_name(x, src_all) for x in (title, summ, body))
            problems = quick_problems(title, summ, body, topic)
            if problems:
                log("deterministic problems, one repair pass: " + " | ".join(p[:140] for p in problems))
                title, summ, body, writer_model = repair_post(topic, title, summ, body, problems, writer_model)
                title, summ, body = (hyphenate_federation_name(x, src_all) for x in (title, summ, body))
                body = prune_draft(topic, title, summ, body)
            slug = f"{date_ct}-{slugify(title)}"
            if (POSTS / f"{slug}.html").exists():
                slug += f"-{now_utc.strftime('%H%M')}"
            page = render(topic, title, summ, body, slug, date_ct, writer_model)
            dump = os.environ.get("AUTOBLOG_DUMP")
            if dump:
                Path(dump).write_text(page, encoding="utf-8")
            reasons, checker_model, report, words = gate(page, title, summ, body, topic, writer_model)
            detail = getattr(claim_check, "last_detail", {})
            if reasons == ["claim check FAILED (unsupported claims)"] and detail.get("disagreement"):
                flagged = flagged_claims(detail)
                log("checker disagreement: one PASS, one FAIL; one targeted repair pass for: "
                    + " | ".join(f[:120] for f in flagged[:6]))
                probs = ["A fact checker says these claims in the DRAFT are NOT directly supported by the SOURCE TEXT:\n  - "
                         + "\n  - ".join(flagged[:8])
                         + "\nRemove or rewrite ONLY the sentences that contain these claims so that they say only what the "
                           "source says (or delete them). Do not change any other sentence, heading or the ending. Do not add "
                           "framing, background or new claims."]
                r_title, r_summ, r_body, r_model = repair_post(topic, title, summ, body, probs, writer_model)
                if r_body.strip() != body.strip():
                    title, summ, body, writer_model = r_title, r_summ, r_body, r_model
                    title, summ, body = (hyphenate_federation_name(x, src_all) for x in (title, summ, body))
                    page = render(topic, title, summ, body, slug, date_ct, writer_model)
                    reasons, checker_model, report, words = gate(page, title, summ, body, topic, writer_model)
                    log("after targeted repair: " + ("PASS" if not reasons else "still failing: " + "; ".join(reasons)[:200]))
                else:
                    log("targeted repair did not change the draft; keeping the failure")
        except Exception as e:
            reasons = [f"error: {str(e)[:300]}"]
        if reasons:
            summary_line(f"FAIL attempt {n} topic {topic['id'] if topic else '?'}: " + "; ".join(reasons))
            report_failure(topic["id"] if topic else "?", reasons, writer_model, checker_model, report)
            kind = "pages" if kind == "library" else "library"
            continue

        # PASS: write files on a branch and open a PR. Never push to main.
        (POSTS / f"{slug}.html").write_text(page, encoding="utf-8")
        idx = ROOT / "index.html"
        series = "From the Galactic Library" if topic["kind"] == "library" else "Federation Tour"
        idx.write_text(add_card(idx.read_text(encoding="utf-8"), slug, title, summ, date_ct, series), encoding="utf-8")
        feed = ROOT / "feed.xml"
        feed.write_text(add_feed_item(feed.read_text(encoding="utf-8"), slug, title, summ, now_utc), encoding="utf-8")
        tlog.setdefault("used", []).append({"id": topic["id"], "slug": slug, "date": date_ct, "writer": writer_model, "checker": checker_model})
        (AB / "topics-log.json").write_text(json.dumps(tlog, indent=1) + "\n", encoding="utf-8")
        meta = {"slug": slug, "title": title, "url": f"{BLOG_BASE}posts/{slug}.html", "topic": topic["id"],
                "source": topic["url"], "writer_model": writer_model, "checker_model": checker_model,
                "words": words, "checker_report": report}
        (AB / "last-pass.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
        summary_line(f"PASS topic {topic['id']}: \"{title}\" ({words} words) writer={writer_model} checker={checker_model}")
        return 0
    summary_line("No post passed the gate this run. Nothing was published.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
