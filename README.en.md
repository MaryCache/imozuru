# imozuru

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/brand/logo/imozuru-lockup-light.svg">
  <img alt="imozuru" src="assets/brand/logo/imozuru-lockup.svg" width="420">
</picture>

[日本語](README.md) | English

imozuru is a Claude Code skill that digs into an unfamiliar field, pulling one lead after another until it reaches the original sources.
It applies ideas from information-seeking research in library and information science, such as Bates's berrypicking, Ellis's model of information-seeking behaviour, and Kuhlthau's Information Search Process.

An AI judges better in a field once it has collected that field's explicit knowledge and know-how.
Gathering the explicit knowledge and know-how written in original sources, as material for the AI's judgement, has been imozuru's role from the start.
The 2.0 major update puts the weight on what people read.
It adds a detailed report that explains the field at the reader's level, and a dashboard that shows every investigation on one page.

The 3.0 major update expands the repository into a two-pillar release: stronger digging with `imozuru` and verified synthesis plus a Knowledge Map with the companion skill `imogui`.
On the digging side, `imozuru` adds six route questions, two-level digging, primary-source (`origin`) and dead-end tracking, and progressively loaded gears (Gear 1 light search and Gear 2 deep search) while keeping its entry `SKILL.md` under 8,000 bytes for Claude Code, Codex CLI, and Antigravity.
On the synthesis side, `imogui` (literally "eating sweet potatoes", not a GUI tool) turns collected raw sources into a ledger-verified editorial report (`view.html`) with numeric grounding, nonce audits, and a four-question blind test for single topics, and manages cross-topic insights and hierarchical `shelf.json` shelves for the Knowledge Map.

The 3.1 update extends imozuru to academic domains dominated by subscription journals (such as biology, neuroscience, and the humanities) with two separate layers: a Python standard-library core (`scholar.py` and `biblio.py`) and an independent opt-in acquisition layer (`access.py`) for users with legitimate institutional or personal subscriptions.
Out of the box, it provides cross-database search across seven open scholarly APIs, BibTeX/RIS export, PRISMA-S 16-item search logs, and a paywall queue; only when a user reviews the terms and explicitly opts in does it query official publisher TDM APIs and a dedicated institutional-SSO browser profile within the user's entitled scope.

The 3.2 update adds an institutional library database catalogue (426 databases across 112 platform families) with offline route planning and institution profiles, together with `paper_check.py`, a deterministic paper data integrity checker (with automatic [mekiki](https://github.com/sahenjp/mekiki) formal-proof integration, a mandatory integrity status field, and mechanical blocking of flagged papers as active evidence).

Changes by version are listed in [CHANGELOG.md](CHANGELOG.md) (in Japanese).

The name comes from *imozuru-shiki* (芋づる式), the Japanese idiom for things coming up one after another, like sweet potatoes pulled up on a single vine.

> **Language note**: The skill's instructions (`SKILL.md`), the messages from its scripts, and the labels on the extract page are in Japanese. Claude reads the instructions in any language, but this skill has only been tried with requests written in Japanese.

## How it differs from existing AI research methods

Ask an LLM to "look into" something without a skill, and it tends to read the top few search results and return a summary.
A summary is quick to read, but the details users need for their own judgement tend to drop out.
And while users don't know the field's terms they can't choose good search words, so the search ends up staying within the words they first thought of.

imozuru first finds *the field's terms, its central people, and the venues where knowledge collects*, then follows citations, links, and authors from there to gather original sources.
It saves them without summarising and goes only as far as pointing, for each point the answer needs, to "which file, which lines".
The AI uses the gathered sources as material for its judgement, and the user can read the sources at the locations given to check what that judgement rests on.

## The skill's flow

<img src="assets/figures/flow-en.webp" alt="The imozuru flow. 1 Write the question and its points. 2 Map the field: terms, people, venues. 3 Follow citations, links and authors. 4 Save the sources. Check whether every point has a source; if not yet, go round again from 3. Once it does, or the search is saturated, 5 build the extract page and the detailed report, and 6 look back on the dashboard" width="720">

Claude first writes down the question and the 3 to 6 points needed to answer it.
Next, two searchers (subagents that search the web) with different approaches collect terms, people, and venues into a map (`map.md`).
After that, it follows references, citing works, and authors until it finds the sources.
In fields without papers, it follows links inside articles and notes such as "I based this on so-and-so's post".

Sources it finds are saved to `sources/`, and 404 pages and login walls are dropped after checking their content.
When every point has a source, or no new sources turn up, the search stops.
Finally, it builds a page that lists passages cut from the sources, point by point (the extract page), and an explanation of the field (the detailed report).

Watch mode (`/imozuru watch <topic>`) runs separately from the investigation flow above.
It collects new posts from the venues a dig turned up (Qiita and Zenn tags, note, YouTube, blogs, arXiv) via RSS and lists them.

## Stronger searching in 3.0

Searching by rewording search terms alone tends to look in the same places again and again, to count copies of a secondary source as several pieces of evidence, and to miss the newest sources.
So in 3.0, before choosing search terms, imozuru decides where the answer is likely to be published, using six questions.
The six questions, with examples of where to look, are below.

| ID | Question | Where to look (examples) |
|---|---|---|
| R1 | Which section or appendix of a primary source holds the answer? | Appendices and experimental-setup sections of papers, specification sections of official documents, a repository's README and docs |
| R2 | Where are things listed in date order? | New arXiv papers, Hugging Face Papers and Models, GitHub sorted by recent updates, release notes |
| R3 | Where do people compete on numbers, log changes, and argue in PRs? | Benchmark tables, leaderboards, CHANGELOGs, PR discussions |
| R4 | What do people in the field call this? | Glossaries, introductory articles, articles by people in the field (nicknames and aliases found there are added to the terms and searched again) |
| R5 | Where do people who got stuck, measured, or reproduced it write? | Issues, reproduction reports, failure records, forum questions |
| R6 | Where are the secondary sources to take names from? | Roundup articles, encyclopedias, awesome lists (take only the names, then go back to the primary sources) |

The two searchers are assigned to look for the same point along different questions.
Which question a search followed is kept as a number from R1 to R6 in the `route` field of the search record.

A searcher does not stop at the excerpts in the search results, and opens the body of each candidate page.
It digs only as far as two levels: the links, footnotes, appendices, change logs, and issues of that page, opened one level further.
When it reads a secondary source, it goes back to the URL of the primary source the article rests on and records it as `origin` (the primary source).
When it cannot go back that far, it records `origin` as "unknown" and does not guess the primary source.
`fetch.py` and `ingest.py` accept `unknown` (in any letter case) for `--origin` and `--published`, and record it as `不明`, the same value as the Japanese one.
Sources that merely copy the same primary source count as a single source line, however many there are.
When Claude saves a source, it records the primary source and the publication date with `--origin` and `--published` of `fetch.py` and `ingest.py`.
The recorded primary source appears under the quotation on the extract page (`report.html`) as "primary source".

A place that was searched but had nothing is recorded as a dead end, together with the search term and what was missing.
Dead ends are listed at the end of the search record in `digest.html`.
Before the next round, Claude reads this record and copies it into the request to the searchers, so the same place is not searched again.
Before stopping, it also makes one freshness check and one search for counter-evidence.
The freshness check applies to investigations about recent developments or lists, and looks only for sources published after the latest date already seen, in places listed in date order.
The search for counter-evidence looks for sources that contradict the conclusion.
Both take place within the limit of four rounds, and when one could not be done, it is reported as "not reached".

The steps and a template for the request to the searchers are in `skills/imozuru/references/search-routes.md`.
The reasons for each rule are in `skills/imozuru/references/theory.md`, but there is no record yet that measures the effect of the 3.0 changes in numbers.

## Three-gear architecture and mechanical gates in 3.0

In 3.0, `imozuru` starts at Gear 1 by default and automatically escalates to Gear 2 when the request requires current versions, recent developments, condition comparisons, or exhaustive coverage, or when a verified counter-evidence citation appears.
Once Gear 2's saturation probe converges (`stop_candidate`) with at least two grounded independent primary origins, it automatically continues into Gear 3 synthesis without stopping for approval whenever the request asks for synthesis/decision material, verified counter-evidence exists, or two or more measurement series are recorded (use `init --no-auto-gear3` to stop after source collection).
When sources are already collected or when working across multiple topics, users can invoke the companion skill `imogui` directly without any approval pause.

| Gear / Skill | Main use | Budget cap | Mechanical gate cap | Manual |
|---|---|---|---|---|
| Gear 1 (`imozuru` light search) | Terms, central people, and venues | 2 to 6 sources, 3 min, 4 searchers | 1 (quote verification) | `references/gear1.md` |
| Gear 2 (`imozuru` deep search) | Current versions, recent trends, comparisons, coverage | 6 to 20 sources, 15 min, 20 searchers | 4 | `references/gear2.md` |
| Gear 3 (`imogui` single-topic synthesis) | Mechanisms, principles, assumption-failure synthesis & audit | 15 to 60 sources, 45 min, 40 searchers, 2 audit rounds | 9 | `references/gear3.md` |

Workspaces are divided into four layers by mutability: Layer 1 holds immutable raw sources and provenance indexes (`sources/`, `fetch-log.jsonl`, `corpus.jsonl`), Layer 2 holds mutable search state and ledgers (`map.md`, `log.md`, `frontier.json`, `jobs/`, `ledger/`), Layer 3 holds the standard Markdown manuscript (`article.md`), and Layer 4 holds generated pages and watch logs (`extracts.json`, `digest.json`, `report.html`, `digest.html`, `view.html`, `view-audit.html`, `watch.tsv`, `watch-premises.jsonl`).

In Gear 2, `corpus.py` tracks URLs across four states (`candidate`, `opened_unverified`, `fetch_attempted`, `saved_verified`) strictly from `fetch-log.jsonl` and `sources/`, while `frontier.py` selects the next branch deterministically without randomness.
Each search attempt is recorded in an immutable directory by `jobs.py`, and stopping uses an independent two-route saturation probe (`frontier.py probe`) plus an unverified-entity check for names extracted from overview articles (`frontier.py entity`).
Fetching also adds `fetch.py --wayback` for HTTP 404/410 fallback to Internet Archive snapshots, garbled-CJK detection for Xpdf `pdftotext` with `pdfminer.six` priority and `.pages.json` page indexes, and `image_locked` handoff records for image-heavy pages that require visual inspection.

In Gear 3 (and single-topic `imogui`), `ledger.py` records facts, derived expressions, sealed predictions, assumptions, and rival explanations, and `article.py check` verifies the standard Markdown manuscript `article.md` against the ledger and raw sources to block unverified citations, ungrounded numbers or unit mismatches, missing rival blocks, and internal mechanism-word leaks.
Calculations and reproductions run in experiment nodes (`experiment.py` T0 expression evaluation, T1 user-approved subprocess, or T2 isolated adapter) that never count as independent sources, and `audit.py` enforces nonce + planted-error audit packs, a four-question blind multiple-choice test, and four-state closure (`open`, `resolved`, `externally_blocked`, `budget_exhausted`) for high-priority counter-evidence tests.
Verified manuscripts and ledgers are rendered by `view.py build` without calling any LLM into `view.html` (splitting oversized audit trails to `view-audit.html`) without overwriting `report.html`, `digest.html`, or `insight.html`, and `premises_watch.py` monitors approved feeds for updates touching a conclusion's premises.

## Academic DB search and subscription-based paper access in 3.1

Searching free preprints such as arXiv alone tends to miss primary literature in fields where subscription journals are the norm, including biology, neuroscience, and the humanities.
To address this without adding core dependencies, 3.1 splits academic search into two layers: a standard-library core (`scholar.py` and `biblio.py`) and an independent opt-in layer (`access.py`) that only users with legitimate subscriptions enable.

In the core layer, `scholar.py` queries seven open academic databases in a single command (OpenAlex, Crossref, PubMed, Semantic Scholar, arXiv, J-STAGE, and CiNii Research), deduplicates records deterministically in three tiers (normalized DOI/arXiv ID, external IDs, and title + first-author surname + year), and writes a unified bibliography to `candidates.jsonl`.
It supports domain presets (`--preset bio|neuro|humanities|ja|all`) and logging to `queries.jsonl` (`--log`), degrading gracefully without stopping the remaining databases when a single provider returns a transient error or when a CiNii Research app ID is not set.

Also in the core layer, `biblio.py` operates completely offline to export BibTeX (`bibliography.bib`) and RIS (`bibliography.ris`) from `candidates.jsonl` and saved sources, and compiles PRISMA-S 16-item search logs (`prisma-s.md` and `prisma-s.json`) directly from the underlying logs.
Paywalled articles that could not be fetched via free open access can be exported by `biblio.py queue` into `paywall-queue.json` and `inbox/<stem>.meta.json` templates, so the user can save PDFs manually and merge them into verified `sources/` with `ingest.py --inbox`.

For users with institutional or personal subscriptions, the independent opt-in layer `access.py` is fail-closed by default: it only runs on topics where the user has reviewed the terms and manually executed `init-config` with `--i-accept-terms` plus the desired route flags (`--allow-tdm-api`, `--allow-browser-session`), trying the permitted official TDM APIs (Elsevier, Springer Nature, and Wiley) and a dedicated persistent Playwright browser logged in via institutional SSO in order.
The dedicated browser never attaches to the user's daily browser; it runs an owner-only persistent profile (`--profile`) with the OS sandbox enabled, Pipe transport, WebSocket blocking, and per-redirect destination checks, merging fetched full text and journal metadata into `sources/` through the same verification and provenance pipeline as `fetch.py`.
It never connects to pirate sites, never bypasses paywalls, and never solves CAPTCHAs automatically—if a CAPTCHA or expired login is detected, the loop stops immediately and falls back to manual ingestion.

```sh
# Core layer (Python standard library only)
python3 skills/imozuru/scripts/scholar.py search "synaptic plasticity" --preset neuro --topic ~/research/neuro --log --round 1 --route R1
python3 skills/imozuru/scripts/biblio.py queue ~/research/neuro
python3 skills/imozuru/scripts/biblio.py export ~/research/neuro --format both --scope saved
python3 skills/imozuru/scripts/biblio.py prisma ~/research/neuro

# Opt-in layer (only after the user reviews the terms and enables it manually)
python3 skills/imozuru/scripts/access.py init-config ~/research/neuro --allow-tdm-api --allow-browser-session --i-accept-terms
python3 skills/imozuru/scripts/access.py login --url https://link.springer.com/
python3 skills/imozuru/scripts/access.py fetch ~/research/neuro --from-queue --max-items 10
```

## Install

### As a Claude Code plugin

Add this repository as a marketplace and install the plugin.

```text
/plugin marketplace add MaryCache/imozuru
/plugin install imozuru@imozuru
```

Installing the plugin installs both imozuru and imogui.
The plugin carries a version number, and users receive updates only when a release raises it.
The `main` branch always matches the latest release; work in progress lives on the `dev` branch.
To stay up to date automatically, turn on auto-update for imozuru in the marketplace screen of `/plugin`.
To update by hand, run `claude plugin marketplace update imozuru`.

### With the skills CLI

You can also install it with the [skills](https://github.com/vercel-labs/skills) CLI.

```sh
npx skills add MaryCache/imozuru
```

You can install `imozuru` and `imogui`, both under `skills/` in this repository.
To install by hand, copy `skills/imozuru/` and `skills/imogui/` into `~/.claude/skills/`, one folder each.

### Codex CLI

Copy both `skills/imozuru/` and `skills/imogui/` to `~/.agents/skills/`, or link them there.
To use them in just one repository, put both skills in that repository's `.agents/skills/`.

On macOS / Linux, you can create a link like this.

```sh
git clone https://github.com/MaryCache/imozuru ~/src/imozuru
mkdir -p ~/.agents/skills
ln -s ~/src/imozuru/skills/imozuru ~/.agents/skills/imozuru
ln -s ~/src/imozuru/skills/imogui ~/.agents/skills/imogui
```

On Windows (PowerShell), replace `<clone-path>` with the absolute path to your clone. On Windows, read `python3` in the examples as `python` (by default `python3` is taken by the Microsoft Store shim and does not start). Generated next-step commands use the platform notation, and standard output and standard error are fixed to UTF-8.
Creating a junction does not require administrator rights.

```powershell
New-Item -ItemType Directory -Force -Path "$env:USERPROFILE\.agents\skills"
New-Item -ItemType Junction -Path "$env:USERPROFILE\.agents\skills\imozuru" -Target "<clone-path>\skills\imozuru"
New-Item -ItemType Junction -Path "$env:USERPROFILE\.agents\skills\imogui" -Target "<clone-path>\skills\imogui"
```

If you installed with a link, run `git pull` in the clone to update.

In Codex's interactive screen, use `$imozuru` instead of `/imozuru`.
You can list skills with `/skills`, and Codex can also select the skill automatically when a request matches its description.

```text
$imozuru dig into this field: state management in React
$imozuru watch react
```

Use `codex exec` to run without the interactive screen.
Web search and network access for the scripts that fetch sources are needed.
This example enables both and saves results to `./research/react/` inside the working directory.

```sh
codex --search exec -s workspace-write -c sandbox_workspace_write.network_access=true '$imozuru dig into this field: state management in React. Save results to ./research/react'
```

`codex exec` runs inside a git repository or a trusted directory.
To run it anywhere else, add `--skip-git-repo-check` after `exec`.

### Antigravity and other agents

imozuru's `SKILL.md` includes steps for running the searchers with each agent's own subagent launcher, such as `Agent` in Claude Code, `spawn_agent` in Codex CLI, and `invoke_subagent` in Antigravity.
An agent that can read skills in the `SKILL.md` format needs both `skills/imozuru/` and `skills/imogui/` placed where it loads skills from.

## Requirements

The scripts run on the Python 3.10+ standard library alone, and use the following commands when they are installed.

| Command | Used for | When missing |
|---|---|---|
| `pdftotext` (poppler or Xpdf) | Extracting text from PDFs | Uses [pdfminer.six](https://github.com/pdfminer/pdfminer.six) instead when it is installed (install it into the Python that runs the scripts with `python3 -m pip install --user pdfminer.six`; for environments where poppler cannot be installed). A `pdf2txt.py` on the PATH also works (not on Windows). It is slower than pdftotext, so a large PDF may hit the time limit and report `FAIL`. With none of these, the fetch reports `FAIL` |
| `pdftoppm` (poppler or Xpdf) and `tesseract` | OCR for old PDFs with no text layer | That PDF reports `FAIL` |
| `tesseract` language data `jpn` and `jpn_vert` | Reading Japanese scans, both horizontal and vertical (used automatically when installed; set `IMOZURU_OCR_LANG`, e.g. `jpn+eng`, to choose) | OCR runs in English only; a Japanese PDF reports `FAIL` because the recognition confidence is low |
| `yt-dlp` | Downloading YouTube captions | Videos report `FAIL` |
| [ax](https://github.com/yusukebe/ax) | Turning HTML into Markdown | Falls back to the standard library and extracts the text only (ax keeps headings and tables better) |
| [mekiki](https://github.com/sahenjp/mekiki) | Merging formal-proof statistical and spreadsheet checks in `paper_check.py` | Runs all seven deterministic checks with the Python standard library alone |
| `playwright` (Python package and Chromium) | Running `access.py` with an institutional-SSO dedicated browser (optional opt-in) | Skips the browser route and runs with free OA, official TDM APIs, or `biblio.py queue` + manual `inbox/` ingestion |

`chain.py`, which follows citations, uses the [OpenAlex](https://openalex.org/) API, and no API key is needed.
Both `scholar.py` and `chain.py` run on the Python standard library alone; all environment variables for Polite Pool contact, rate-limit relief, and CiNii Research (`IMOZURU_MAILTO`, `IMOZURU_OPENALEX_API_KEY`, `IMOZURU_NCBI_API_KEY`, `IMOZURU_S2_API_KEY`, and `IMOZURU_CINII_APPID`) are optional, and Playwright plus Chromium are needed only when using the dedicated institutional-SSO browser in `access.py`.

## Usage

Ask Claude Code something like this. In Codex CLI, you can prefix the request with `$imozuru`.

```
芋づる式に調べて: 歌ってみたの MIX で、上手い人がどういう順番で処理しているか
(Dig into this: in vocal-cover mixing, in what order do skilled mixers apply their processing?)
```

```
Gaussian Splatting ってよく聞くけど全然わからない。論文とか解説の流れを掘ってほしい
(I keep hearing about Gaussian Splatting but have no idea what it is. Dig through the papers and explainers.)
```

```
/imozuru watch react
```

Results are saved to `~/research/<topic>/` in this form.

```
map.md               question, short title, research points, terms, people, venues, source table, next leads
log.md               per round: what was searched, what turned up, decisions and why
sources/             saved sources (immutable)
fetch-log.jsonl      fetch record (URL and OK/FAIL)
corpus.jsonl         URL state index built from fetch logs and sources (Gear 2+)
frontier.json        branch selection, issues, budget, and saturation probe state (Gear 2+)
jobs/                immutable per-attempt search logs (Gear 2+)
ledger/              facts, derived values, predictions, assumptions, rivals, experiments, and audit records (Gear 3)
article.md           standard Markdown synthesis manuscript (Gear 3)
extracts.json        extracts
report.html          extract page
queries.jsonl        every hit for every search query
candidates.jsonl     deduplicated unified bibliography from 7 academic DBs (scholar.py)
bibliography.bib     BibTeX bibliography export (biblio.py export)
bibliography.ris     RIS bibliography export (biblio.py export)
prisma-s.md          PRISMA-S 16-item search log (biblio.py prisma; also writes prisma-s.json)
paywall-queue.json   queue of unfetched paywalled papers (biblio.py queue; also writes inbox/*.meta.json templates)
access-config.json   per-topic opt-in access config (access.py init-config; fail-closed by default)
paper-checks.json    deterministic paper data integrity check records (paper_check.py)
digest.json          explanation for the detailed report
digest.html          detailed report (explanations at Lv1 to Lv3, plus the full search record)
view.html            single-topic editorial insight report (oversized audit trail split to view-audit.html)
watch-premises.jsonl user-approved premise-monitoring rules and alerts
synthesis.json       argument source data for cross-topic or standalone imogui.py runs
insight.md           cross-topic or standalone insight report (imogui.py)
insight.html         cross-topic or standalone insight page (imogui.py)
```

## Reading and looking back

The sources are shown in forms a person can read and judge for themselves.

### Extract page

A page that lists passages cut from the sources, point by point.
A sample is in `examples/demo/`, and this command tries the script on its own.

```sh
python3 skills/imozuru/scripts/report.py examples/demo
```

Why the passages are checked by machine is explained under "Why extracts are checked by machine" below.

### Detailed report

A page that explains the field in three versions for readers with different background knowledge.
Every sentence carries a quotation from a source as its evidence, and the full record of what was searched and what turned up comes with it.
Claude writes the explanation once the search has stopped, and `digest.py` checks every quotation against the sources before building the page.
Why it has two layers, explanation and record, is explained under "The two layers of the detailed report" below.

### Research dashboard

<img src="assets/screenshots/dashboard.webp" alt="The research dashboard. Topics are listed in the sidebar on the left, and the details of the selected topic are open on the right" width="720">

This page was added in 2.0.
The dashboard brings every investigation in the research folder (by default `~/research`) together on one page, one topic each.
A topic is one question and everything gathered for it, which is one folder inside `~/research`.

```sh
python3 skills/imozuru/scripts/dashboard.py ~/research
```

This writes `~/research/index.html`.
The home view summarises why each investigation stopped, where the sources came from, and how many rounds of following citations and links it took.
Choosing a topic in the sidebar opens its details: research points, rounds, sources, and documents; the detailed report and the extract page open inside the same view.
The sidebar search covers titles, questions, terms, people, and venues, and also matches hiragana and romaji.
The "?" button at the top right opens the help, which explains each part of the screen.
While a document is open, the button at the bottom left saves it as a PDF, and the speech-bubble button at the top right sends feedback to the author.
The dashboard's labels are in Japanese.

In 3.0, the dashboard also displays imogui insight reports (`view.html`, `view-audit.html`, and `insight.html`) and a Knowledge Map.
A circular toggle button at the top of the sidebar switches between imozuru (topic list and summary home) and imogui (insight list and Knowledge Map).
The Knowledge Map renders hierarchical shelves defined in `shelf.json` (see below) and uncategorised topics as a zoomable nested circle-packing view, letting users jump directly to cross-topic insights or individual topics.
When source files are updated after an insight report was built, an update badge (such as `原文 +N`) flags it for review.
In 3.1, the dashboard (`dashboard.py`) also includes the PRISMA-S search log (`prisma-s.md`) generated by `biblio.py prisma` in each topic's documents, bundle export (`--bundle`), and serving (`--serve`), while excluding internal record and configuration files such as `candidates.jsonl`, `paywall-queue.json`, and `access-config.json` from bundles.

### On a phone

Serving the dashboard lets you open it in a phone's browser.

```sh
IMOZURU_SERVE_TOKEN=<passphrase> python3 skills/imozuru/scripts/dashboard.py ~/research --serve 8765
tailscale serve --bg 8765
```

The server listens only inside the PC (127.0.0.1), and a page opens only with the passphrase in its URL.
From the phone, relay it to your own devices with Tailscale and open `https://<pc-name>.<tailnet>.ts.net/?k=<passphrase>`.
`<tailnet>` is the network name shown in the Tailscale admin console.
The environment variable `IMOZURU_SERVE_TOKEN` fixes the passphrase (16 characters or more).
Without it, the passphrase changes on every start, and an icon added to the home screen stops opening the page.

The served page can be installed as an app, on a phone and in Chrome or Edge on a PC.
The install button at the top right opens the browser's install prompt, or shows the steps for that browser.
The installed app opens without typing the passphrase.

## The companion skill imogui: dig, digest, absorb

What imozuru gathers is the "points" of original sources, not summarised.
Left as points, they can only be read side by side, and cannot be used as they are for judgement or design.
So the companion skill imogui digests the sources saved locally (`sources/`) and turns the points into one argument.
The design has two pillars: imozuru digs, and imogui digests.
Invoking `/imogui` directly starts synthesis immediately without waiting for approval.
For single topics, it uses the ledger + `article.md` + `view.html` engine (with a fast `--gear 2` lightweight mode that keeps strict quote and numeric checks while skipping the audit pack and blind test); for cross-topic synthesis and `shelf.json` Knowledge Map management, it uses the zero-dependency `imogui.py` script.

When imogui builds an argument, it keeps to these five rules.

- It does not organise the argument by the points of the request, and binds each conclusion in three layers: observation, mechanism, and principle.
- It registers the observations that a theoretical framework predicts before reading the facts.
- It states the rejected opposing explanation in the strongest form that a person who believes it would argue.
- It lists the assumptions and states, for each one, how the conclusion changes if it stops holding.
- It has a subagent or a separate thread, different from the conversation that designed the argument, audit it for leaps in logic and hidden assumptions.

Every fact in the argument is registered with a quotation and the line it came from in the sources.
`imogui.py` runs 10 checks by machine, including whether each quotation really exists near the given lines of its source, and stops without writing anything when even one fails.

Together, imozuru and imogui produce three pages from one investigation.
Each page answers a different question of the reader.

| Page | Made by | Contents | Question it answers |
|---|---|---|---|
| `report.html` (extract page) | imozuru | Passages cut from the sources, listed by research point | What does the original say? |
| `digest.html` (detailed report) | imozuru | Explanations at Lv1 to Lv3, plus the full search record | What is happening in this field? |
| `insight.html`, `insight.md` (insight report) | imogui | One argument to use for judgement and design | What is the conclusion, and which assumption, if it stops holding, changes it? |

In `insight.html`, the footnotes in the text open the six lines before and after the quoted line in the local source.
`insight.md` is the same argument in Markdown.

In Claude Code, ask like this once the investigation is done.

```
/imogui 集めた原文から洞察を出して
(Pull insights out of the sources we gathered.)
```

In Codex CLI, put `$imogui` at the start of the request.
Choose one of three profiles according to the number of sources and the purpose.

| Profile | When to use it |
|---|---|
| `light` | About 3 to 10 sources, as short-turnaround material for a judgement |
| `standard` (default) | About 10 to 40 sources, an ordinary synthesis of an investigation |
| `deep` | Major decisions, or topics that need counter-evidence and further checks. Assumptions the audit leaves unverified are checked with one more round of imozuru or a recalculation before the argument is revised |

The argument is assembled in `synthesis.json` in the topic folder, and only one that passes the checks becomes `insight.md` and `insight.html`.

imogui runs on the Python 3.10+ standard library alone and does not import imozuru's scripts.
So it also works if you copy only `skills/imogui/`.
If you point `--sources` at a folder holding your materials, it can run the same checks and build on primary sources that imozuru did not collect.
The materials it reads must be UTF-8 text, such as Markdown or a `.txt` already extracted from a PDF.
The flow is that an agent fills in the skeleton of `synthesis.json` written by `init`, `check` verifies it, and `build` writes the result once it passes.

```sh
python3 skills/imogui/scripts/imogui.py init ./topic
python3 skills/imogui/scripts/imogui.py check ./topic --sources ./topic/sources --strict
python3 skills/imogui/scripts/imogui.py build ./topic --sources ./topic/sources
```

`--sources` can only point to a folder inside the topic folder.
When an insight report exists, `dashboard.py` shows it at the top of each topic's documents, and includes it in the bundle export (`--bundle`) and in serving (`--serve`).

### Three-layer structure across topics

In addition to single-topic synthesis, imogui supports a three-layer structure that combines topic sources, hierarchical shelves in `shelf.json` directly under the research folder (default `~/research`), and cross-topic insights under `insights/<slug>/` to extract shared principles across multiple topics.
With the `shelf` subcommand, users can organise parent/child categories and multi-category membership in `shelf.json` without moving topic folders on disk.
The `catalog` subcommand lists existing insight reports together with whether any underlying sources have changed since each build (`stale`).
For cross-topic insights, the flow is the same: an agent fills in the `synthesis.json` skeleton created by `init`, runs `check` and `build`, and manages shelves and freshness with `shelf` and `catalog`.

```sh
python3 skills/imogui/scripts/imogui.py init ~/research/insights/shared-principles --topics topic-a topic-b --category design
# Have the agent fill in the synthesis.json skeleton before running check and build
python3 skills/imogui/scripts/imogui.py check ~/research/insights/shared-principles --research-dir ~/research --strict
python3 skills/imogui/scripts/imogui.py build ~/research/insights/shared-principles --research-dir ~/research
python3 skills/imogui/scripts/imogui.py shelf set ~/research design --name Design --add-topic topic-a --add-topic topic-b --add-insight shared-principles
python3 skills/imogui/scripts/imogui.py shelf tree ~/research
python3 skills/imogui/scripts/imogui.py catalog ~/research
```

## Design

### Why it does not summarise

Kuhlthau (1991) describes how summarising in detail during the confused early stage of a search invites premature closure and gets in the way of the search process.
So while it is searching, imozuru stops at pointing to where things are in the sources.
Explanation is written only after the stop decision, in the detailed report.

### When to stop

There are two conditions.
The first is that every point has a location in a source, following HALT by Roh and Han (2026), which decides when to stop by whether the evidence is in.
To keep the points from all being answerable without reading a source, at least one carries a condition from the request's own wording, and more than half cannot be answered without reading a source.

The second is saturation: if 70% or more of the sources the two searchers list are already on the map, the search stops.
This borrows the idea of estimating a total from the overlap between two independent searches (Kastner 2007), and the 70% is a provisional threshold set through trial runs.

### Why it does not commit to one direction

According to Zhou et al. (2026, HypoSearch), when several directions are still possible, AI search tends to pick one and keep choosing it in later searches until it fails.
So when unsure, imozuru runs two searchers with different hypotheses and compares the results before moving on.

### Fields without papers

In fields with few papers, such as painting techniques or audio mixing, much of the know-how lives in personal blogs and videos.
imozuru follows those the same way it follows papers, so each saved source gets one of the following labels, and which to trust is up to the user.

- [Paper] peer-reviewed or conference papers, arXiv preprints
- [First-hand] a record by the person who did it (the process of trying, making, or measuring it themselves)
- [Observation] notes on someone else's work or methods
- [Roundup] articles that collect or restate others' findings
- [Official] documents from the maker of the tool or product

### Why extracts are checked by machine

Dozens of saved sources leave the user with no idea where to start.
So, following extracting from Ellis's model, the skill builds a page that cuts the relevant passage from a source for each point.
So that no paraphrase slips in when Claude cuts out the passages, `report.py` checks that each extract appears verbatim at the given lines of its source, and if even one word differs, it does not build the page.

### The two layers of the detailed report

The detailed report was added in 2.0.
Extracts alone do not tell a newcomer what the terms mean or what to read first.
So after stopping, the skill builds a detailed report with two layers: explanation and record.
The explanation comes in three levels.

- Lv1: what happens, for readers with no background.
- Lv2: the mechanism, for readers who know a neighbouring field.
- Lv3: where the standard account has been revised and what is still open, for specialists.

At every level, each sentence carries a verbatim quote from a source as its evidence.
`digest.py` checks those quotes the same way as the extracts, and refuses to build the page if any sentence lacks one.
The record is assembled by machine from every hit of every query and from the fetch results, so it shows everything that was searched and found, including queries that found nothing.

## Where the rules come from

`skills/imozuru/references/theory.md` lists which paper, and which part of it, each rule in the skill comes from (in Japanese).

## Cautions

- The searchers search the web, so the content of your question leaves your machine as search terms. Don't use the skill for research involving confidential or personal data.
- The skill does not use ways around paywalls, and sources it cannot reach are reported as "not reached".
- Saved sources are copies for reading locally, so please don't redistribute them.
- The fetching scripts only fetch http(s) URLs, and never fetch local or internal addresses (127.0.0.1, 192.168.x.x and so on), so that a crafted URL in search results cannot read services running on your machine. Some VPN and proxy tools resolve even public site names to internal addresses, and then nothing can be fetched. Only in that case, set the environment variable `IMOZURU_ALLOW_PRIVATE=1` to turn this address check off. For proxy setups whose DNS returns addresses in `198.18.0.0/15` (benchmarking space), `IMOZURU_ALLOW_FAKE_IP=1` permits resolved hostnames in that range (never IP literals); both environment variables are user-only and must never be set by an agent. When using a proxy, the proxy resolves the hostname, so pinning the connection to a checked IP cannot prevent DNS rebinding.
- `access.py init-config --i-accept-terms` and `access.py login` are user-only operations that the user runs manually after reviewing institutional and publisher terms of use (never run by an agent); keep fetched papers strictly within personal research use under your subscription terms.

## License

MIT
