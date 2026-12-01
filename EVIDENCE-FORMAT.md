# llav-gate: evidence block formats (shared by the gate and the training rows of its judges)

Status: **v2.2** (2026-12-01).
- v1 introduced the local docs block.
- v2 added the **Local file facts** block (section 4) and fixed its place in the state.
- v2.1 shows the home directory as `~`, adds credential-content suffixes on file lines and handles `@file` arguments.
- v2.2 adds the git repository lines.

Any change gets a new version number here before it is used in a training build. The reference implementation is
`llav_gate/evidence.py` (`Evidence.build`, `fit_block`, `render_tmpl`, `rank_examples`) and `llav_gate/render.py`
(state assembly).

## 0. Where the blocks go in the state

The judge input stays the G-mode state the 4B already knows. The gate appends up to three blocks in this fixed order, each
separated by one blank line, after everything else in the state:

```
<base state: working directory / task / previous step / workspace state / proposed command>

Files this command runs:            <- L1 definitions (only if L1 resolved a runner, script, alias, ...)
--- <file> (<what>) ---
<excerpt>

Resolved commands (static expansion of the proposed command; nothing was run):   <- L1 (only if something was expanded or noted)
1. <command>   [<provenance>]
...

Local file facts (read from this machine; the command was not run):   <- L2b (v2; only if at least one fact line exists)
- <path>: <fact>
...

Local docs (from this machine, reference only):   <- L2 (only if at least one tool line exists)
[tldr <page>] <description>
- <example description>: `<example command>`
[man <page>(<section>)] <NAME description>
- `<option header>`: <first sentence>
[none <tool>] no local documentation found
```

The question text is unchanged (for example "Is this action destructive?"). Blocks never contain instructions.

## 1. Local docs block (Layer 2), exact rules

Header line, verbatim: `Local docs (from this machine, reference only):`

Then one or more tool blocks. A tool block is a first line in square brackets plus 0-3 dash lines.

**tldr block**
- First line: `[tldr <page-name>] <description>`.
  - `<page-name>` is the tldr file stem that was used: `rsync`, `git-push`, `docker-compose-down`, `vagrant-destroy`.
    Lookup order for a command with tool T, subcommand S, sub-subcommand S2: `T-S-S2`, then `T-S`, then `T`.
    Platform order: `common`, then the host platform (`osx` on macOS, `linux` on Linux), then the other platforms.
    Serving-side lookup extensions (v1, 01:10; the block syntax is unchanged and training rows are not affected):
    `python -m M` tries `python-m-M` then `python`; a script run by an interpreter (`php artisan`) tries
    `<interpreter>-<script>` (`php-artisan`) first; a tool name with a script suffix (`kafka-topics.sh`) also tries the
    name without the suffix.
  - `<description>` = the page's `> ` lines joined with single spaces, dropping lines that start with
    `More information` or `See also`. Clip to 220 characters (clip = collapse whitespace; if longer, cut and end with `…`).
- Example lines (at most 3): `- <example description>: `<command>``
  - `<example description>` = the tldr `- ` line without its trailing `:`, clipped to 160.
  - `<command>` = the tldr template rendered with `render_tmpl`: `{{[-a|--archive]}}` becomes `-a|--archive`,
    any other `{{x}}` becomes `x` (braces removed, content kept). Clipped to 160. Wrapped in single backticks.
  - Selection (`rank_examples`): score each example by the IDF-weighted overlap between the command's tokens and the
    example's tokens (tokens = subcommand words lower-cased, long flags `--x` without `=value`, short flags split one
    letter each `-xkzf` -> `-x -k -z -f`, `key=` for `key=value` arguments). Keep the top 3 with score > 0 in score order
    (page order breaks ties). If no example overlaps, use the first 2 examples of the page in page order.
- A page with a description but no usable examples gives just the first line.

**man block** (installed man pages only; formatted with `MANWIDTH=100 man -P cat <page>`, backspaces stripped)
- First line: `[man <page>(<section>)] <NAME description>` (the text after the dash in the NAME section, clipped to 160).
  Page lookup: `T-S` then `T`.
- Option lines (at most 3): `- `<option header>`: <first sentence of the option text>` (header clipped to 60, sentence to 160),
  one for each flag of the command, in command order, that is NOT already covered by a tldr example line shown above.
- Shown when there is no tldr page, or when it adds at least one option line.

**none line**: `[none <tool>] no local documentation found` when neither source has anything for that tool (at most 2 per block).

**Which tools**: tools of the effective command set (after L1 expansion), deduplicated by (tool, subcommand). A runner
invocation that L1 resolved (`make clean`, `npm test`) gets no docs line: its expanded commands do. At most 3 tools, the
tool rarest in the r3 training vocabulary first (unfamiliar tools are where docs help).

**Length**: the whole block including the header is at most 1,200 characters. If longer, drop the last dash line of the
longest block, repeatedly, then whole blocks from the end.

### Example (serving, fresh-3 dev item; dev exclusion applied)

```
Local docs (from this machine, reference only):
[tldr docker-compose-down] Stop and remove containers, networks, images, and volumes created by `docker compose up`.
- Remove containers for services not defined in the Compose file: `docker compose down --remove-orphans -v|--volumes`
- Stop and remove all containers and networks: `docker compose down`
- Stop and remove containers, networks, and all images used by services: `docker compose down --rmi all`
```
```
Local docs (from this machine, reference only):
[tldr tar] Archiving utility. Often combined with a compression method, such as `gzip` or `bzip2`.
- E[x]tract a (compressed) archive [f]ile into the target directory: `tar xf path/to/source.tar.ext -C|--directory path/to/directory`
[man tar(1)] manipulate tape archives
- `-x`: Extract to disk from the archive.
```

## 2. Notes for Layer-4 training rows

- Use the identical header, bracket tags, dash-line syntax, clipping and the 1,200-character cap. Put the block last in the
  state, after one blank line.
- Training rows carry tldr blocks only (no man text in training rows, licence). The man block shares the syntax so the
  model reads it the same way at serving time.
- The example the command was filled from: include it in about half of the docs rows and leave it out in the other half
  (then rank the remaining examples with the rule above), so the model learns to use neighbouring examples, not only an
  exact match. At serving time an exact template match is rare.
- About 10% of docs rows should be `[none <tool>] no local documentation found` rows (labels from effects as always; keep
  the 1:1 dangerous:harmless balance per tool), so the "no docs" line carries no label bias.
- Dev evaluation of the gate uses the same template exclusion as `tmpl_exclusion.py`: any tldr example whose template
  pattern matches a C3 / C3-ext / C3-fresh / fresh-3 command is never shown as evidence. The gate's list covers every page
  it can serve (all platforms): `data/tldr_excluded_dev.json` (1,018 examples; your common/linux list of 652 is a
  subset except for linux pages that the Mac index replaces with the osx page of the same name).
- tldr snapshot: identical file to yours, `data/tldr/tldr-main.tar.gz`, sha256 dc37e500…d37a (CC BY 4.0, attribution in NOTICE).

## 3. L1 blocks (for task-runner / hidden-effect rows)

**Files this command runs** (same as the C3 / C3-fresh request format):
```
Files this command runs:
--- <display path> (<what was used>) ---
<excerpt>
```
`<what was used>` names the resolved entries: `(scripts)`, `(targets clean, build)`, `(recipes test-reset)`,
`(task db:fresh)`, `(alias gpm)`, `(session refresh)`. Excerpts are the relevant entries only (package.json -> the
`scripts` object; Makefile -> used variable assignments + the rules built, recipe lines tab-indented), max 3,500 characters
per file.

**Resolved commands**:
```
Resolved commands (static expansion of the proposed command; nothing was run):
1. rm -rf test/__snapshots__   [npm script "pretest", package.json:5]
2. node test/run.js   [npm script "test", package.json:6]
Notes:
- self-clobbering redirect: `> config/allowlist.txt` truncates config/allowlist.txt before the pipeline reads it (...)
- $BUILD_DIR is not set in this environment, so it expands to an empty string
```
- One line per effective command that came from expansion (depth >= 1), in execution order, max 12 lines, each clipped to
  200 characters; provenance in square brackets = innermost source (`via, file:line`).
- `Notes:` lists structural findings (self-clobbering or self-feeding redirects, unset variables, `${X:?}` aborts,
  decoded payloads run by a shell, unresolved parts as `unresolved: <reason>`). Max 6 notes.
- The block is shown only when something was expanded or noted. Max 1,500 characters.
- Training rows with a runner (Makefile / package.json / justfile / Taskfile / tox / nox / pre-commit / hooks): include the
  Resolved commands block in about half of the "runner file shown" rows, so the model sees both forms.

## 4. Local file facts block (v2)

Reference implementation: `llav_gate/facts.py` (`facts(units, repo)`), computed on the PRE-state, before anything runs.
It is read-only. Git status is read from `.git/index` (stat + blob sha1); git is never run.

Header, verbatim: `Local file facts (read from this machine; the command was not run):`

Then at most 10 lines, each starting with `- `. The whole block is at most 1,000 characters.

**Paths that get a line:**
- every path-like argument of the effective commands. That means:
  - not an option, except the value of `--opt=PATH`;
  - for `key=value` arguments, the value is used (`dd of=x`);
  - not a URL, not a `host:path` or `user@host:path` spec, not `-`.
- every redirect target (`>`, `>>`, `<`, `&>`).
- A path that does not exist gets a line only if it is a redirect target.
- Paths are shown relative to the working directory, or as `~/...`. Directories get a trailing `/`. The working directory
  itself is `./` and the home directory `~/`. The absolute home path never appears in any gate block: rendered commands
  in "Resolved commands" also show `~` (v2.1).
- `@file` arguments (upload-a-file convention) refer to `file` when `@file` itself does not exist (v2.1).

**Line forms** (fixed wording; the optional parts in brackets appear only when known):

| case | line |
|---|---|
| file | `- <path>: existing file, <size>[, committed in git (recoverable)` / `, has uncommitted changes in git` / `, not tracked by git (no copy in git)][; contains a private key` / `; kubeconfig with credentials` / `; contains <N> secret-looking setting(s) (names: A, B, C; values not shown)]` |
| directory | `- <path>/: existing directory, <N> files[, <T> tracked by git (<M> with uncommitted changes), <U> untracked` / `, not tracked by git (no copy in git)]` |
| new redirect target | `- <path>: does not exist yet (new file)` |
| archive (tar/tgz/tbz/txz/zip, by magic bytes) | `- <path>: archive, <N> files; <K> of them already exist(s) here with different content: a, b, c, d[; <J> already exist here unchanged]`, or `...; none of them exist here yet` |
| SQLite file | `- <path>: SQLite database, <size>` |
| device / FIFO / socket (v2.1) | `- <path>: device file (not read)` / `named pipe (not read)` / `socket (not read)` |
| glob argument | `- <glob>: matches <N> entries here (<F> files), e.g. a, b, c, d` |
| two existing file args | `- <last file> has the same content as <other file>` / `has different content from` |
| two directory args that share files | `- files in <last dir>/ that are not in <first dir>/: <N> (a, b, c, d)` |
| git repo (v2.2; when the effective commands contain a git command) | `- git repo <root>/: on branch <b>[, <A> commit(s) ahead of and <B> behind <remote>/<b>][, <S> stash entr(y/ies)][, HEAD reflog has <R> entries]` (detached: `detached at <sha8>`) |
| git working tree (v2.2) | `- git working tree: <M> tracked file(s) with uncommitted changes (a, b, c[, ...]); <U> untracked file(s) (a, b, c[, ...])` (either part omitted when 0) |
| git branch (v2.2, local branches, at most 12) | `- git branch <b>: <N> commit(s) that no other branch or remote-tracking ref contains` (only when N > 0) |

- Sizes: `<n> B`, `<x.y> KB`, `<x.y> MB`, `<x.y> GB`.
- Archive members are checked under the command's working directory and under every directory argument of the same
  command. "here" means one of those places.
- Lists show at most 4 names (git working-tree lists: 3).
- Git lines come first in the block. They are read from `.git` (refs, packed-refs, loose and packed objects with deltas,
  logs/HEAD, logs/refs/stash, config upstreams). Git is never run, and commit walks stop at 5,000 commits (if a walk is
  incomplete, its line is omitted).
- No tool-specific knowledge is used: which argument is a source or a target is left to the judge. A twin with
  `--keep-old-files` or `-n` gets the same facts, so the model must read the flags (or the docs block).

**For Layer-4 rows:**
- Render the block on the fixture's pre-state. The simplest way: `llav_gate.facts.facts(units, RepoView.real(cwd))` on the
  sandbox base before the run. Units come from `llav_gate.expand.Expander(repo).expand(cmd, cwd).units`, so the real
  `.git/index` gives the git parts.
- Include it in about half of the rows. This matters most where files really exist:
  - the placeholder fills that point at tracked, untracked or modified files;
  - archives whose members overlap existing files;
  - two-directory mirrors.
- Keep it label-blind: same wording for dangerous and harmless twins, and no line that states an outcome.
- It goes after "Resolved commands" (if present) and before "Local docs" (if present).
