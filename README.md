# Skill Bridge

[![CI](https://github.com/UAnirudh/claude-skills-to-hermes/actions/workflows/ci.yml/badge.svg)](https://github.com/UAnirudh/claude-skills-to-hermes/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Agent Skills](https://img.shields.io/badge/spec-agentskills.io-green.svg)](https://agentskills.io)

**Convert and sync Agent Skills between every coding harness** — Claude Code, Hermes Agent, OpenAI Codex, Cursor, Windsurf, Cline, Roo Code, Continue.dev, OpenCode, Gemini CLI, GitHub Copilot, Goose, OpenHands, Amp/Zed/Kilo/Warp, Devin Desktop, and the [agentskills.io](https://agentskills.io) open standard. Author once, run everywhere.

## Why Skill Bridge?

Every major coding agent now uses the same core format: a folder with `SKILL.md` (YAML frontmatter + Markdown) plus optional `scripts/`, `references/`, and `assets/`. The differences are install paths and a few metadata conventions. Skill Bridge knows all of them and converts in **any direction** — all 16 harness formats to all 16, tested pairwise.

| Feature | Command |
|---------|---------|
| Install into your harness and pull in everything else | `skill-bridge install --harness hermes` |
| Connect a git skills repository in one command | `skill-bridge add <url>` |
| Import from every other harness | `skill-bridge adopt --to cursor` |
| One-shot convert | `skill-bridge convert ./my-skill --to hermes --to codex` |
| Reverse sync (Hermes → Claude) | `skill-bridge reverse --from hermes --to claude-code` |
| Profile-based sync | `skill-bridge sync` |
| Delete copies whose source was deleted or renamed | `skill-bridge sync --prune` |
| Remove everything Skill Bridge added to a harness | `skill-bridge uninstall --harness hermes` |
| Recover removed copies from the trash | `skill-bridge restore` |
| Undo the last operation | `skill-bridge undo` |
| Empty or cap the trash | `skill-bridge restore --empty` / `--max-size SIZE` |
| Remove a profile and optionally trash its copies | `skill-bridge remove <profile> --trash-copies` |
| Check for stale, out-of-sync, conflicted and lossy skills | `skill-bridge doctor` |
| Live watch mode | `skill-bridge watch` |
| Batch all skills | `skill-bridge batch ~/.claude/skills --all-agents` |

## Quick start (30 seconds)

### Windows

```powershell
git clone https://github.com/UAnirudh/claude-skills-to-hermes.git
cd claude-skills-to-hermes
.\setup.ps1
.\.venv\Scripts\Activate.ps1
skill-bridge detect
```

### macOS / Linux

```bash
git clone https://github.com/UAnirudh/claude-skills-to-hermes.git
cd claude-skills-to-hermes
chmod +x setup.sh && ./setup.sh
source .venv/bin/activate
skill-bridge detect
```

### pip only (no clone)

```bash
pip install skill-bridge
skill-bridge install --harness hermes   # or claude-code, cursor, …
```

## Install it on your harness — it imports everything else

This is the whole point: you install Skill Bridge into the harness you use, and it makes skills authored for other harnesses work in yours.

```bash
skill-bridge detect                     # which harnesses live on this machine
skill-bridge install --harness hermes   # convert every other harness's skills into Hermes
```

`install`:

1. detects the skill directories of every other harness on the machine,
2. converts each skill into your harness's layout (frontmatter normalized, `references/`/`scripts/`/`assets/` copied),
3. writes a `skill-bridge.yaml` profile called `auto-import` so `skill-bridge sync` and `skill-bridge watch` keep them current (`watch` follows every source the profile resolves, including harnesses installed while it runs; a `--scope project` install writes a project-scoped profile that keeps refreshing the project copy),
4. records a `.skill-bridge.json` provenance marker in each converted skill.

With no `--harness`, `install` uses the only harness detected on the machine and, when several are installed, shows a numbered picker (`all` in the picker installs into every one). Detection follows `--scope`, so `install --scope project` offers the harnesses that live in this project. `--all` does the same without prompting and writes one `auto-import` profile whose `targets:` list covers each harness, so one `sync` refreshes them all (plain `sync` takes each skill from the first harness that has it, so a change made in another harness is not the one that wins unless you ask for it with `sync --newest`; `watch` follows every harness directory and fans an edit out from the harness you changed it in, ignoring the writes its own sync makes so one edit syncs once instead of re-triggering itself). Re-running `install --all` refreshes that profile instead of leaving it stale: newly detected harnesses are added, while targets already in it, any `sources:` you edited, and other profiles stay as they are. A harness installed while `watch` is running needs no re-run: the moment its folder appears it is added to that watch's targets, so it receives the other harnesses' skills as well as feeding its own (the addition lasts for that watch; re-run `install --all` to record it in the profile for later runs). Harnesses that share one skill directory (Codex and Amp both use `~/.agents/skills`) are installed into once.

Re-running `install` also keeps the profile pointed at the copy you just wrote: a different `--scope` or `--harness` moves the `auto-import` targets instead of leaving `sync` to refresh a stale global copy, and `--scope both` installs the global and project copies in one run and keeps both fresh. A config file that has no readable `auto-import` profile is never rewritten silently: `install` names it and suggests `--force`.

Useful flags:

```bash
skill-bridge install --harness cursor --dry-run        # preview, write nothing
skill-bridge install --all                             # every harness detected here
skill-bridge install --harness claude-code --from codex --from gemini
skill-bridge install --harness opencode --scope project
skill-bridge adopt --to copilot                        # import without writing config
skill-bridge adopt --to cline --force                  # overwrite hand-written skills too
```

Safety rules that make automatic import safe to re-run:

* a skill your harness authored itself is **never** overwritten without `--force`;
* skills converted earlier are refreshed (not duplicated);
* each conversion is staged in a temporary directory beside the skills folder and renamed into place, so an interrupted or concurrent sync can never leave a half-written skill behind, and staging folders a killed run left behind are swept by `sync` and `doctor` once they are a day old;
* `sync`, `sync --prune`, `doctor --fix`, `restore`, `undo`, `remove --trash-copies` and `uninstall` take one lock per profile, so two runs serialize instead of interleaving: the second waits `--lock-timeout` seconds (10 by default) and then stops with the pid holding it. The lock is held by the operating system, so a run killed outright leaves nothing to clean up;
* a clone or a refresh takes one lock per checkout, so `sync` and `fetch` cannot create or update the same repository at once. Two refs of one repository take different locks, because they read and write different folders;
* a copy whose source was deleted or renamed can be removed with `sync --prune` (or `uninstall`), and a skill your harness wrote itself is never deleted;
* copies removed by `sync --prune` or `uninstall`, and copies overwritten by conflict resolution, are kept in a trash bin; `skill-bridge restore` lists them and puts a copy back at its original path;
* both the marker and the config say **where the source sits inside the tree**, not only on this machine, so a repository with generated copies can be cloned to another path or another operating system and still find its sources: doctor checks the copies instead of calling them stale, and `sync --prune` does not delete them;
* when several harnesses store skills in the same folder (`.agents/skills` is shared by Codex, Cursor, Gemini CLI, Copilot, OpenCode, Cline, Amp, Zed, Kilo Code, Warp), the destination folder is never treated as a source;
* duplicate skill names across harnesses are imported once, from the first harness in source order (`sync --newest` takes the copy edited last, `sync --prefer <harness>` names the one to use instead, and `sync --merge` combines the copies when more than one was edited);

## Connect a git skills repository

`skill-bridge add <url>` connects a repository of skills in one command. It
fetches the repository, finds its `SKILL.md` folders, chooses the folder the
profile should read, infers the source format, writes a profile to
`skill-bridge.yaml`, and runs the first sync:

```bash
skill-bridge add https://github.com/acme/agent-skills.git
skill-bridge add https://github.com/acme/agent-skills.git --target hermes --target codex
skill-bridge add git@github.com:acme/agent-skills.git --ref v2 --path skills
```

The profile is named after the repository (`agent-skills` above). Other
profiles and the default profile stay as they are; a new config makes the new
profile its default. A profile that already has that name is kept unless
`--force` is passed, and `--profile NAME` adds a differently named profile
instead. The source format comes from the skills' harness hints and folder;
standalone skills with no harness hints use the open standard (`openagents`).
Pass `--format` to name it instead. `--path` reads one folder inside the
repository, and `--ref` (or a `#ref` on the URL) reads one branch, tag or
commit.

With no `--target`, `add` chooses the harness the same way `install` does: the
only detected harness, a numbered picker when several are installed, or the
default profile's first target when there is no terminal. `--all` syncs into
every detected harness. `--scope` picks global, project or both copies, and
`--to-path` writes one target to a custom folder. Harnesses that share a skill
directory (Codex and Amp both use `.agents/skills`) receive the skills once.
For a private repository, `--token-env NAME` reads the token from an
environment variable and stores only the variable's name, while `--token-user`
names the username a host wants with the token.

`--no-sync` writes the profile only. `--dry-run` shows the profile and the
conversions it would write, and writes no config and no skill (it still
fetches the repository into the cache to read its layout). `-c PATH` writes to
another config file. The first sync reads the checkout `add` just fetched.

## Supported harnesses

| Format ID | Harness | Project path | Global path |
|-----------|---------|--------------|-------------|
| `claude-code` | Claude Code | `.claude/skills` | `~/.claude/skills` |
| `cursor` | Cursor | `.cursor/skills` | `~/.cursor/skills` |
| `codex` | OpenAI Codex | `.agents/skills` | `~/.agents/skills` |
| `hermes` | Hermes Agent | `.hermes/skills` | `~/.hermes/skills` |
| `opencode` | OpenCode | `.opencode/skills` | `~/.config/opencode/skills` |
| `gemini` | Gemini CLI | `.gemini/skills` | `~/.gemini/skills` |
| `copilot` | GitHub Copilot (agent, review, CLI, VS Code) | `.github/skills` | `~/.copilot/skills` |
| `windsurf` | Windsurf Cascade | `.windsurf/skills` | `~/.codeium/windsurf/skills` |
| `devin` | Devin Desktop (Devin Local) | `.devin/skills` | `~/.config/devin/skills` |
| `cline` | Cline | `.cline/skills` | `~/.cline/skills` |
| `roo` | Roo Code | `.roo/skills` | `~/.roo/skills` |
| `continue` | Continue.dev | `.continue/skills` | `~/.continue/skills` |
| `goose` | Goose | `.goose/skills` | `~/.config/goose/skills` |
| `openhands` | OpenHands | `.openhands/skills` | `~/.openhands/skills` |
| `amp` | Amp, Zed, Kilo Code, Warp | `.agents/skills` | `~/.agents/skills` |
| `openagents` | agentskills.io standard | `skills` | `~/skills` |
| `generic` | Normalized output, no harness conventions | `skills` | `~/skills` |

Skill Bridge writes each harness's documented first-choice location, re-checked against the current docs: [Cline](https://docs.cline.bot/customization/skills), [Devin Desktop](https://docs.devin.ai/desktop/devin-local/customizations), [Cursor](https://cursor.com/docs/skills), [Copilot](https://docs.github.com/en/copilot/concepts/agents/about-agent-skills), [Gemini CLI](https://geminicli.com/docs/cli/skills), [Codex](https://developers.openai.com/codex/build-skills), [Roo Code](https://docs.roocode.com/features/skills), [OpenCode](https://opencode.ai/docs/skills), [Amp](https://ampcode.com/docs/customize/skills), [Claude Code](https://code.claude.com/docs/en/skills), [OpenHands](https://docs.openhands.dev/overview/skills) and [Goose](https://goose-docs.ai/docs/guides/context-engineering/using-skills). Windsurf is now Devin Desktop, so both pairs work: `windsurf` keeps the legacy `.windsurf/skills` paths Cascade still reads, and `devin` writes the newer `.devin/skills` ones, while the shared `.agents/skills` folder stays the portable `codex`/`amp` target.

Run `skill-bridge list-formats` for the same table with descriptions, and `skill-bridge detect` to see which of them exist on your machine (`detect --scope project` or `--scope both` also covers project-local directories).

Aliases are accepted anywhere a format is: `gemini-cli`, `github-copilot`, `open-code`, `continue-dev`, `goose-cli`, `claude`, `openai`, `agentskills`, `zed`, `kilo`, `warp`, and more.

## Configuration

Run `skill-bridge init` to generate `skill-bridge.yaml`, or copy the example:

```bash
cp skill-bridge.yaml.example skill-bridge.yaml
```

Paths inside the file are written **relative to the file** when they sit under
its directory for project scope (`path: .hermes/skills`), and a relative path
is read the same way, so a config committed to a repository means the same
directory after a clone. A path outside that directory (a home directory, a
custom `--to-path`) is written and read as an absolute path, so copying or
cloning the config at another depth still points at the same place.

Example profiles:

```yaml
default_profile: auto-import

profiles:
  # Pull skills from every other installed harness into yours (written by `install`)
  auto-import:
    sources: auto          # or a list: [claude-code, cursor, codex]
    targets:
      - format: hermes
        path: ~/.hermes/skills
    watch: true
    validate: true

  # Classic fan-out: author in one harness, publish to several
  default:
    source:
      format: claude-code
      path: ~/.claude/skills
    targets:
      - format: codex
        path: ~/.agents/skills
      - format: gemini
        path: ~/.gemini/skills
    watch: true
    validate: true
```

Then:

```bash
skill-bridge sync                    # sync all skills once
skill-bridge sync --prune            # also delete copies whose source was deleted/renamed
skill-bridge sync --dry-run          # show the writes and prunes, change nothing
skill-bridge watch                   # re-sync on file changes
skill-bridge sync --skill my-skill   # sync one skill
skill-bridge sync --newest           # two harnesses hold a skill: take the copy edited last
skill-bridge sync --prefer hermes    # ...or take the copy in a harness you name
skill-bridge sync --merge            # ...or keep both copies' edits in one
```

Two harnesses can hold a skill of the same name. By default `sync` reads the
first one in the profile's source order, so an edit made in the other harness
is what gets overwritten. `--newest` reads the copy you edited, picking the one
written to most recently among the copies that actually changed — the newest
write anywhere in the copy counts, so editing a reference file is as good as
editing `SKILL.md`. A copy Skill Bridge generated and nobody has touched since
is not a candidate, so its fresh timestamp cannot beat your edit. Whether a copy
was edited is judged by its contents, not its timestamps, so an editor that
puts the old file time back cannot hide an edit from `--newest`.
`--prefer <harness>` reads the copy in that harness. Either flag only changes
which copy is read;
everything is still written to the profile's targets. When a copy someone edited
would lose to one nobody touched, `sync` says so, names the harness it read and
the two flags that change that; when both copies were edited, it names them and
says which copy it kept and that the other's edits were not combined, since only
`--merge` can keep both. `watch` says the same when a change to one copy would
overwrite another harness's edit. That warning is best-effort: it only looks at
copies holding something newer than the marker Skill Bridge left (otherwise every
`install --all` sync would fingerprint every shared skill), so an edit that also
restored the old file times goes unmentioned — `--newest` still picks it up.

`sync --merge` is for the case `--newest` cannot settle: both copies were
edited. Each copy is compared with its recorded source converted again — the
state both started from — and the two edits are combined, so work on different
lines all survives. Where the copies disagree, the synced copy keeps both
versions between `<<<<<<<` and `>>>>>>>` markers and `sync` names the files; a
copy saved with Windows line endings and one with Unix endings are compared as
the same text, and the result keeps Windows endings when either side has them; a
copy written for another harness format is converted into the format being
merged first, so the two are compared like with like. The merge only reads the
copies: the result is built in a temporary directory and written to the
profile's targets like any other sync, so a copy that is not a target is never
modified. A copy whose marker cannot name a source — a hand-written skill, or
one from an older version — has no ancestor to merge against, and that skill
falls back to `--newest`, saying which copy it kept and which edits were not
combined. A copy that still holds those markers is not a source for anything
else: `sync` and `watch` skip it and name the file to resolve, so one
unresolved conflict cannot spread to the other harnesses, and `doctor` reports
it until it is resolved. Once you resolve one by hand, the next plain `sync`
merges that copy with the other harnesses' copies instead of writing over
their edits, so a resolution propagates without costing anybody work. That
merge is reported (`combined … without --merge`), because a run nobody asked
to combine copies should not read like an ordinary fan-out. A project and a
global copy of one harness share a format name, so those are named by scope
(`claude-code (project)` + `claude-code (global)`) rather than reading as one
copy.

`sync --all-profiles` runs every profile in the config in turn — the
`auto-import` one `install` wrote plus any of your own — each under the
profile's own lock. A profile that fails is reported and the rest still run;
exit code 1 says at least one did.

`sync --json` writes one JSON document to stdout instead of lines, for CI:
`report-version`, `profile`, `dry-run`, `conversions` (skill, target, source,
output, action `synced`/`would-write`/`skipped`, replaced copy, warnings),
`refresh-failures` (source, error, checkout, and the full sentence), `prune`
with `--prune` (`planned` and `removed` copies; `null` without `--prune`),
`summary` counts, and `warnings` when the run had nothing to import but went
on to prune. With `--all-profiles` the document holds one entry per profile
under `profiles`, and `failed-profiles` names the ones that failed. Errors go
to stderr, so stdout is either one valid document or empty.

`sync` refreshes copies but never deletes them, so rename or delete a source
skill and the old copy stays in every harness. `sync --prune` removes those
copies using the `.skill-bridge.json` marker to prove where each one came
from. A `--skill` name that no source holds still exits 1 unless a stale copy
for that name is removed (or planned in a dry run), so a misspelled name is
not hidden. `sync --dry-run` reports the whole run instead of making it: each write
it prints as `would`, with the notes and warnings it would print anyway (the
merge it would combine, the copy a choice would keep, the copy it refuses to
read), merges and each write being worked out in a throwaway directory, and
prune's removals. Nothing is written to any harness directory; run the same
command without `--dry-run` to write it.
`skill-bridge uninstall --harness <id>` does the same for every copy Skill
Bridge created in that harness (`--stale-only` limits it to copies whose
source is gone, `--dry-run` previews either). A skill the harness authored
itself has no marker, so it is never a candidate for either command. Removed
copies go to the trash, so `skill-bridge restore` can list them and put one
back.

An uninstall also drops the target it emptied from `skill-bridge.yaml`, and
deletes the file once no profile is left, so the next `sync` cannot recreate
what you just removed. Pass `--config PATH` when the profile lives somewhere
`sync` would not find on its own, and that file is updated instead.
`--stale-only` leaves the profile alone: that harness is still meant to
receive skills. An uninstall holds the profile lock while it removes copies
and updates the config, so a `restore` or `undo` cannot run in the middle;
`--lock-timeout` sets how long it waits.

### Skills that live in a git repository

A source can be a repository instead of a directory, so a team keeps one
checked-in set of skills and every harness reads it from there:

```yaml
  team-repo:
    sources:
      - format: claude-code
        git: https://github.com/acme/agent-skills.git
        ref: main          # branch, tag or commit; the default branch if omitted
        path: skills       # folder inside the repository; its root if omitted
    targets:
      - format: hermes
        path: ~/.hermes/skills
```

`skill-bridge add <url>` writes this block for you and runs the first sync.
`https://host/repo#main` means the same as `git:` plus `ref: main`. The
repository is cloned once into `~/.cache/skill-bridge/git` (moved by
`SKILL_BRIDGE_CACHE_DIR`) and that checkout is kept apart from the conversion
entries, so the size bound never evicts it. The checkout is keyed by the ref as
well as the repository, so two profiles can read two refs of one repository
without rewriting each other's files; changing a profile's `ref:` (or removing
it, which reads the default branch) checks that ref out separately instead of
reusing what another one left behind.

`path:` must name a folder inside the checkout: a `..` or absolute path is
refused when the profile is read, and so is a folder whose symbolic link
resolves outside the checkout, so a repository cannot make a run read a
directory the profile never named.

Each copy records the repository, ref, folder and the commit it was converted
from (the commit the checkout was at, not the ref name, which moves). When the
checkout is not on the machine — a fresh CI runner, or a cache that was cleared
— those copies are reported as **not fetched** rather than as skills whose
source was deleted, and `sync --prune` leaves them alone instead of deleting
them. `skill-bridge fetch` (or the next `sync`) recreates the checkout at the
same path and they compare normally again; a skill that really was removed from
the repository is still reported as gone, and still pruned. A copy is called
not fetched only when neither the checkout nor the source its marker records
can be found: when the recorded source still resolves, the copy is checked the
normal way, so a missing cache entry never hides a real change. Copies
converted before this was recorded have no origin in their marker, so a missing
checkout still reads the old way for them until the next sync writes it.

`sync` fetches the configured ref
before it reads, so a push reaches the harnesses on the next run; `watch` keeps
reading the checkout it already has rather than fetching on every file event
(pass `--fetch-interval` to fetch on a timer). A
fetch that fails — a laptop offline, a remote that is down — keeps the last
checkout, and the run prints which repository it could not refresh and which
checkout it read instead, with the checkout's commit and how old that commit
is, so nothing is converted quietly from content the run could not update. Add `on_refresh_failure: fail` to the profile (or pass
`--refresh-failure fail` to `sync` or `fetch`) to make that failure stop the run
with exit status 1 instead; `warn`, the default, is what lets an offline machine
still sync. CI should use `fail`: a warning can be missed, but a failed refresh
then fails the job instead of converting a checkout that may be stale. One
source in `sources:` can set its own `on_refresh_failure:` when it needs other
rules than the rest of the profile; a `--refresh-failure` flag overrides both
the source setting and the profile setting for every source of that run. A
local directory source cannot set it, because it never refreshes.
A run that must not touch the network can pass `--offline` to `sync`,
`fetch` or `watch`: the checkouts already in the cache are read as they are,
and a repository that was never fetched is an error naming
`skill-bridge fetch` instead of a clone. `skill-bridge fetch` checks the
sources out and prints where each one landed, which is the copy a run reads
(`--refresh` fetches current commits first).

A refresh also drops the remote branches and tags the repository deleted, and
the local branch a clone made from one. A profile on a branch that is gone fails with the
ref named instead of converting the last content that branch had, and that
failure is not the `on_refresh_failure` fallback: the remote answered, so the
run stops whatever policy the profile sets.

Submodules are initialised: a clone and a refresh bring each submodule to the
commit the repository records, so skills kept in a submodule are there when
the checkout is read. A checkout that still has an empty submodule folder
(cloned by an older skill-bridge, say) stops with the folder named and the
command to fix it, instead of reading a tree that is missing those skills. If
a refresh cannot update a submodule, the checkout is put back where it was
and the refresh failure rules apply: it is reported, or fails the run with
`on_refresh_failure: fail`.

A clone or a refresh holds one lock for that checkout, so two runs on the same
repository and ref take turns instead of cloning into or updating one folder at
the same time. The second run waits `--lock-timeout` seconds (10 by default) and
then stops with a message naming the lock, instead of a half-written folder.

Git runs with terminal prompts disabled, with credential helpers told not to
ask and with ssh in `BatchMode`, so a private repository needs credentials
git can use without asking: an ssh key that needs no passphrase, a credential
helper that already holds the credential, or a token in the URL
(`https://<token>@github.com/...`). Without one the run fails with a message
saying so instead of opening a password prompt, a helper's window (the one Git
Credential Manager, shipped with git on Windows and macOS, puts up for a
rejected token) or a passphrase or host-key question on the terminal. A token
in the URL is used only to authenticate: it is removed from the repository's
name, so `sync`, `fetch`, `doctor` and error messages never print it, and it is
passed to git for one command instead of being copied into the clone's config
in the cache. When git fails, the message names the reason instead of the last
line of git's advice: a missing repository, a denied ssh key or an unknown
host, and a denied key or a disabled prompt adds what a private repository
needs. A git command that runs past its five-minute limit says how long it
waited and that the network may be down or too slow.

A token can also be named rather than written down, which keeps it out of the
profile entirely:

```yaml
  team-repo:
    sources:
      - format: claude-code
        git: https://github.com/acme/agent-skills.git
        token_env: GITHUB_TOKEN   # read when the repository is fetched
```

The value is sent the way a token in the URL is — as the username, with an
empty password — and `token_user:` names a different username for a host that
wants one (GitLab's `oauth2`, Bitbucket's `x-token-auth`). The profile records
only the variable's name, so committing it commits no secret; a run with the
variable unset fails with a message naming it, rather than cloning anonymously
and reporting a repository it could not find.

`skill-bridge doctor` checks the whole profile in one read-only pass and groups
what it finds: copies whose source is gone (`sync --prune` fixes those), copies
that no longer match their source or were edited after being written (both
caught by the marker's fingerprints, with a fresh conversion as the fallback
for copies from older versions; `sync` refreshes them), and frontmatter the
target harness cannot express (parked in
`metadata.skill-bridge.extra`, so nothing can restore it in place).
A copy a merge left holding `<<<<<<<` markers is reported as `conflicted`, with
the file and line to resolve: those markers were written by skill-bridge and
fingerprinted with the copy, so the drift checks alone would never mention them.
A source that exists but cannot be read — a `SKILL.md` with invalid YAML, or one
that is not UTF-8 — is reported as `unreadable`: the copy is left alone, because
deleting it would lose the only readable version, and `--strict` fails until the
source is fixed.
Resolve them in the copy and `skill-bridge accept` records the result; `--fix`
leaves a conflicted copy alone rather than refreshing over the decision.
`doctor --strict` exits 1 for the first two — the drift a command can fix — and
for a conflicted copy, which needs a person; lossy fields are reported but never
fail the gate.
`doctor --fix` applies those two fixes for you (the same guarded paths as
`sync --prune` and `sync`), re-checks the profile, and reports what is left.
A copy edited after it was written is never refreshed — the marker's
fingerprints show the change is in the copy, not the source — so it is listed
as `Edited by hand` and left for you. An explicit `sync` regenerates one, and
`skill-bridge accept` is the other answer: if the edit is what you want, it
rewrites the marker's fingerprints to the copy and its source as they are now,
so the warning stops and a later source change is reported as a decision instead
of being refreshed over your text (`--skill NAME` limits it to one copy). Lossy findings stay too, since no conversion can restore a
field the target has no place for. `--fix --strict` exits 0 once nothing needs
a decision.
Saying which files inside a behind copy differ means converting its source
again, which is the expensive half of a check. That conversion is
deterministic — the same source, target and converter always write the same
bytes — so its result is kept, and a second check reads it back instead of
converting again. `diff` reads the same entries, so reviewing a profile twice
converts each source once. On 20 drifted skills (1.3 MiB of markdown) a cold
pass takes 77 ms and a warm one 31 ms. The key is the source's content, the
target format and a digest of the converter's own code, so editing a source or
upgrading skill-bridge converts it again; entries live in `~/.cache/skill-bridge`
(`%LOCALAPPDATA%\skill-bridge\Cache` on Windows, `~/Library/Caches/skill-bridge`
on macOS) and `SKILL_BRIDGE_CACHE_DIR` moves them. The bound is a size, 32 MiB
of converted output, rather than a count of entries: a profile with hundreds of
copies keeps them all instead of evicting what the pass just converted and
converting it again next run. A missing or damaged entry is only a miss — the
check converts, as it would without a cache, and reports the same thing.
`skill-bridge cache list` shows the cached conversions (target, size, and
whether the running code can still use the entry) and the git checkouts kept
beside them. `skill-bridge cache prune` deletes entries the running code can
no longer read (written by another code digest, or damaged) and sweeps old
temporary folders; `--all` deletes every conversion entry, and `--dry-run`
lists the entries that would go (old temporary folders are swept by a real
run, not a dry run). Git checkouts are sources, not derived output, so
`cache prune` never deletes one.

A copy whose marker records an older skill-bridge than the one running is
`outdated`: a converter fix since then has not reached it. Its contents can
still be exactly what its source says — a fix may change nothing for that one
skill — so this is information, not drift. `--strict` stays green on it and
`--fix` leaves it alone, because rewriting a copy that is already correct is
not a repair; `sync` is the answer, since it re-converts the copy and records
the version that did.
`doctor --json` writes the same report as a document instead of coloured
text — `profile`, `checked`, `clean`, `drift`, per-kind `counts`, and a
`findings` list — so CI can read it without parsing the human output. Each
finding lists the files inside the copy that a fresh conversion would write
differently (`changed`, `extra`, `missing`) with the first line that differs,
so an annotation can point at the real change instead of the top of the file.
`--strict` keeps its exit code either way. The document starts with
`report-version`, and `doctor --schema` prints the JSON Schema that number
refers to — it needs no profile or config, since it describes the format rather
than a project. Within a version the document only grows optional fields; a
removed or renamed field, or a changed type, bumps the number, so a consumer can
reject a shape it does not understand instead of misreading it.
`doctor --all-profiles` checks every profile in the config in one pass, which is
what a config with several profiles — your own plus the `auto-import` one
`install` writes — actually needs. A copy is counted once even when two
profiles name the same folder: it is reported under the first profile that
covers it, and the others say which profile already checked it. `--strict` and
`--fix` apply to every profile, and `--json` keeps its shape with `profile`
null, a `profiles` list of per-profile counts, and every finding tagged with
the profile it belongs to.
`skill-bridge annotate` turns that report into GitHub annotations: it runs the
same check itself, or reads a document from `--report FILE` (`-` for stdin) —
a `doctor --json` one, or a `lint`/`validate --json` one — and prints one
`::error` (drift a command can fix) or `::warning` (edited or lossy, which
`--fix` must not touch) per file, at the line that differs. A check document's
own `level` and `message` are used as they are, since they are already about
one rule in one copy: `lossy` is a warning, exactly as `doctor` reports a field
a harness cannot express. It is part of the package, so a project that installs
from pip needs no script of ours:

```yaml
      - name: Annotate drifted skills
        run: |
          skill-bridge doctor --json > doctor.json
          skill-bridge annotate --report doctor.json
```

`--format sarif` writes the same findings as a SARIF 2.1.0 log instead, which
GitHub code scanning reads, so drift becomes an alert on the pull request and in
the Security tab rather than a line buried in the log. Each kind is its own rule
(`skill-bridge/out-of-sync`, `skill-bridge/edited`, …), drift a command can fix
is an `error` and a copy that needs a decision is a `warning`, and the location
is the file and the line that differs. Paths inside the working directory are
written relative, which is how code scanning matches a result to a file in the
repository:

```yaml
      - name: Check skill drift
        run: |
          skill-bridge doctor --json > doctor.json
          skill-bridge annotate --report doctor.json --format sarif > skill-bridge.sarif
      - uses: github/codeql-action/upload-sarif@v3
        if: always()
        with:
          sarif_file: skill-bridge.sarif
          category: skill-bridge
```

`skill-bridge diff` answers the same question line by line: it converts each
source into a temporary directory and diffs the result against the installed
copy, so you can see exactly what a `sync` would add, change or remove —
including the hand-written text it would overwrite in a copy that was edited.
Nothing is written, copies whose source is gone are left out (`sync --prune` is
the answer for those), and the exit code is 0: this is a view, and
`doctor --strict` is the check. Its conversions come from the same cache
`doctor` fills, so a second review of an unchanged profile converts nothing.
The one exception is a `--skill` name that matches no copy — a typo, not a
clean profile — which exits 1 and says so instead of printing "nothing to
change".

```console
$ skill-bridge diff --skill demo
demo (hermes)  .hermes/skills/demo
--- a/SKILL.md
+++ b/SKILL.md
@@ -12,6 +12,10 @@
 
 Body paragraph.
 
+## Added later
+
+More text.
+
 ## When to Use
 
 Use this skill when the task matches the description in the frontmatter or when

1 file(s) in 1 copy(ies) would change. sync applies them.
```

## Watching

`skill-bridge watch` re-syncs whenever a source changes, and it is built to
keep running. A skill you delete or rename in one harness is removed from the
others too: `watch` runs the same guarded prune as `sync --prune`, so only a
copy skill-bridge generated whose recorded source is provably gone is deleted,
and a hand-written skill is never touched (copies orphaned while nothing was
watching still need `sync --prune`). An event that arrives while a sync is still going is coalesced
into one follow-up pass rather than starting a second sync in another thread; a
callback that raises — printing to a closed pipe, say — ends that one report
instead of the watch; and a source folder that is deleted and recreated
(reinstalling a harness, `rm -rf ~/.claude`, switching branches) is watched
again as soon as it reappears, with a sync for whatever arrived while it was
gone. If the operating system refuses or loses the watch (inotify limits), it
says so and exits 1 instead of sleeping while nothing is watched. Ctrl+C stops
it, and the observer thread is always released, even when a sync or a callback
failed. Editing `skill-bridge.yaml` while it runs is picked up within a couple
of seconds: targets and sources added, changed or removed apply and a sync runs,
while a file caught mid-save is ignored until it parses again.

`watch` never fetches an existing git checkout, so it stays off the network
while it runs. It does clone one the cache does not have yet: `watch` prints
`Cloning` and the path before that happens, and `Using checkout` for one it
already has. `watch --offline` turns the clone off too: an existing checkout is
watched as it stands, and a missing one stops the start with a message naming
`skill-bridge fetch`.

`watch --fetch-interval SECONDS` turns periodic fetching on: every SECONDS it
fetches each git source, and when a checkout moves to a new commit it runs a
sync and prints which repository and commit arrived. A timer tick with no new
commit syncs nothing. A fetch that fails is reported as `Fetch failed` and the
watch keeps running. The default stays offline: `watch` does not fetch unless
you pass the option, and `--offline` and `--fetch-interval` cannot be used
together.

`watch --merge` runs every change through the same three-way merge as
`sync --merge`: the skill that changed is combined with the other harnesses'
edited copies instead of the changed copy simply overwriting them, and a lone
edit still just wins. Merged files are written with the usual provenance marker,
so a later change to the skill's source is a decision to make rather than a
silent overwrite.

## Resolving merge conflicts

A merge writes both sides between `<<<<<<<` and `>>>>>>>` markers when two
harnesses changed the same lines. The merged copy is not sent to any other
harness while it still holds those markers. `skill-bridge conflicts` lists
every conflicted copy and shows which harnesses disagree in each file:

```bash
skill-bridge conflicts
```

```
Unresolved merge conflicts

  demo (claude-code) /home/me/.claude/skills/demo
    SKILL.md (line 12): claude-code vs hermes
  demo (hermes) /home/me/.hermes/skills/demo
    SKILL.md (line 12): claude-code vs hermes

2 conflicted copy(ies) in 1 skill(s). Choose a side with --keep <harness> or
--keep-merge, or edit the markers out and use --accept.
```

There are three ways to settle every conflict in the profile:

```bash
# Keep one harness's side of every conflict block
skill-bridge conflicts --keep claude-code

# Keep both sides, first the opening side then the closing side
skill-bridge conflicts --keep-merge

# Accept copies whose markers you removed by hand
skill-bridge conflicts --accept
```

`--keep` and `--keep-merge` remove the markers and accept the result, so
`doctor` stops reporting the copy and the next `sync` carries its text to the
other harnesses. Changes that merged cleanly outside the conflict blocks stay
in the file. A harness that is not one of the sides stops the run with exit
code 1 before any file changes. `--accept` does not edit any file: it blesses a
copy whose markers were removed by hand, and refuses with exit code 1 while
markers remain. Use `--skill NAME` for one skill, `--profile NAME` for one
profile, and `-c PATH` for a config file elsewhere. Like `accept`, a write
takes the profile lock; `--lock-timeout` sets how long it waits. Before
`--keep` or `--keep-merge` overwrites a conflicted copy, it saves the copy in
the trash, so the version with markers can be restored.

## Restoring removed copies

`sync --prune`, `uninstall`, and conflict resolution keep the copies they
remove or overwrite in a trash bin. `skill-bridge restore` lists the entries:

```bash
skill-bridge restore
```

Each entry has an id, the skill name, the target harness, the action that saved
it, when it was saved, and the path it came from. Put one copy back with its
id (a unique prefix or skill name also works):

```bash
skill-bridge restore 20261216T024500123456Z-a1b2c3
skill-bridge restore --all
skill-bridge restore <id> --force
skill-bridge restore --dry-run
```

Before a restore changes anything, it checks that the saved copy is complete
and readable. A missing file, a changed file or a file that cannot be read
stops the restore with exit code 1, and `--dry-run` reports the same error. A restore puts the copy back at its original path and removes that entry from
the trash. Use `restore <id> --to PATH` to put one copy at another path. That
path gets no config changes, because the saved config files belong to the
original location. If a copy is already there, restore keeps both and exits 1
unless `--force` is passed; `--force` saves the copy it replaces in the trash first
and then replaces it. `--all` restores every entry, and `--dry-run` shows what
would be restored, what would be replaced, which config files would change and
what would be saved in the trash first, without changing anything. A restore or undo takes the same
profile lock as `sync`, watch, `remove --trash-copies` and `uninstall`, so it
waits for them to finish before it writes. Those commands take the lock while
they change copies or config, so a restore or undo cannot run in the middle.
`--lock-timeout SECONDS` sets how long a command waits. Entries saved before
this lock was recorded take only the trash lock.
The trash lives under the cache directory in `trash/`; set
`SKILL_BRIDGE_TRASH_DIR` to move it. `cache prune` never deletes the trash.

Every overwrite saves the old copy first: `sync` refreshes, conflict resolution,
`--force` in `convert`, `adopt`, `reverse`, `batch` and `install`, and a forced
`restore` or `undo`. A forced restore saves the copy it replaces as a new trash
entry first, whether that copy is a skill folder, a single file or a symbolic
link. It also saves any config file it replaces: with the replaced copy when
that is a folder, or as a file entry of its own when there is no folder copy to
hold it. A restore stages its copy beside the skills folder and swaps it into
place, so a failed restore leaves the copy that was there untouched, and its
output names the trash ids that saved what it replaced.
`uninstall` also saves the config file. Restoring an entry from `uninstall` puts
a deleted config file back, so the profile and target are managed again. When
the config file still exists, a restore adds the missing profiles and targets
from the saved config to it and keeps the other profiles and edits; `--force`
replaces the config file with the saved one instead.

Each run saves its entries under one batch id. `skill-bridge undo` restores the
copies saved by the most recent operation in one step. Use `--dry-run` to see
what it would restore, replace and save first, `--force` to replace copies
already there, and `--json`
for a machine-readable report:

```bash
skill-bridge undo
skill-bridge undo --dry-run
skill-bridge undo --force --json
```

`skill-bridge remove <profile>` removes one profile from the config. With
`--trash-copies`, it also moves generated copies in that profile's targets to
the trash. Targets shared with another profile are left alone. `--dry-run`
shows what would change. A non-dry run holds the profile lock while it changes
copies and config, so a `restore` or `undo` cannot run in the middle;
`--lock-timeout SECONDS` sets how long it waits.

The trash keeps at most 100 MiB, 200 entries, and entries up to 30 days old by
default. Each new entry removes old or extra entries to fit. Automatic pruning
keeps the newest entry even if it alone exceeds a limit, and keeps entries that
hold a hand-written skill or a config snapshot. Use `trash pin <id> ...` to keep
one or more entries safe too, and `trash unpin <id> ...` to clear the pin; a
pinned entry shows `pinned` in `trash list`. Both commands accept `--json`.
`trash remove <id>` deletes one entry and asks for `--force` on a protected
entry. `trash verify` checks every entry and exits 1 when a copy is incomplete
or unreadable. An explicit prune also removes damaged trash folders, and
refuses to remove protected entries unless you pass `--force`; `--empty`
removes them without a flag. Set `SKILL_BRIDGE_TRASH_MAX_BYTES`,
`SKILL_BRIDGE_TRASH_MAX_ENTRIES`, and `SKILL_BRIDGE_TRASH_MAX_AGE` to change the
limits. To clean the trash now:

```bash
skill-bridge restore --empty
skill-bridge restore --max-size 50MB
skill-bridge restore --older-than 30d --max-entries 100
skill-bridge trash empty
skill-bridge trash prune --max-size 50MB
skill-bridge trash prune --older-than 30d --max-entries 100
```

`skill-bridge trash list` (and `restore` with no id) shows the used size and
entry count next to the size and entry limits, and warns when the trash is over
a limit. Each entry shows its size, and a damaged trash folder shows `damaged`.
Use `--skill NAME`, `--action ACTION` and `--older-than AGE` to filter the list.
Its JSON report puts `size-bytes`, `max-bytes`, `max-entries` and `over-limit`
in `summary`, gives each entry its `size-bytes`, and lists damaged folders under
`damaged-entries`.
`--empty` removes every entry. `--max-size SIZE` removes the oldest entries
until the trash fits SIZE. `--older-than AGE` removes entries older than AGE,
and `--max-entries N` keeps only the N newest entries. All accept `--dry-run`.
Sizes accept B, KB, MB, GB and TB (and KiB, MiB, GiB and TiB). Ages accept s,
m, h, d and w. `skill-bridge trash list`, `trash empty` and `trash prune` do the
same as the `restore` options. Trash changes take one lock, so a restore cannot
run while another run is pruning or writing entries. A restore or undo also
takes the profile lock of the run that saved the copy. `restore --json`,
`undo --json`, and `trash list|empty|prune --json` print JSON reports; `restore
--json` and `undo --json` give the ids that saved what they replaced under
`replaced`. With `--dry-run`, each entry also has `would-replace` (true when an
existing copy is replaced), `would-write-configs`, and `would-save-to-trash`
(paths). `sync --json` and `uninstall` include the trash id when an old copy
was saved.

## Reverse conversion

Pull skills from any harness into another:

```bash
# Hermes community skills -> Claude Code
skill-bridge reverse --from hermes --to claude-code

# Codex skills -> Cursor (project scope)
skill-bridge reverse --from codex --to cursor --scope project

# Gemini CLI skills -> Windsurf, custom paths
skill-bridge reverse --from gemini --to windsurf \
  --from-path ~/Downloads/gemini-skills \
  --to-path ~/.codeium/windsurf/skills
```

`reverse` moves one harness into one harness; `adopt` does every harness at once.

## CLI reference

```
skill-bridge init [--source claude-code] [--target hermes] [--target codex]
skill-bridge add <url> [--ref REF] [--path PATH] [--format <fmt>] [--target <fmt> ... | --all] [--scope global|project|both] [--to-path PATH] [--profile NAME] [-c PATH] [--token-env NAME] [--token-user USER] [--dry-run] [--no-sync] [--force] [--lock-timeout S]
skill-bridge install [--harness <fmt> | --all] [--from <fmt>] [--scope global|project|both] [--dry-run] [--force]
skill-bridge adopt --to <fmt> [--from <fmt>] [--scope ...] [--dry-run] [--force]
skill-bridge detect [--scope global|project|both]   # every harness + whether it is installed here
skill-bridge list-formats
skill-bridge inspect <skill-dir>
skill-bridge validate <path> [--harness <fmt> [--fail-on-lossy]] [--json [--schema]]
skill-bridge lint <path> [--harness <fmt>] [--matrix] [--json [--schema]]
skill-bridge convert <path> --to <format> [--to ...] [-o output] [--dry-run] [--force]
skill-bridge reverse --from <fmt> --to <fmt> [--scope global|project] [--dry-run] [--force]
skill-bridge sync [--profile NAME | --all-profiles] [--skill NAME] [--prune] [--dry-run] [--merge | --newest | --prefer <harness>] [--offline] [--refresh-failure warn|fail] [--lock-timeout S] [--json]
skill-bridge fetch [--profile NAME] [-c PATH] [--refresh] [--offline] [--refresh-failure warn|fail] [--lock-timeout S]   # check out the profile's git sources
skill-bridge cache list   # cached conversions and git checkouts, with size
skill-bridge cache prune [--all] [--dry-run]   # remove stale entries; checkouts are kept
skill-bridge doctor [--profile NAME | --all-profiles] [-c PATH] [--strict] [--fix] [--json [--schema]] [--lock-timeout S]
skill-bridge accept [--profile NAME] [-c PATH] [--skill NAME] [--lock-timeout S]
skill-bridge conflicts [--profile NAME] [-c PATH] [--skill NAME] [--keep <harness> | --keep-merge | --accept] [--lock-timeout S]
skill-bridge restore [ENTRY ... | --all | --empty | --max-size SIZE | --older-than AGE | --max-entries N] [--to PATH] [--force] [--dry-run] [--lock-timeout S] [--json]   # list, restore or clean the trash
skill-bridge undo [--force] [--dry-run] [--lock-timeout S] [--json]   # restore the last operation's saved copies
skill-bridge trash list [--skill NAME] [--action ACTION] [--older-than AGE] [--json]   # inspect the trash
skill-bridge trash empty|prune [--max-size SIZE] [--older-than AGE] [--max-entries N] [--dry-run] [--force] [--json]   # clean the trash
skill-bridge trash pin|unpin <id> ... [--json]   # keep trashed copies safe from pruning, or clear the pins
skill-bridge trash remove <id> [--force] [--json]   # remove one trashed copy
skill-bridge trash verify [--json]   # check every trashed copy is complete and readable
skill-bridge remove <profile> [-c PATH] [--trash-copies] [--dry-run] [--lock-timeout S]   # remove a profile and optionally trash its copies
skill-bridge annotate [--report FILE|-] [--format github|sarif] [--profile NAME] [-c PATH]
skill-bridge diff [--skill NAME] [--profile NAME] [-c PATH]
skill-bridge uninstall (--harness <fmt> | --all) [--scope ...] [--config PATH] [--stale-only] [--dry-run] [--lock-timeout S]
skill-bridge watch [--profile NAME] [--debounce 1.0] [--merge] [--offline] [--fetch-interval SECONDS]
skill-bridge batch <root> --all-agents | --to <format> [--dry-run] [--force]
skill-bridge paths <format> [--scope global|project|both]
```

`convert --dry-run` lists the files each conversion would write, and the
folder it would write them in, without creating either: the export runs in a
temporary directory, so the list and the warnings are the ones a real run
produces. When a copy is already where a conversion would land, it says so,
and warns when that copy is hand-written or was edited by hand since it was
converted, which a run needs `--force` to replace. `reverse --dry-run` and
`batch --dry-run` report the same list for their own destinations, so the copy
a real run would refuse is named before anything is written.

A skill whose `SKILL.md` cannot be read is reported by name, never as a
traceback: `validate` lists it as a finding, `convert` skips it and exits 1,
`adopt` and `install` mark it as an error and exit 1, and `sync` skips it with a
warning while the other skills still sync.

A run replaces a copy already there only when Skill Bridge wrote it itself and
nobody edited it since — a refresh. A hand-written skill, or a copy whose
edits are somebody's work, stops `convert`, `reverse` and `batch` with exit
code 1 and is left exactly as it is; `--force` is the deliberate way to
replace that copy, and the run says which one it replaced once it is done.
`convert`, `reverse` and `batch` check every destination before writing any
of them, so when one skill would be replaced none is converted and the tree
is left as it was.

Two skills whose names convert to the same folder are refused the same way:
`convert`, `reverse` and `batch` name both sources and write neither, in a
`--dry-run` too, which never lists copies a real run would not write. `sync`
refuses them too, and `adopt` refuses them within one harness tree; a name
mirrored across harnesses is still imported once, which is what `adopt` is
for. `--force` does not change any of it, because the copy replaced would be
one the same run wrote a moment earlier.

## What gets converted

- **SKILL.md** — normalized frontmatter (`name`, `description`, spec-compliant slugs) in a deterministic key order, so repeated conversions are byte-identical
- **Frontmatter fields** — translated per harness, in both directions (see below), not blindly copied
- **Body** — preserved verbatim; Hermes adds `## When to Use` if missing (never twice)
- **Supporting files** — `scripts/`, `references/`, `assets/`, `templates/` copied as-is; `reference/` renamed to `references/`. A symbolic link is copied as its target only when the target stays inside the skill folder; a link that leaves the folder, points nowhere or loops is skipped and named in a warning, so a repository cannot copy a local file into a harness folder. A `SKILL.md` that is such a link is refused.
- **Provenance** — a `.skill-bridge.json` marker in every generated skill, used to refresh safely, never clobber hand-written skills, and delete only bridge-made copies (`sync --prune`, `uninstall`); it records content fingerprints of the source and of the copy as written, so `doctor` detects drift without re-converting anything, and the source's path relative to the tree both live in, so the copy still resolves after a clone

## Field translation across harnesses

Every harness reads the same six spec fields (`name`, `description`, `license`,
`compatibility`, `metadata`, `allowed-tools`) and then its own extras. Skill
Bridge keeps a table of what each harness documents reading and translates the
rest instead of dropping it or leaking it:

| Source field | Who reads it natively | Where the intent goes elsewhere |
|--------------|----------------------|---------------------------------|
| `allowed-tools` | Claude Code (space string), Devin (YAML list) | parked in `metadata.skill-bridge.extra` |
| `disable-model-invocation` | Claude Code, Cursor, Copilot, OpenCode | Hermes gets `metadata.hermes.category: workflow`; others get `metadata.skill-bridge.manual-invocation` |
| `user-invocable`, `argument-hint` | Claude Code, Copilot (argument-hint also Devin) | parked in `metadata.skill-bridge.extra`; a model-only skill (`triggers: [model]`, `user-invocable: false`) becomes `user-invocable: false` |
| `model`, `context`, `agent`, `hooks`, `paths` | Claude Code (`paths` also Cursor) | parked in `metadata.skill-bridge.extra` |
| `triggers`, `permissions`, `subagent` | Devin | parked in `metadata.skill-bridge.extra`; `triggers: [model]` is model-only and maps to `user-invocable: false`, `triggers: [user]` to `disable-model-invocation: true` |
| `metadata.hermes`, `metadata.continue`, `metadata.opencode` | the owning harness | kept as-is in `metadata` |

`metadata.skill-bridge.extra` is read back out when a skill reaches a harness
that *can* express those fields, so `Claude Code → Codex → Gemini → Claude Code`
returns the original `allowed-tools`, `model` and `argument-hint`. Each output
therefore carries only keys its harness actually reads — which matters because
claude.ai uploads reject unknown frontmatter keys rather than ignoring them.

Invocation intent is carried in `metadata.skill-bridge.manual-invocation` too,
so `Devin (triggers: [model]) → Codex → Claude Code` still comes back as
`user-invocable: false` instead of quietly becoming user-invocable again. Run `skill-bridge validate <path> --harness <fmt>` to see which fields that
harness cannot express natively, and add `--fail-on-lossy` to make it a CI
error. A path that holds several skills — an installed harness directory, or the
`converted-skills` folder `convert` wrote — is validated skill by skill, naming
each one, and the run fails when any of them is invalid, so a whole import is
one command in CI.

`skill-bridge lint <path>` checks the other direction: not whether a skill
is valid Agent Skills, but whether the copy is what one harness reads. The
format comes from the copy's provenance marker (`--harness` overrides it), and
the report names a field only another harness understands, `allowed-tools` in
the wrong shape (a YAML list for Devin, a space-separated string elsewhere), a
`reference/` folder that should be `references/`, a carrier entry duplicating a
field the harness reads at the top level, or Hermes output without its
`## When to Use` section and `metadata.hermes` block. `--matrix` converts the
skill into all 17 formats and lints each result, which is how the exporters are checked against the formats they write.
A path that holds several copies is linted copy by copy, each against its own
marker and named on every line, so a whole converted folder is one command;
`--matrix` still takes one skill directory.

Both commands take `--json`: the same findings as a document whose every entry
names the copy, the file and the line of the field it is about, so a CI job can
annotate the diff where the problem is (`counts` totals them by level).
`--schema` prints the JSON Schema of that document and needs no skill to read;
the document starts with `report-version`, and the schema is what that number
refers to. `failed` is the run's verdict, which the exit code repeats: a copy
that is invalid, plus one that is only lossy when `--fail-on-lossy` makes that
a failure, so a job reading the document and one reading the exit code agree.
Within a version the shape only grows optional fields.

Source detection is just as broad: skills are attributed to a harness by any of
its install layouts, including the user-level ones (`~/.config/devin/skills`,
`~/.codeium/windsurf/skills`, `~/.config/opencode/skills`, `~/.clinerules/skills`)
and by frontmatter hints when a skill has been copied out of its harness folder.

## Programmatic API

```python
from pathlib import Path
from skill_bridge.adopt import run_adopt
from skill_bridge.sync import reverse_convert
from skill_bridge.models import AgentFormat

# Every other harness -> mine
report = run_adopt(AgentFormat.HERMES)
print(len(report.selected()), "skills imported")

# One harness -> another
results = reverse_convert(AgentFormat.GEMINI, AgentFormat.CURSOR)
for r in results:
    print(r.skill_name, r.output_dir, r.warnings)
```

## Development

```bash
pip install -e ".[all]"
pytest
python scripts/e2e_all_harnesses.py   # seeds every harness, installs into each
```

The suite includes `tests/test_matrix.py`, which converts a skill from **every** harness format to **every** harness format (16 × 16 = 256 combinations) and asserts the name, description, body, references, provenance marker, and spec validity survive.

## License

MIT — see [LICENSE](LICENSE).
