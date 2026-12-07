# Daily blog writer

Writes about three short AI-assisted posts a day for https://next-xus.net/nextxus-blog/ from live Federation pages and Galactic Library entries. Roger approved on Dec 6 2026 at 10:38 AM CT.

- **Schedule:** `.github/workflows/daily-blog-writer.yml` runs at 8 AM, 1 PM and 6 PM Central (cron written in UTC for CST; one hour later during daylight time). It can also be run by hand from the Actions tab.
- **Topics:** `topics.json` lists the source pages. `topics-log.json` records every published topic, so no topic repeats. The rotation goes library, page, library.
- **Writer (builder):** the Federation Gatekeeper `/ask` chain (MiMo first; never Grok). Prompt words are joined with U+2060, so the gatekeeper's vault search matches nothing and no private-vault text reaches a public post. A `MIMO_API_KEY` or `DEEPSEEK_API_KEY` repo secret is used directly if one is set.
- **Quality gate (before any PR):** 380 to 720 words; every link returns 200; Federation links only next-xus.net, .org, .info and .biz (allow-list: github.com, keywebster.gumroad.com); no legacy nextxus.*, next-xus.com, keywebco.github.io or onrender.com; no DRAFT or noindex; no secret-like strings; a Federation canon check (quoted directives, preamble, invocation or closing lines must match Cathedral v1.1 or be clearly paraphrased; fail closed on not_canon wording or any count other than 73); and a claim check by a **different provider** than the writer. By default that is gatekeeper `POST /ask` pinned to Gemini (`raw=true`, no vault text, no fallback). No repo secret is required. A `GEMINI_API_KEY` or `DEEPSEEK_API_KEY` repo secret is an optional override. If Gemini fails, the gate fails closed.
- **On a pass:** the writer opens a PR recording both model names and dispatches `federation-advisor.yml` with input `pr`. The advisor decides the merge. This workflow does not merge on its own.
- **On a fail:** nothing is published. The reason goes to the open issue labelled `autoblog-gate`.
