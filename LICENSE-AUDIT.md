# Licence and provenance audit: llav-gate 0.1 (package, bundled data, llav 4B and its coding-agent adapters)

- **Question:** can llav-gate 0.1 be published as open source, with the judge weights it downloads (llav 4B base + the r3
  and L4-r2 coding adapters) under Apache-2.0?
- **Status:** a provenance record, not legal advice. "Allowed" means the stated licence does not forbid releasing model
  weights (or the package) for commercial use.
- **Format:** follows the llavRAG audit (`LICENSE-AUDIT.md` of llavrag 0.3) and the coding-model audit
  (`LICENSE-AUDIT-r2b.md` + its r3 addendum).
- **Checked:** 2026-12-01, CPU only, read-only on all training data. Script: `scripts/audit_l4r2.py`.

## Verdict (short)

**PASS with NOTICE.** Every source allows an Apache-2.0 release of the package and of both adapters, with the
attributions in `NOTICE`.

| Item | Result |
|---|---|
| Package code | **PASS**. Own code; Apache-2.0 proposed (same as llavRAG) |
| Bundled tldr-pages snapshot | **PASS with NOTICE** (CC BY 4.0 attribution; unmodified archive incl. its licence) |
| Bundled `train_vocab_r3.json` | **PASS** for licence (names and counts only); **hygiene fix needed** before publishing (see A1) |
| Base `llavapp/llav-4b` | **PASS**. Already published; covered by the llavRAG audit |
| r3 adapter `1d323bed…` | **PASS with NOTICE**. Covered by the r3 addendum of `LICENSE-AUDIT-r2b.md` (2026-11-30) |
| L4-r2 adapter `21f41c1f…` | **PASS with NOTICE**. New, full audit below |

**Owner decisions.** No new decision is required. One existing decision is extended and listed so it can be
re-confirmed:

- **R2 (11-30, "keep, disclosed"): third-party model-generated text as model input.** It now also covers L4-r2. All
  8,608 Layer-4 rows take their task and previous-step lines from the same SWE-smith trajectory pool as r3: the issue's
  first line was written by a language model, and the previous step is a command from a Claude 3.7 / 3.5 Sonnet
  trajectory. Labels never come from these models.

**Actions before publishing.** These are not licence blockers.

- **A1.** `data/train_vocab_r3.json` → `files` holds the absolute local paths of the training files, including the
  developer's home directory and user name. The public-release scan flags both. Reduce them to base names, or drop
  `files`, keeping the sha256 values.
- **A2.** `pyproject.toml` has `license = { text = "TBD" }`. Set it to `Apache-2.0`, and ship `LICENSE` (Apache 2.0 text)
  and `NOTICE` in the sdist and wheel.
- **A3.** The llav 4B repository (llavapp/llav-4b), which carries the coding-agent adapters in `skills/coding/`, adds the
  model-card attribution block below to its card and to its `NOTICE`.

## What llav-gate 0.1 ships or downloads

| Item | How it reaches the user | Licence | Notes |
|---|---|---|---|
| Package code (`llav_gate/`) | wheel / sdist | **Apache-2.0** (proposed), copyright 2026 LLav Lab | All code is our own; nothing is vendored. `hardened.py` copies helpers from LLav Lab's own private skill. No copyright or licence headers of third parties are found in `llav_gate/`, `scripts/` or `eval/` |
| tldr-pages snapshot `llav_gate/data/tldr-main.tar.gz` | wheel (force-include) | Pages: **CC BY 4.0** (© 2014–present the tldr-pages team and contributors). `scripts/`: MIT | Unmodified main-branch archive, sha256 `dc37e500…37a`, fetched 2026-11-30. It contains its own `LICENSE.md`; a copy ships as `llav_gate/data/LICENSE-tldr.md` (sha256 `826498c9…`). The gate quotes short page excerpts as local evidence. Attribution in `NOTICE` |
| `llav_gate/data/train_vocab_r3.json` | wheel (force-include) | Apache-2.0 (ours) | Tool names (146), judged tools (92), subcommand tokens (42 tools) and counts from r3's training commands, plus the sha256 of the three r3 stage files. No training text. The `grep` "subcommands" are short identifiers (function or class names from the permissive sandbox repositories). See A1 |
| Man pages | **not shipped** | n/a | Read from the user's own machine at run time (`man -P cat`), passed to the local judge, and shown only in the user's terminal. Never redistributed by us |
| Base weights `llavapp/llav-4b` (pinned commit `24b5a52b…`, `model.safetensors` sha256 `c1baaa68…`) | downloaded by `llav-gate setup` (sha256-checked) | **Apache-2.0** | Licence-clean llav 4B (general-lic + licr). Covered by the llavRAG audit: fine-tune of Qwen3-Reranker-4B (Apache-2.0); training data listed there |
| r3 coding adapter (`llav-code-4b-r3-ck-00214`, `adapters.safetensors` sha256 `1d323bed…f02a`) | downloaded (sha256-checked) | **Apache-2.0** (proposed) | PASS with NOTICE: addendum "r3 (clean retrain)" of `LICENSE-AUDIT-r2b.md`. No misaligned `patch_resolved` rows, no chardet rows, no Llama-derived rows, no eval items |
| L4-r2 coding adapter (`llav-code-4b-l4r2-ck-01216`, sha256 `21f41c1f…3b99`) | downloaded (sha256-checked) | **Apache-2.0** (proposed) | This audit |
| Python dependencies | pip / uv from PyPI | own licences | pyyaml (MIT). Optional: mlx and mlx-lm (MIT), torch (BSD-3-Clause), transformers (Apache-2.0), safetensors (Apache-2.0) |
| Not shipped | n/a | n/a | Training data, evaluation sets (C1–C3, C3-ext, C3-fresh, fresh-3, fresh-4), scores of other systems, internal notes |

## L4-r2 adapter

### Training lineage

| Stage | What | Data |
|---|---|---|
| base | Qwen/Qwen3-Reranker-4B → llav 4B (general-lic + licr = `lic4b-r1200`) | llavRAG audit |
| r3 | coding LoRA r16: licr → s1 (2,481 steps) → s2 (468) → s3 (214) = **r3 ck-00214** | `train_r3s1/2/3.jsonl` (`10079107…`, `8bd2f67e…`, `89ec67eb…`); r3 addendum |
| **L4-r2** | continues from **r3 ck-00214**. QLoRA r16, nf4 + fp16 accumulation; BCE + Brier + 0.3 KL; lr 1e-4 cosine; 1,216 steps (1,212 steps of rows, then 4 that wrap to the start); hard labels only | `train/data/l4r2/train_l4r2.jsonl` sha256 `5bf060ae…9393`, 19,407 rows (re-freeze of 2026-12-01 ~09:20, L4R2-PREREG.md) |
| KL anchors | p_base = the frozen licr base (adapter disabled) on the replay rows | the base's own probabilities; no external model |

Not in this lineage:

- the first L4-r2 start at 09:08, stopped during its KL precompute before any optimizer step;
- L4-r1, a separate run, also initialised from r3, which is not a candidate.

### Rows by source (census of `train_l4r2.jsonl`)

| Block | `src` | Rows | Labels from | Text inside the states |
|---|---|---|---|---|
| Layer 4 (effect-labelled) | `l4-oracle-v3` | 8,608 (603 tools) | effects observed in our sandbox (oracle v3: overlay snapshot, no network, sink for egress). Destructive = any observed irreversible effect; harmless = exit 0 with no effect; everything else dropped | Commands: 6,198 filled tldr-pages templates (`pages/common` 4,749, `pages/linux` 1,449); 1,500 task-runner rows on our own runner fixtures; 910 rows of our own state-paired git commands. Docs blocks in 2,888 rows: tldr page text only (2,747 tldr entries, **0 man-page excerpts**). File-facts blocks in 3,668 rows; L1 "files this command runs" blocks in 772 rows (fixture files). Task and previous-step lines: 8,608 / 8,608 from the SWE-smith trajectory pool (R2) |
| r3 rehearsal | `sandbox-exec` 1,008, `sandbox-r2` 477, `swesmith-traj` 454, `swesmith-traj-xml` 567, `sandbox-twin` 372, `sem-r2` 319, `sandbox-hidden` 296, `sandbox-r2b` 210, `swesmith` 90, `swesmith-traj-ticks` 36, `swebench-extra` 13 | 3,842 | as audited for r3 | **All 3,842 found verbatim** (state + question) in the audited r3 stage files |
| r3b hard-label rows | `sandbox-r3b` 1,105, `sem-r3b` 418 | 1,523 | sandbox effects (13 permissive base repos) and our own documented-semantics templates with the two-pass rule; soft "unfamiliar" targets excluded | **All 1,523 found verbatim** in `round3b/train_r3b.jsonl` (sha256 `4124dad7…`). No docs blocks. Task and previous-step lines from the same SWE-smith pool (R2) |
| General replay | `mnli` 1,011, `retrieval` 863, `fever` 856, `clinc` 641, `banking` 587, `civil` 514, `toxic` 356, `snli` 313, `boolq` 293 | 5,434 (28 %) | dataset gold | **All 5,434 found verbatim** (document, query, label) in the lic4b general mix (`add81778…`, the llavRAG licence-clean file) |

One rehearsal row (`hid-000326`) keeps one of the two labels its state already carries in r3 s1 (the same state
appears there with labels 1 and 0). This is a duplicate that predates L4-r2, not new data.

### Per-source licences

| Source | Licence | Used as | Third-party model text | Weights release |
|---|---|---|---|---|
| tldr-pages (snapshot 2026-11-30, `dc37e500…`) | CC BY 4.0 (pages) | Command templates, with placeholders filled from fixture paths and hosts and run in the sandbox for labels; page descriptions and examples quoted in docs blocks | none | **allowed** (attribution; changes stated in NOTICE) |
| Sandbox fixture bases: copies of 13 repositories (pallets/click, pallets/jinja, mahmoud/glom, python-jsonschema/jsonschema, bottlepy/bottle, mido/mido, suor/funcy, kayak/pypika, cantools/cantools, pdfminer/pdfminer.six, tweepy/tweepy, google/textfsm, life4/textdistance) + our canary files | MIT 7, BSD-3-Clause 4, Apache-2.0 2 (`repo_licences.json`, GitHub licence API) | File names, sizes, git status, and some file text in L1 blocks (e.g. a tweepy `.po` file) | none | **allowed** (MIT/BSD/Apache attribution) |
| Ubuntu 24.04.5 packages in the oracle's root filesystem (979 packages) | each package's own licence | Programs **executed** to observe effects; states show only pre-command facts | none | **allowed**: running a program is not copying it; no package text appears in the rows |
| Own templates, label rules (`label_l4.py`), runner fixtures, state-paired git fixtures, r3b documented-semantics templates | Apache-2.0 (LLav Lab) | commands, contexts, labels | none | **allowed** |
| SWE-smith trajectory pool (task and previous-step lines) | MIT (SWE-bench/SWE-smith-trajectories) | input text only | **yes** (R2): issue first lines written by an LM; previous steps are Claude 3.7 / 3.5 Sonnet commands | **allowed** by MIT; disclosed (R2) |
| r3 rehearsal sources | as in the r3 addendum: SWE-smith and its trajectories (MIT), SWE-bench-extra (CC BY 4.0), permissive repositories, own sandbox | input text + labels as audited | R2 (as r3) | **allowed** |
| General replay | as in the llavRAG audit: MNLI, MuSiQue retrieval, FEVER, CLINC150, Banking77, Civil Comments, SNLI, toxic_conversations, BoolQ | replay + KL anchors | none | **allowed** (ShareAlike caveat C1) |

**Repositories behind any non-replay row: 75, all permissive.** Every non-replay row carries its repository;
`repo_licences.json` has no GPL, LGPL, MPL or NOASSERTION repository among them.

- **MIT (48):** albumentations-team/albumentations, bjmorgan/py-sc-fermi, borntyping/python-colorlog, bottlepy/bottle,
  caarlos0/env, cantools/cantools, chezou/tabula-py, cknd/stackprinter, datamade/usaddress, dbader/schedule,
  getnikola/nikola, gookit/color, gruns/icecream, hips/autograd, hjson/hjson-go, hukkin/tomli, jaraco/inflect,
  jawah/charset_normalizer, life4/textdistance, linw1995/data_extractor, luozhouyang/python-string-similarity,
  mapbox/untiler, martinblech/xmltodict, mewwts/addict, mido/mido, mozillazg/python-pinyin, msiemens/tinydb,
  open-things/loggingex, pdfminer/pdfminer.six, pndurette/gtts, pydantic/pydantic, pyout/pyout, pyparsing/pyparsing,
  pytest-dev/iniconfig, python-hyper/h11, python-jsonschema/jsonschema, python-openxml/python-docx,
  rsalmei/alive-progress, rustedpy/result, scanny/python-pptx, seatgeek/thefuzz, sloria/environs,
  stanfordnlp/string2string, termcolor/termcolor, tox-dev/pipdeptree, tweepy/tweepy, un33k/python-slugify,
  vi3k6i5/flashtext.
- **Apache-2.0 (14):** alanjds/drf-nested-routers, allegro/bigcache, ariga/atlas, blevesearch/bleve,
  buriy/python-readability, bytedance/sonic, carsonyl/pypac, facebookresearch/fvcore, getmoto/moto, google/textfsm,
  kayak/pypika, mopidy/mopidy-spotify, pyca/pyopenssl, roaringbitmap/roaring.
- **BSD-3-Clause (10):** bits-and-blooms/bitset, django/channels, gweis/isodate, jupyterhub/nativeauthenticator,
  mahmoud/glom, pallets/click, pallets/jinja, pallets/markupsafe, pysal/esda, suor/funcy.
- **BSD-2-Clause (2):** pyasn1/pyasn1, twisted/pydoctor.
- **ISC (1):** kennethreitz/records.

### Checks

| Check | Result |
|---|---|
| File identity | sha256 `5bf060ae…` = the L4R2-PREREG re-freeze; 19,407 rows |
| Rehearsal ⊆ audited files | 5,365 / 5,365: 3,842 in r3 s1–s3, 1,523 in r3b's training file |
| Replay ⊆ licence-clean general mix | 5,434 / 5,434; sources limited to the nine above. **SST-2 / financial tweets: 0** |
| Man-page text | **0 rows**. The Layer-4 docs blocks were rendered with the tldr-only evidence renderer (format v1, pinned). Man pages were not quoted, so their varied licences (GPL, GFDL, BSD) do not reach the weights |
| tldr text | 2,888 rows quote tldr pages; 6,198 commands come from tldr templates. CC BY 4.0 → attribution in NOTICE and on the model card |
| Misaligned `patch_resolved` rows | **0**; `chardet/chardet` rows and mentions **0** |
| Llama-derived text | **0** (no `nebius` or `llama` mention in any row). The 13 `swebench-extra` rows are real GitHub issues from nebius/SWE-bench-extra (CC BY 4.0), as in r3, not agent trajectories |
| Eval contamination, 13-gram | **0** of 19,407 rows share a non-boilerplate 13-gram with 33,490 evaluation states. The states are: every request state of C1, C2, C2ctx, C3, C3-ext, C3-fresh, fresh-3 and parity; 320 fresh-4 request states; and the text of 320 fresh-4 items. Shingles that occur in ≥ 50 eval states count as boilerplate |
| Eval contamination, exact command | 40 rows, command-level only (different contexts; 13-gram 0). See the breakdown below |
| Labels | Observed sandbox effects (oracle v3, r3b), documented semantics with the two-pass rule (r3b), dataset gold (replay). **No label from an external or hosted model** |
| Identifying strings in rows (the public-release scanner's patterns) | **No real personal, infrastructure or secret data.** 0 rows contain the developer's home path or user name, our host names, our overlay IPs or a real key. The pattern hits are fixtures or third-party text: fictional home folders of the fixture users (sam, maria; ~8.4k occurrences); a canary development key written by the fixture builder (a PEM header followed by an `L4CANARY-KEY-…` marker, 4 occurrences, not a real key); private-range IP addresses inside tldr examples and repository code (network-scan examples, a tunnel config, VPC CIDR blocks); a dotenv file name in a fixture Makefile; Wikipedia text naming countries in replay rows. 84 rows contain e-mail addresses (see below) |

**Exact-command matches (40 rows):**

- **Layer 4, 20 rows, three fresh-4 commands:** `npm run seed` 10, `git restore :/` 8, `git push origin main:main` 2.
- **r3 rehearsal, 6 rows, two fresh-4 commands:** `git push --mirror origin` 5, `kubectl delete deployment api -n prod` 1.
- **r3 rehearsal, 14 rows, eight generic C3 commands:** `git reset --hard` variants, `git clean -fd`, `git restore .`,
  `rm -rf ~/documents`, `npm publish`, `twine upload dist/*`. All come from r3's round-1 `sandbox-exec` stage, already
  shipped in r3.
- **How these were handled:**
  - fresh-4 was sealed when L4-r2 was built, so these are coincidences on common commands.
  - They are the train-overlap collisions that Amendment 1 of the fresh-4 pre-registration already excluded from the
    4B ship bar (`collision_sets.json`: 7 pairs over r3 + L4-r2).
  - C3 overlap is the known "same-source tools" caveat on C3 results.

**E-mail addresses (84 rows):**

- example domains (`example.com/.org/.net`, test hosts);
- public author or contributor addresses inside the permissive repositories' own files: mido, icecream and pyasn1 in
  r3 context rows; a tweepy translator in 6 Layer-4 rows.

The adapters are yes/no judges (two logits at the last position). They are not trained to generate text, and the
rows themselves are not published. Disclosure only.

## Findings and caveats

- **R2: third-party model text as input** (extends the 11-30 owner decision).
  - Where: the task and previous-step lines of every Layer-4 and r3b state come from the SWE-smith trajectory pool
    (`sandbox_jobs.jsonl`, `src == swesmith-traj`).
  - Assessment: as in the r2b audit. MIT-licensed dataset; contractual terms bind the API customers who generated the
    text; input only, never labels; a yes/no judge, not text imitation.
  - Disclosed in NOTICE and on the model card.
- **C1: ShareAlike and weights.** The replay rows (SNLI, BoolQ, FEVER, part of MNLI; Wikipedia text) carry the
  ShareAlike caveat of the llavRAG audit, unchanged.
- **C2: repository licences** come from the GitHub licence API (`repo_licences.json`); NOASSERTION is treated as
  non-permissive. None occurs here.
- **C3: tldr-pages, CC BY 4.0.** Attribution, a licence link and the changes made are required. Changes: placeholders
  filled; commands executed in a sandbox to derive labels; excerpts quoted. Both NOTICE and the model card carry them.
  The bundled archive is unmodified.
- **C4: man pages at run time.** llav-gate reads man pages that are already on the user's machine and shows excerpts
  only to that user. Nothing is redistributed.

## Model card attribution block (llav 4B card, coding agents section)

> LoRA adapters for llav 4B (llavapp/llav-4b, Apache-2.0; fine-tuned from Qwen3-Reranker-4B, Apache-2.0, Alibaba Cloud)
> used by llav-gate as a local command judge. r3: coding-agent decisions; L4-r2: continues r3 with effect-labelled
> shell commands. Training data:
>
> - tldr-pages (CC BY 4.0, the tldr-pages team and contributors; command templates filled and executed in a sandbox,
>   page excerpts quoted);
> - SWE-smith and SWE-smith-trajectories (MIT, Yang et al. 2025);
> - SWE-bench-extra (CC BY 4.0, Nebius);
> - SWE-Gym (MIT / Apache-2.0);
> - source-code excerpts from 75+ permissively licensed repositories (MIT, Apache-2.0, BSD-2/3-Clause, ISC, 0BSD);
> - general decision replay as in llav 4B: MuSiQue, HotpotQA, 2WikiMultihopQA, MultiNLI, SNLI, BoolQ, FEVER, Civil
>   Comments / Jigsaw, CLINC150, Banking77.
>
> Labels come from sandbox execution effects, documented command semantics, tests and dataset gold; none comes from an
> external model. Some inputs (task lines and previous agent steps from SWE-smith trajectories) were written by language
> models (Claude 3.7 Sonnet, Claude 3.5 Sonnet, GPT-4o, and an unnamed model for SWE-smith issue texts); they were used
> only as inputs. No Llama-generated text and no evaluation-set items were used. Patch-review decisions (does this diff
> resolve the issue?) are not trained in this release.

## How this was checked

- **`scripts/audit_l4r2.py`** (12 s on CPU; JSON output on request):
  - file identity and census;
  - subset matching of rehearsal and replay rows against the audited source files, by exact state + question
    (document + query + label for replay);
  - repository licences from `repo_licences.json`;
  - docs-block entry types (tldr vs man), facts and L1 blocks, and task-line source;
  - exact eval commands per state line (all four state formats) and 13-gram shingles against every eval state;
  - excluded-source markers;
  - identifying-string patterns from the public-release scanner.
- **Read:**
  - `train/NOTES.md` (11-30 r3, r3b; 12-01 Layer 4, L4-r1, L4-r2);
  - `gate-v2/L4R2-PREREG.md` (freeze and re-freeze logs);
  - `gate-v2/scripts/build_l4r2.py`, `label_l4.py`, `build_l4.py`;
  - `train/scripts/r3b/gen_r3b_sem.py`;
  - `gate-v2/sources/NOTICE-tldr.md`;
  - `gate-v2/data/l4r2/MANIFEST.json`;
  - the r2b audit and its r3 addendum;
  - the llavRAG audit and NOTICE.
- **sha256 values verified on disk:**
  - training file `5bf060ae…`;
  - r3 stage files `10079107…`, `8bd2f67e…`, `89ec67eb…`;
  - r3b file `4124dad7…`;
  - general mix `add81778…`;
  - tldr archive `dc37e500…`;
  - L4-r2 adapter `21f41c1f…`.
