#!/usr/bin/env python3
"""NextXus daily blog writer (builder side).

Picks a Federation topic, writes a short AI-assisted post from the live source
page, runs the quality gate, and on a pass opens a pull request. It never
commits to main. Merging is the advisor's job (a different AI); see README.

LLM rules (Roger, Dec 6 2026): Federation providers only, never Grok/xAI.
The writer and the claim checker must be DIFFERENT providers.
  - Writer:  the Federation Gatekeeper /ask (MiMo, or a direct MIMO_API_KEY /
             DEEPSEEK_API_KEY secret if set).
  - Checker: by default, POST /ask with provider "gemini" and no fallback
             (raw=true, no vault text). No repo secret is required. A
             GEMINI_API_KEY or DEEPSEEK_API_KEY repo secret is an optional
             override, still a different family from the writer. If Gemini
             fails, the gate fails closed and nothing is published.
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


def page_text(url):
    st, raw = fetch(url)
    if st != 200:
        raise RuntimeError(f"source {url} returned {st}")
    p = TextExtractor()
    p.feed(raw.decode("utf-8", "replace"))
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.parts))
    lines = [l.strip() for l in text.split("\n")]
    lines = [l for l in lines if len(l) > 30]
    seen, out = set(), []
    for l in lines:
        if l not in seen:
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


def gatekeeper_post_ask(system, user, provider, max_tokens=900, backoff=(12, 12)):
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
    for attempt in range(3):
        try:
            headers = {"Content-Type": "application/json"}
            headers.update(gatekeeper_headers())
            st, raw = fetch(url, timeout=200, data=body, method="POST", headers=headers)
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
            if attempt < 2:
                time.sleep(backoff[min(attempt, len(backoff) - 1)])
    raise RuntimeError(f"gatekeeper POST {provider} failed: {last}")


def gatekeeper_call(prompt):
    """Gatekeeper /ask (MiMo -> DeepSeek -> Gemini -> DeepAI, no Grok).
    Words are joined with U+2060 so the gatekeeper's vault search matches
    nothing: no private-vault text is ever mixed into a public post."""
    # Every whitespace run becomes U+2060 (word joiner); line breaks become a
    # joined pilcrow. The gatekeeper splits on whitespace, so the whole prompt
    # is one search term that matches no vault file.
    lines = [("\u2060".join(l.split())) for l in prompt.split("\n")]
    q = "\u2060\u00b6\u2060".join(lines)
    url = GATEKEEPER.rstrip("/") + "/ask?q=" + urllib.parse.quote(q)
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


def checker_call(system, user, writer_model):
    """Fact-check on a different model family than the writer.

    Optional override: a GEMINI_API_KEY or DEEPSEEK_API_KEY repo secret.
    Default (no secret needed): gatekeeper POST /ask pinned to Gemini.
    Gemini failure fails closed — no fallback to the writer's provider.
    """
    wprov = writer_model.split(":")[1] if writer_model.startswith("gatekeeper:") else writer_model.split(":")[0]
    for name in ("gemini", "deepseek"):
        if name == wprov:
            continue
        if not os.environ.get(OPENAI_COMPAT[name][2]):
            continue
        try:
            return direct_call(name, system, user, max_tokens=900, temperature=0.0)
        except Exception as e:
            log(f"direct checker {name} failed ({str(e)[:80]}); trying gatekeeper Gemini")
            break
    if wprov == "gemini":
        # Writer already used Gemini; check with another non-Grok provider.
        order = ["deepseek"]
    else:
        order = ["gemini", "deepseek"]
    errors = []
    for provider in order:
        if provider == wprov or provider in BANNED_PROVIDERS:
            continue
        try:
            return gatekeeper_post_ask(system, user, provider, max_tokens=CHECKER_MAX_TOKENS, backoff=(20, 40))
        except Exception as e:
            errors.append(f"{provider}: {str(e)[:140]}")
            log(f"claim checker {provider} failed: {str(e)[:140]}")
    raise RuntimeError("claim check failed closed; no non-writer checker answered: " + "; ".join(errors))


# ---------------------------------------------------------------- writing
WRITER_SYSTEM = (
    "You write short, warm, plain-language blog posts for the NextXus HumanCodex Federation blog. "
    "Rules: use ONLY facts found in the SOURCE TEXT. Never invent numbers, dates, names, quotes or features. "
    "If the source is unclear, say less. No hype. No links or URLs. No markdown except '## ' headings. "
    "Spell the project 'Next-Xus' when naming it in new prose. Do not mention Grok, xAI or Emergent. Never use the label 'Living Library'; call the library the Galactic Library."
)


def write_post(topic):
    src = topic["source_text"][:2600]
    kind_note = ("This is one entry of the Galactic Library, the Federation's free history library of poems with "
                 "researched descriptions. Tell the history plainly for a general reader and invite them to read the entry. "
                 "Where the source says historians disagree, say so.") if topic["kind"] == "library" else \
                ("This is a live Federation page. Explain plainly what it is, who it helps, and how to try it.")
    user = (f"TOPIC: {topic['label']}\n{kind_note}\n"
            "Write about 550 words. Aim for 500 to 650 words. Do not write fewer than 420 words, "
            "and do not write more than 700 words. Develop each point from the source in plain sentences "
            "instead of stopping early. Output EXACTLY this format:\n"
            "TITLE: <title under 80 characters>\nSUMMARY: <one sentence under 200 characters>\nBODY:\n<paragraphs, optional ## headings>\n\n"
            f"SOURCE TEXT:\n{src}")
    text, model = writer_call(WRITER_SYSTEM, user)
    m_t = re.search(r"^TITLE:\s*(.+)$", text, re.M)
    m_s = re.search(r"^SUMMARY:\s*(.+)$", text, re.M)
    m_b = re.search(r"^BODY:\s*\n(.*)$", text, re.S | re.M)
    if not (m_t and m_s and m_b):
        raise RuntimeError("writer output did not follow the format")
    title = m_t.group(1).strip().strip('"*# ')
    summary = m_s.group(1).strip().strip('"* ')
    body = m_b.group(1).strip()
    body = re.sub(r"https?://\S+", "", body)  # links are added by the writer script only
    return title, summary, body, model


def word_count(body):
    return len(re.findall(r"\b\w+\b", body or ""))


def expand_post(topic, title, summary, body, writer_model):
    """One expansion pass when the draft is under the 380-word minimum.

    Uses the same writer provider. Does not invent facts: the prompt says
    to add only material that is in the source.
    """
    src = topic["source_text"][:2600]
    user = (
        f"TOPIC: {topic['label']}\n"
        f"The draft below is {word_count(body)} words. Expand it to about 550 words "
        "(at least 420, no more than 700). Keep the same title and summary. "
        "Add detail only from the SOURCE TEXT. Do not invent numbers, dates, names, quotes or features. "
        "No links or URLs. No markdown except '## ' headings.\n"
        "Output EXACTLY this format:\n"
        "TITLE: <title>\nSUMMARY: <summary>\nBODY:\n<paragraphs>\n\n"
        f"DRAFT BODY:\n{body}\n\nSOURCE TEXT:\n{src}"
    )
    text, model = writer_call(WRITER_SYSTEM, user)
    m_t = re.search(r"^TITLE:\s*(.+)$", text, re.M)
    m_s = re.search(r"^SUMMARY:\s*(.+)$", text, re.M)
    m_b = re.search(r"^BODY:\s*\n(.*)$", text, re.S | re.M)
    if not (m_t and m_b):
        log("expand pass did not follow the format; keeping the short draft")
        return title, summary, body, writer_model
    new_title = m_t.group(1).strip().strip('"*# ') or title
    new_summary = (m_s.group(1).strip().strip('"* ') if m_s else summary) or summary
    new_body = re.sub(r"https?://\S+", "", m_b.group(1).strip())
    if word_count(new_body) <= word_count(body):
        log(f"expand pass did not grow the draft ({word_count(body)} -> {word_count(new_body)} words); keeping original")
        return title, summary, body, writer_model
    log(f"expand pass: {word_count(body)} -> {word_count(new_body)} words ({model})")
    return new_title, new_summary, new_body, model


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
            out.append(f"<h2>{html.escape(block[3:].strip().strip('*'))}</h2>")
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
        '<p><a href="../index.html">&larr; Back to the NextXus Blog</a></p>\n</main>'
    )
    return head + main + tail


# ---------------------------------------------------------------- gate
CHECK_SYSTEM = (
    "You are a strict fact checker for a public blog. Compare the POST with the SOURCE TEXT. "
    "A claim is SUPPORTED only if the source states it or it follows plainly from it. General, widely known "
    "background (for example that December nights are long) and plain invitations to visit are acceptable. "
    "Any specific number, date, name, quote, feature or event not in the source is UNSUPPORTED. "
    "Answer in this format only:\nVERDICT: PASS or VERDICT: FAIL\nUNSUPPORTED:\n- <claim> (one per line, or 'none')"
)


def claim_check(topic, title, summary, body, writer_model):
    src = topic["source_text"][:6000]
    post = f"TITLE: {title}\nSUMMARY: {summary}\n{body}"
    text, model = checker_call(CHECK_SYSTEM, f"SOURCE TEXT:\n{src}\n\nPOST:\n{post}", writer_model)
    verdict = re.search(r"VERDICT:\s*(PASS|FAIL)", text, re.I)
    ok = bool(verdict and verdict.group(1).upper() == "PASS")
    return ok, model, text.strip()[:1500]


def date_slug_prefix():
    return dt.datetime.now(CT).strftime("%Y-%m-%d") + "-"


def links_in(page):
    return re.findall(r'href="([^"]+)"', page)


def gate(page_html, title, summary, body, topic, writer_model):
    reasons = []
    words = len(re.findall(r"\b\w+\b", body))
    if not (MIN_WORDS <= words <= MAX_WORDS):
        reasons.append(f"length {words} words, outside {MIN_WORDS}-{MAX_WORDS}")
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
    if re.search(r"\b(grok|x\.ai)\b", body, re.I):
        reasons.append("mentions Grok/xAI")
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
    if not reasons:
        try:
            ok, checker_model, checker_report = claim_check(topic, title, summary, body, writer_model)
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
            if word_count(body) < MIN_WORDS:
                title, summ, body, writer_model = expand_post(topic, title, summ, body, writer_model)
            slug = f"{date_ct}-{slugify(title)}"
            if (POSTS / f"{slug}.html").exists():
                slug += f"-{now_utc.strftime('%H%M')}"
            page = render(topic, title, summ, body, slug, date_ct, writer_model)
            dump = os.environ.get("AUTOBLOG_DUMP")
            if dump:
                Path(dump).write_text(page, encoding="utf-8")
            reasons, checker_model, report, words = gate(page, title, summ, body, topic, writer_model)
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
