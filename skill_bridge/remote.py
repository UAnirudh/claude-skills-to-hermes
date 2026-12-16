"""Skills read from a git repository instead of a harness directory.

A team can keep one repository of skills and let every harness read from it:
a profile names the repository, skill-bridge keeps a checkout in the cache, and
`sync` converts from that copy exactly as it would from `~/.claude/skills`.

The checkout is a cache, not a second source of truth. `sync` fetches the
configured ref before it reads, so a `git push` reaches the harnesses; `watch`
keeps reading the checkout it already has instead of fetching on every file
event; and a refresh drops the remote branches the repository deleted, so a
ref that is gone is an error instead of content read from a stale one. A fetch
that fails falls back to the last checkout, because an offline laptop can
still sync what it last saw. That fallback is reported, and
``on_refresh_failure: fail`` turns it into an error so CI cannot convert a
checkout the run could not update. A deleted ref is not that fallback: the
remote answered, so the run stops whatever the policy says.

Nothing here guesses at credentials. Git is run with its terminal prompt
disabled, with credential helpers told not to ask and with ssh in BatchMode,
so a private repository either works through the user's own ssh key or a
credential its helper already holds, or fails with a message saying so instead
of opening a window or asking for a passphrase nobody is there to type. A
token written into the URL is lifted out of it when the source is parsed and
handed to git as a header scoped to that repository, so it appears neither in
a message that names the source nor in the checkout's own config.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from skill_bridge.cache import GIT_DIR, cache_root
from skill_bridge.locking import DEFAULT_LOCK_WAIT, exclusive_run

#: Seconds a git command may take. A clone over a slow link is minutes; past
#: this the network has stopped answering rather than being slow.
GIT_TIMEOUT = 300


class RemoteError(RuntimeError):
    """A git source could not be read: missing repository, ref or git itself."""


class RefNotFound(RemoteError):
    """The repository answered, and it has no such branch, tag or commit.

    Kept apart from other failures because the last checkout is no fallback
    here: a fetch that succeeded and no longer finds the ref means the
    repository deleted it, so the copy on disk holds content that is gone.
    """


#: What a failed refresh does: keep the last checkout and report it (``warn``),
#: or stop the run (``fail``). A warning alone cannot stop CI from converting
#: content the run could not update, so a profile can ask for the error.
REFRESH_POLICIES = ("warn", "fail")


def normalize_refresh_policy(value: str | None) -> str:
    """``value`` as one of `REFRESH_POLICIES`, ``warn`` when it is empty.

    Called where a profile is read and again before git runs, so a misspelled
    setting is reported as the setting rather than as an unknown state.
    """
    policy = str(value or "warn").strip().lower()
    if policy not in REFRESH_POLICIES:
        raise ValueError(
            "on_refresh_failure must be one of "
            f"{', '.join(REFRESH_POLICIES)}, not '{value}'"
        )
    return policy


def _slug(url: str) -> str:
    """A readable folder name for ``url``, so the cache can be inspected."""
    tail = url.rstrip("/").replace("\\", "/").rsplit("/", 1)[-1]
    tail = re.sub(r"\.git$", "", tail)
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", tail).strip("-.")
    return cleaned or "repo"


def repo_slug(url: str) -> str:
    """The repository's short name, for a default profile name."""
    return _slug(url)


def _subdir_path(raw: str) -> str | None:
    """Normalized repository-relative directory, or None for the whole repo."""
    text = str(raw).strip().replace("\\", "/").strip("/")
    if text in ("", "."):
        return None
    parts = Path(text).parts
    if Path(text).is_absolute() or ".." in parts:
        raise RemoteError(
            f"'{raw}' must be a directory inside the repository: "
            "a git source cannot read outside its own checkout"
        )
    return text


#: Schemes whose userinfo is a credential. `ssh://git@host/repo` names the ssh
#: user, which is part of where to connect rather than a secret to hide.
_CREDENTIAL_SCHEMES = frozenset({"http", "https"})


def _split_credentials(url: str) -> tuple[str, str | None, str | None]:
    """``url`` without its userinfo, and that userinfo as user and password.

    Git reads userinfo in an http(s) URL only to authenticate with it, but the
    text also lands in whatever names the repository and in the clone's own
    config. Taking it out here keeps it out of both: `_run` hands it back to
    git for one command, scoped to this origin.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return url, None, None
    if parts.scheme.lower() not in _CREDENTIAL_SCHEMES or "@" not in parts.netloc:
        return url, None, None
    userinfo, _, host = parts.netloc.rpartition("@")
    if not userinfo or not host:
        return url, None, None
    username, sep, password = userinfo.partition(":")
    clean = urlunsplit(parts._replace(netloc=host))
    return clean, unquote(username), unquote(password) if sep else ""


@dataclass(frozen=True)
class GitSource:
    """A repository, the ref to read from it and the folder inside it."""

    url: str
    ref: str | None = None
    subdir: str | None = None
    #: Credentials lifted out of the URL. They are not part of the source's
    #: identity — two tokens to the same repository are the same checkout —
    #: and they stay out of its label, its repr and its cache key.
    username: str | None = field(default=None, repr=False, compare=False)
    password: str | None = field(default=None, repr=False, compare=False)
    #: Name of the environment variable holding the token, so a profile never
    #: contains the secret; and the username to send with it, for a host that
    #: wants one (GitLab's `oauth2`, Bitbucket's `x-token-auth`).
    token_env: str | None = None
    token_user: str | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Hold the invariants on every construction path, not just `parse`."""
        if self.token_env is not None:
            name = str(self.token_env).strip()
            object.__setattr__(self, "token_env", name or None)
        clean, username, password = _split_credentials(self.url)
        if username is not None or password is not None:
            object.__setattr__(self, "url", clean)
            if self.username is None:
                object.__setattr__(self, "username", username)
            if self.password is None:
                object.__setattr__(self, "password", password)
        if self.token_env and (self.username is not None or self.password is not None):
            raise RemoteError(
                "A git source takes its credentials from the URL or from "
                "token_env, not both"
            )
        if self.token_user is not None and not self.token_env:
            raise RemoteError("token_user only makes sense beside token_env")

    @classmethod
    def parse(
        cls,
        value: str | dict[str, Any] | None,
        *,
        ref: str | None = None,
        subdir: str | None = None,
        token_env: str | None = None,
        token_user: str | None = None,
    ) -> GitSource:
        """Read ``git:`` config, which is a URL, a ``#ref`` URL or a mapping."""
        if isinstance(value, dict):
            url = value.get("git") or value.get("url")
            ref = value.get("ref", ref)
            subdir = value.get("path", subdir) or value.get("subdir", subdir)
            token_env = value.get("token_env", token_env)
            token_user = value.get("token_user", token_user)
        else:
            url = value
        if url is None or not str(url).strip():
            raise RemoteError("A git source needs a repository URL in 'git:'")
        text = str(url).strip()
        # `https://host/repo#main` reads as "this repo at main". Git does not
        # use the fragment, so taking it here loses nothing.
        if "#" in text:
            text, _, inline = text.partition("#")
            ref = ref or inline
        if not text.strip():
            raise RemoteError(f"A git source needs a repository URL, not '{url}'")
        chosen = str(ref).strip() if ref else ""
        clean, username, password = _split_credentials(text.strip())
        return cls(
            url=clean,
            ref=chosen or None,
            subdir=_subdir_path(subdir) if subdir else None,
            username=username,
            password=password,
            token_env=token_env,
            token_user=token_user,
        )

    @property
    def label(self) -> str:
        """How the source is named in reports: repository, ref, folder.

        The URL here never contains credentials, so this is safe to print — and
        every message, profile header and report goes through it.
        """
        text = f"{self.url}#{self.ref}" if self.ref else self.url
        return f"{text} ({self.subdir})" if self.subdir else text

    @property
    def config_url(self) -> str:
        """The URL as the profile wrote it, credentials included.

        Only `save_config` uses this: rewriting a profile must not turn a
        working private-repository source into one that cannot authenticate.
        Nothing displays it, and it is never handed to a command line.
        """
        if self.username is None and self.password is None:
            return self.url
        userinfo = quote(self.username or "", safe="")
        if self.password:
            # `user@host` and `user:@host` mean the same to git; the first is
            # what a token-only URL looked like before it was parsed.
            userinfo += ":" + quote(self.password, safe="")
        parts = urlsplit(self.url)
        return urlunsplit(parts._replace(netloc=f"{userinfo}@{parts.netloc}"))


@dataclass(frozen=True)
class RefreshFailure:
    """A checkout that could not be updated, and the copy the run used instead."""

    git: GitSource
    error: RemoteError
    path: Path

    def describe(self) -> str:
        """One line naming the repository, why it failed and what was read.

        The checkout is named with its commit and how old that commit is, so
        a fallback warning tells the reader how stale the content may be
        instead of only where it sits.
        """
        using = f"Using the checkout at {self.path}."
        sha, committed = _head_info(self.path)
        if sha:
            detail = f"commit {sha[:12]}"
            if committed is not None:
                detail += f", committed {_format_age(time.time() - committed)} ago"
            using = f"Using the checkout at {self.path} ({detail})."
        return f"Could not refresh {self.git.label}: {self.error}. {using}"


def _format_age(seconds: float) -> str:
    """A rough age in the largest whole unit, for a refresh warning."""
    seconds = max(0.0, seconds)
    if seconds < 60:
        return "under a minute"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    days = hours // 24
    if days < 30:
        return f"{days} day{'s' if days != 1 else ''}"
    months = days // 30
    if months < 12:
        return f"{months} month{'s' if months != 1 else ''}"
    years = max(1, days // 365)
    return f"{years} year{'s' if years != 1 else ''}"


def _head_info(dest: Path) -> tuple[str | None, float | None]:
    """The commit a checkout sits at and when it was committed (Unix time)."""
    try:
        output = _run(["log", "-1", "--format=%H %ct"], cwd=dest).strip()
    except RemoteError:
        return None, None
    sha, _, stamp = output.partition(" ")
    try:
        committed = float(stamp)
    except ValueError:
        committed = None
    return sha or None, committed


def checkout_commit(git: GitSource) -> str | None:
    """The commit this source's checkout sits at, or None when unreadable.

    A copy's marker records it beside the repository and path, so the commit
    a conversion was made from can be named later even after the branch has
    moved on.
    """
    dest = checkout_dir(git)
    if not (dest / ".git").is_dir():
        return None
    return _head_info(dest)[0]


def _ref_slug(ref: str) -> str:
    """A short, filesystem-safe piece of a ref name for a checkout folder.

    Branches like `release/2024` have a slash in them, and a checkout whose
    name cannot be read by a person is still a checkout nobody can find in the
    cache.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", ref).strip("-.")
    return cleaned[:24].strip("-.") or "ref"


def checkout_dir(git: GitSource) -> Path:
    """Where this repository at this ref is checked out, whether or not it exists.

    The ref is part of the identity, not just of the checkout. Two profiles can
    read two refs of one repository, and a shared working tree would have them
    overwrite each other on every run — while `watch`, which never fetches,
    reads whichever of them happened to run last.
    """
    material = f"{git.url}\0{git.ref or ''}".encode()
    digest = hashlib.sha256(material).hexdigest()[:10]
    name = _slug(git.url)
    if git.ref:
        name = f"{name}-{_ref_slug(git.ref)}"
    return cache_root() / GIT_DIR / f"{name}-{digest}"


def checkout_lock(git: GitSource) -> Path:
    """The lock that guards this checkout, whether or not it exists yet.

    It sits beside the checkout rather than inside it: a clone builds its tree
    in a staging directory and moves it into place, and a lock inside the
    directory would be moved away with the tree it guards. Two profiles on
    different refs of one repository take different locks, because they read
    and write different directories.
    """
    dest = checkout_dir(git)
    return dest.parent / f"{dest.name}.lock"


def _credentials(git: GitSource) -> tuple[str, str] | None:
    """The user and password to authenticate with, read when git runs.

    A variable named by ``token_env`` is read here rather than when the config
    is parsed, so the profile only ever names it and the value is whatever the
    command's environment holds. A variable that is not set is an error, not
    an anonymous attempt: the profile asked for a credential, and a clone that
    quietly tried without one would fail with a message about the repository
    instead of the variable.
    """
    if git.token_env:
        token = os.environ.get(git.token_env)
        if token is None or not token.strip():
            raise RemoteError(
                f"{git.label} reads its token from {git.token_env}, which is "
                "not set. Export it, or use a credential helper instead"
            )
        if git.token_user is not None:
            return git.token_user, token.strip()
        # The same shape as a token in a URL: `https://<token>@host/repo`.
        return token.strip(), ""
    if git.username is None and git.password is None:
        return None
    return git.username or "", git.password or ""


def _config_env(entries: dict[str, str]) -> dict[str, str]:
    """Git config ``entries`` carried in the environment for one command.

    A config entry set through the environment goes no further than the command
    it was set for, and unlike a value in argv `ps` does not show it. The
    machine's own config stays underneath: these are layered over it, after
    any entries the environment already carries.
    """
    try:
        base = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        base = 0
    env: dict[str, str] = {}
    for offset, (key, value) in enumerate(entries.items()):
        env[f"GIT_CONFIG_KEY_{base + offset}"] = key
        env[f"GIT_CONFIG_VALUE_{base + offset}"] = value
    env["GIT_CONFIG_COUNT"] = str(base + len(entries))
    return env


def _ssh_env() -> dict[str, str]:
    """Environment that stops ssh asking a person, so a sync cannot hang.

    `GIT_TERMINAL_PROMPT` only stops git's own prompt, `credential.interactive`
    only a helper's; ssh asks for a key's passphrase and for an unknown host
    key on its own terminal. BatchMode makes both fail with a message instead,
    which is the same answer the other two give. A command the user set keeps
    its own ssh config and gets the option added, and a machine whose git runs
    another ssh (`GIT_SSH`, plink on Windows) is left alone: BatchMode is an
    OpenSSH option, and it is git's own default elsewhere.
    """
    if os.environ.get("GIT_SSH"):
        return {}
    command = os.environ.get("GIT_SSH_COMMAND")
    if command is not None:
        if "BatchMode" in command:
            return {}
        return {"GIT_SSH_COMMAND": f"{command} -o BatchMode=yes"}
    program = shutil.which("ssh")
    if program is None:
        # git finds its own ssh beside itself when PATH has none, and naming
        # a command it cannot run would replace a working remote with an
        # error about a missing program.
        return {}
    return {"GIT_SSH_COMMAND": f'"{program}" -o BatchMode=yes'}


def _auth_config(git: GitSource) -> dict[str, str]:
    """Git config entries carrying ``git``'s credentials for one command.

    `git clone` copies a token in the URL into the checkout's own config, and
    git echoes the URL in some of its errors; a config entry set through the
    environment goes no further than the command it was set for. It is scoped
    to the repository's own origin, so a redirect or a submodule on another
    host never receives it, and it is not in argv, so `ps` does not show it.
    """
    credentials = _credentials(git)
    if credentials is None:
        return {}
    secret = f"{credentials[0]}:{credentials[1]}".encode()
    header = "AUTHORIZATION: basic " + base64.b64encode(secret).decode("ascii")
    parts = urlsplit(git.url)
    if parts.netloc:
        return {f"http.{parts.scheme}://{parts.netloc}/.extraheader": header}
    return {"http.extraheader": header}


def _run(
    args: list[str], *, cwd: Path | None = None, auth: GitSource | None = None
) -> str:
    """Run one git command, turning every failure into a RemoteError."""
    if shutil.which("git") is None:
        raise RemoteError(
            "Reading a git source needs git on PATH, and it was not found. "
            "Install git, or point the profile at a local directory instead"
        )
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    # GIT_TERMINAL_PROMPT stops git's own prompt, not a helper's: Git
    # Credential Manager, shipped with git on Windows and macOS, answers a 401
    # with a window of its own, and a sync would wait on a window nobody is
    # there to click. A helper may still answer with credentials it already
    # holds; this only says it must not ask a person.
    config = {"credential.interactive": "false"}
    if auth is not None:
        config.update(_auth_config(auth))
    env.update(_config_env(config))
    env.update(_ssh_env())
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            check=False,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise RemoteError(
            f"git {args[0]} did not finish within {GIT_TIMEOUT}s: the network "
            "may be down or too slow. Check the repository URL and your "
            "connection, then try again"
        ) from exc
    except OSError as exc:
        raise RemoteError(f"Could not run git {args[0]}: {exc}") from exc
    if proc.returncode == 0:
        return proc.stdout
    output = (proc.stderr or proc.stdout or "").strip()
    detail = _git_error_detail(output, proc.returncode)
    lowered = output.lower()
    if (
        "terminal prompts disabled" in lowered
        or "permission denied (public" in lowered
        or "host key verification failed" in lowered
    ):
        detail += (
            " (a private repository needs credentials git can use without a "
            "prompt: an ssh key, a credential helper or a token in the URL)"
        )
    raise RemoteError(f"git {args[0]} failed: {detail}")


#: Phrases that name why git failed, in the order git prints them. The advice
#: footer git ends remote errors with matches none of these.
_GIT_CAUSES = (
    "permission denied",
    "host key verification failed",
    "could not resolve hostname",
    "connection refused",
    "connection timed out",
    "operation timed out",
    "connection reset",
    "unable to access",
    "authentication failed",
    "does not appear to be a git repository",
    "does not exist",
    "repository not found",
    "no such file or directory",
    "not a git repository",
    "would clobber existing tag",
    "early eof",
    "rpc failed",
    "ssl",
    "tls",
    "returned error",
)


def _git_error_detail(output: str, returncode: int) -> str:
    """The most useful line of git's error output, without its advice footer.

    Git ends most remote failures with the same two lines ("Please make sure
    you have the correct access rights" / "and the repository exists."), so
    taking the last line reported only the tail of that advice and lost the
    reason above it: a missing repository, a denied ssh key or an unknown
    host. A line naming the cause comes first, then the first `fatal:` or
    `error:` line, then the last line left.
    """
    advice = {
        "please make sure you have the correct access rights",
        "and the repository exists.",
    }
    lines = [
        line.strip()
        for line in output.splitlines()
        if line.strip() and line.strip().lower() not in advice
    ]
    if not lines:
        return f"exit {returncode}"
    chosen = next(
        (line for line in lines if any(cause in line.lower() for cause in _GIT_CAUSES)),
        None,
    )
    if chosen is None:
        chosen = next(
            (line for line in lines if line.startswith(("fatal:", "error:"))),
            lines[-1],
        )
    return chosen.removeprefix("fatal: ").removeprefix("error: ")


def _rmtree(path: Path) -> None:
    """Remove a checkout, including the read-only files git leaves on Windows.

    `shutil.rmtree` alone stops at the first read-only object there, which is
    every file in `.git/objects`, so a checkout that has to be replaced would
    survive the attempt and fail the clone that follows.
    """
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                os.chmod(Path(root) / name, 0o700)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def _has_commit(repo: Path, ref: str) -> bool:
    try:
        _run(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo)
    except RemoteError:
        return False
    return True


def _select(repo: Path, ref: str) -> None:
    """Check ``ref`` out, preferring the fetched remote branch when there is one.

    After a fetch the remote-tracking branch has moved while a local branch of
    the same name has not, so `origin/main` is what the remote says now.
    """
    for candidate in (f"origin/{ref}", ref):
        if _has_commit(repo, candidate):
            _run(["checkout", "--quiet", "--force", candidate], cwd=repo)
            return
    raise RefNotFound(
        f"'{ref}' is not a branch, tag or commit in {repo.parent.name}; "
        "the repository may have deleted it, or the profile may name it "
        "wrong. Run `skill-bridge fetch --refresh` after fixing the ref"
    )


def _has_submodules(repo: Path) -> bool:
    """True when the checked-out tree names submodules to initialise."""
    return (repo / ".gitmodules").is_file()


def _update_submodules(repo: Path, git: GitSource) -> None:
    """Bring every submodule to the commit this checkout records.

    A clone without submodules leaves an empty folder where each submodule
    belongs, so skills kept there are invisible — and a guarded prune would
    read their copies as orphans whose source is gone. `sync` (and `fetch
    --refresh`) run this after checking out, and a clone runs it before the
    checkout is moved into place. The submodule URLs follow `.gitmodules`, so
    a repository that moved a submodule to another host follows it.

    Credentials stay scoped to the repository's own origin, so a submodule on
    another host gets no credentials from here and fails with the usual
    message if it needs some.
    """
    if not _has_submodules(repo):
        return
    _run(["submodule", "sync", "--recursive"], cwd=repo)
    _run(["submodule", "update", "--init", "--recursive"], cwd=repo, auth=git)


def _uninitialised_submodules(repo: Path) -> list[str]:
    """Submodule folders in this checkout that are still empty placeholders.

    An initialised submodule has its own `.git` (a file with a link to the
    superproject's modules folder, or a directory). A checkout cloned without
    submodules has the folder from the tree but nothing inside it.
    """
    try:
        text = (repo / ".gitmodules").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    missing: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("path"):
            continue
        key, _, value = stripped.partition("=")
        if key.strip() != "path":
            continue
        rel = value.strip().strip('"')
        if rel and not (repo / rel / ".git").exists():
            missing.append(rel)
    return missing


def _clone(git: GitSource, dest: Path) -> None:
    """Clone into a staging directory, then move it into place in one step."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{dest.name}-", dir=dest.parent))
    try:
        _run(["clone", "--quiet", "--", git.url, str(staging)], auth=git)
        if git.ref:
            _select(staging, git.ref)
        _update_submodules(staging, git)
        try:
            os.replace(staging, dest)
        except OSError:
            # Another run finished the same checkout first. Its copy is as good
            # as this one, so only a destination that is not a checkout at all
            # is an error worth reporting.
            if not (dest / ".git").is_dir():
                raise
    finally:
        if staging.exists():
            _rmtree(staging)


def _drop_stale_branches(dest: Path) -> None:
    """Delete the local branches whose remote branch the prune just removed.

    `fetch --prune` drops `origin/<branch>`, but a branch the clone made
    locally — the default branch, or the ref it checked out — stays and keeps
    resolving. A profile on that ref would then go on reading content the
    repository deleted, so a branch whose upstream is gone goes too.
    """
    listing = _run(
        ["for-each-ref", "--format=%(refname:short) %(upstream)", "refs/heads"],
        cwd=dest,
    )
    for line in listing.splitlines():
        name, _, upstream = line.partition(" ")
        if not upstream.strip() or _has_commit(dest, upstream.strip()):
            continue
        try:
            _run(["branch", "-q", "-D", name], cwd=dest)
        except RemoteError:
            # A branch that is checked out stays; the refresh selects the
            # configured ref afterwards anyway.
            continue


def _refresh(git: GitSource, dest: Path) -> None:
    """Move the checkout to what the remote has now.

    `--prune` drops the remote-tracking branches the repository deleted. Left
    behind, `origin/<ref>` keeps resolving for a branch that is gone, so a
    profile on that ref goes on converting content the repository no longer
    has instead of reporting the ref as unknown.
    """
    # `--prune` drops remote branches but not tags, so a tag the repository
    # deleted kept resolving and a profile on it went on converting content
    # that is gone. `--prune-tags` deletes the local tags the remote no longer
    # has, which makes the ref check below report the tag as unknown.
    _run(
        [
            "fetch",
            "--quiet",
            "--prune",
            "--prune-tags",
            "--tags",
            "--force",
            "origin",
        ],
        cwd=dest,
        auth=git,
    )
    _drop_stale_branches(dest)
    before = _run(["rev-parse", "HEAD"], cwd=dest).strip()
    if git.ref:
        _select(dest, git.ref)
    else:
        _run(["checkout", "--quiet", "--force", "FETCH_HEAD"], cwd=dest)
    try:
        _update_submodules(dest, git)
    except RemoteError:
        # The tree already moved to the new commit. A refresh that falls back
        # to the last checkout must put the tree back first, or it would read
        # a mix of two commits.
        try:
            _run(["checkout", "--quiet", "--force", before], cwd=dest)
            _update_submodules(dest, git)
        except RemoteError:
            pass  # rolling back is best effort; the original error still reports
        raise


def _inside(git: GitSource, dest: Path) -> Path:
    """The resolved folder a git source reads, which must stay inside the checkout.

    A repository can store a folder as a symbolic link, and a link that
    resolves outside the checkout would make a profile read a directory it
    never named. `_subdir_path` refuses `..` and absolute paths; this refuses
    the same escape through a link at read time.

    The path returned is always resolved: a cache root or a folder inside the
    checkout reached through a symbolic link gives the same path as its real
    location, so callers never compare a resolved path with an unresolved one.
    """
    root = Path(dest).resolve()
    if not git.subdir:
        return root
    path = root / git.subdir
    if not path.is_dir():
        raise RemoteError(
            f"{git.label} has no directory '{git.subdir}' in the checkout at {dest}"
        )
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError):
        raise RemoteError(
            f"{git.label} directory '{git.subdir}' resolves outside the checkout "
            f"at {dest}"
        ) from None
    return resolved


def checkout(
    git: GitSource,
    *,
    refresh: bool = False,
    on_failure: str = "warn",
    failures: list[RefreshFailure] | None = None,
    allow_fetch: bool = True,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> Path:
    """The resolved directory to read skills from, cloning or updating as needed.

    ``refresh`` asks for the remote's current commit. Without it an existing
    checkout is read as it stands: a watch loop should not fetch on every file
    event, and the source is local to the machine either way.

    A refresh that fails keeps the checkout it already has, so a run with no
    network still converts what it converted last time. ``on_failure="fail"``
    raises instead: CI must not convert a checkout it could not update without
    saying so. A caller that passes ``failures`` gets the attempt recorded
    there and reports it itself, which is why this module then stays quiet;
    without it the failure is a warning, for callers that print nothing.

    ``allow_fetch=False`` is `--offline`: an existing checkout is read as it
    stands and a missing one is an error naming the command that creates it,
    so the run never reaches the network — not even to clone.

    A clone or a refresh holds one lock for this checkout, so `sync` and
    `fetch` cannot create or update the same repository at once. ``lock_wait``
    is how long to wait for the other run; past it, `LockTimeout` names the
    lock that was busy. Reading the checkout afterwards is not guarded, and a
    caller that needs a stable tree reads it the moment this returns.
    """
    policy = normalize_refresh_policy(on_failure)
    if refresh and not allow_fetch:
        raise ValueError(
            "--offline reads the checkouts already in the cache; it cannot "
            "also ask for a refresh"
        )
    dest = checkout_dir(git)
    with exclusive_run(checkout_lock(git), wait=lock_wait):
        if not (dest / ".git").is_dir():
            if not allow_fetch:
                raise RemoteError(
                    f"{git.label} is not checked out at {dest}, and --offline "
                    "does not fetch. Run skill-bridge fetch first, or drop --offline"
                )
            if dest.exists():
                # A clone killed halfway leaves a directory with no repository
                # in it; nothing in there is worth keeping and clone would
                # refuse it.
                _rmtree(dest)
            _clone(git, dest)
        elif refresh:
            try:
                _refresh(git, dest)
            except RefNotFound:
                # Not a refresh failure: the fetch worked and the repository no
                # longer has the ref. The checkout still holds the content that
                # was deleted, so it is not read as a fallback whatever the
                # policy says.
                raise
            except RemoteError as exc:
                failure = RefreshFailure(git, exc, dest.resolve())
                if failures is not None:
                    failures.append(failure)
                if policy == "fail":
                    raise RemoteError(
                        f"Could not refresh {git.label}: {exc}. Refusing to read "
                        f"the checkout at {dest}, which may be stale "
                        "(on_refresh_failure: fail)"
                    ) from exc
                if failures is None:
                    warnings.warn(failure.describe(), RuntimeWarning, stacklevel=2)
    missing = _uninitialised_submodules(dest)
    if missing:
        raise RemoteError(
            f"{git.label} has uninitialised submodules ({', '.join(missing)}), "
            "so the skills kept there are not in the checkout. Run "
            "skill-bridge fetch --refresh to initialise them"
        )
    return _inside(git, dest)
