#!/usr/bin/env python3
# build_fpgames.py
# * Rebuilds the fpgames branch of kimau/godot from scratch: upstream master,
#   then one squashed commit per fork-only branch in fpgames_prs.FORK, then
#   one per upstream PR in fpgames_prs.INCLUDE (in order), then a last commit
#   that adds the README note and flammable.md.
# * Squashed commits carry their branch's content unchanged and skip the
#   pre-commit hooks (PR code was checked by CI upstream); the docs commit
#   runs them.
# * A branch that conflicts, is missing or adds nothing is skipped and listed
#   in flammable.md; the rest still go in. A PR already in master is dropped.
# * Before any push, the whole branch (diff, file names, commit messages) is
#   checked against a private list of terms that must never go public; the
#   list lives outside this repo (FPGAMES_LEAK_TERMS). No list, no push.
# * --push-only pushes the local build as it is (after you have tested it),
#   without rebuilding. --tag adds a dated tag to the pushed build.
# * --preview DIR writes README.md and flammable.md into DIR from the local
#   refs as they are, without fetching or touching the repo.
#
# Usage:  python fpgames/build_fpgames.py [--push | --push-only] [--tag] [--force]
#         python fpgames/build_fpgames.py --preview DIR
#         GODOT_DIR: the checkout to build in (default: the one holding this script).

import argparse
import datetime
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fpgames_prs as cfg  # noqa: E402

DOCS_SUBJECT = "Add fpgames light fork note to README and flammable.md"

# Node-based pre-commit hooks don't install everywhere; skip just those.
HOOK_ENV = dict(os.environ)
HOOK_ENV["SKIP"] = ",".join([s for s in (os.environ.get("SKIP"), "eslint,jsdoc,svgo") if s])


def read_here(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read().rstrip() + "\n"


# Read everything from this folder up front: a rebuild switches branches, and
# this folder may be part of the checkout being switched.
README_NOTE = read_here("readme_note.md")
FLAMMABLE_INTRO = read_here("flammable_intro.md")


def find_godot_dir():
    if os.environ.get("GODOT_DIR"):
        return os.environ["GODOT_DIR"]
    parent = os.path.dirname(HERE)
    if os.path.exists(os.path.join(parent, "SConstruct")):
        return parent
    sys.exit("Set GODOT_DIR to the Godot checkout to build in.")


GODOT_DIR = find_godot_dir()


def run(cmd, env=None):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def err_text(r):
    return ((r.stderr or "") + "\n" + (r.stdout or "")).strip()


def last_line(r):
    lines = err_text(r).splitlines()
    return lines[-1] if lines else f"exit code {r.returncode}"


def git(*args, check=True, env=None):
    r = run(["git", "-C", GODOT_DIR] + list(args), env=env)
    if check and r.returncode != 0:
        raise RuntimeError("git " + " ".join(args) + " failed:\n" + err_text(r))
    return r


def ref_sha(ref):
    r = git("rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def in_master(head, base):
    # Godot merges PRs with merge commits, so a merged PR's head is in master's history.
    return git("merge-base", "--is-ancestor", head, base, check=False).returncode == 0


def is_finished_build(sha):
    # A build from this script always ends with the docs commit.
    return git("log", "-1", "--format=%s", sha).stdout.strip() == DOCS_SUBJECT


# * Leak guard: terms come from a file outside the repo, so the list itself never goes public.
def load_leak_terms():
    path = os.environ.get("FPGAMES_LEAK_TERMS", "")
    if not path or not os.path.exists(path):
        return None, path or "(FPGAMES_LEAK_TERMS not set)"
    with open(path, encoding="utf-8") as f:
        terms = [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
    return terms, path


def term_regex(term):
    # Whole-word on any side that starts or ends with a letter or digit.
    pre = r"(?<![A-Za-z0-9])" if term[0].isalnum() else ""
    post = r"(?![A-Za-z0-9])" if term[-1].isalnum() else ""
    return re.compile(pre + re.escape(term) + post, re.IGNORECASE)


def leak_scan(base, tip):
    # Returns (hits, error). Scans added lines, file names and commit messages of base..tip.
    terms, path = load_leak_terms()
    if terms is None:
        return None, f"no leak term list at {path}; point FPGAMES_LEAK_TERMS at it"
    texts = [("commit message", ln) for ln in git("log", "--format=%B", base + ".." + tip).stdout.splitlines()]
    texts += [("file name", ln) for ln in git("diff", "--name-only", base, tip).stdout.splitlines()]
    cur = None
    for ln in git("diff", "-U0", "--no-color", base, tip).stdout.splitlines():
        if ln.startswith("+++ "):
            cur = ln[6:] if ln.startswith("+++ b/") else ln[4:]
        elif ln.startswith("+"):
            texts.append((cur, ln[1:]))
    hits = []
    for term in terms:
        rx = term_regex(term)
        hits += [(term, where, ln.strip()[:140]) for where, ln in texts if rx.search(ln)]
    return hits, None


def leak_check_ok(base, tip):
    hits, error = leak_scan(base, tip)
    if error:
        print(f"Leak check: NOT RUN, {error}.")
        return False
    if hits:
        s = "" if len(hits) == 1 else "S"
        print(f"Leak check: {len(hits)} HIT{s}, so this must not be pushed:")
        for term, where, ln in hits[:40]:
            print(f"  [{term}] {where}: {ln}")
        return False
    print("Leak check: clean.")
    return True


def push(tip, remote_branch, tag_date):
    # Force-push with a lease on what the fork had at fetch time (empty = must not exist yet).
    lease = f"--force-with-lease={cfg.BRANCH}:{remote_branch or ''}"
    r = git("push", lease, cfg.FORK_REMOTE, f"{tip}:refs/heads/{cfg.BRANCH}", check=False)
    if r.returncode != 0:
        print("PUSH FAILED: " + last_line(r))
        return
    print(f"Pushed {cfg.BRANCH} ({tip[:10]}) to {cfg.FORK_REMOTE}.")
    if tag_date:
        tag = "fpgames-" + tag_date
        git("tag", "-f", tag, tip)
        r = git("push", "--force", cfg.FORK_REMOTE, "refs/tags/" + tag, check=False)
        print(f"Pushed tag {tag}." if r.returncode == 0 else "TAG PUSH FAILED: " + last_line(r))


def push_only(args):
    local = ref_sha("refs/heads/" + cfg.BRANCH)
    if not local:
        sys.exit(f"No local {cfg.BRANCH} to push. Build it first.")
    if not is_finished_build(local):
        sys.exit(
            f"Local {cfg.BRANCH} ({local[:10]}) doesn't end with the README/flammable.md commit, so it isn't a finished build.\n"
            "Rebuild it first."
        )
    base = git("merge-base", f"refs/remotes/{cfg.UPSTREAM_REMOTE}/master", local).stdout.strip()
    if not leak_check_ok(base, local):
        sys.exit("Not pushing.")
    git("fetch", cfg.FORK_REMOTE, "--prune")
    push(
        local,
        ref_sha(f"refs/remotes/{cfg.FORK_REMOTE}/{cfg.BRANCH}"),
        datetime.date.today().isoformat() if args.tag else None,
    )


def fork_web_url():
    url = git("remote", "get-url", cfg.FORK_REMOTE, check=False).stdout.strip()
    if url.startswith("git@github.com:"):
        url = "https://github.com/" + url[len("git@github.com:") :]
    return url[:-4] if url.endswith(".git") else url


def write_text(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text.rstrip() + "\n")


def cell(text, link_prs=False):
    text = text.replace("|", "\\|")
    # A bare #123 in kimau/godot would point at the fork's own issues.
    return re.sub(r"(?<![\w\[/])#(\d{5,6})\b", lambda m: pr_link(int(m.group(1))), text) if link_prs else text


def pr_link(n):
    return f"[#{n}]({cfg.UPSTREAM_URL}{n})"


def label(r):
    return pr_link(r["pr"]) if r.get("pr") else f"fork: `{r['branch']}`"


def commit_cell(r, fork_url):
    c = r.get("commit")
    return f"[`{c[:10]}`]({fork_url}/commit/{c})" if c else "(set when built)"


# * README: master's README with the note right under the "# Godot Engine" title.
def render_readme(base):
    readme = git("show", base + ":README.md").stdout
    first, sep, rest = readme.partition("\n")
    if not first.startswith("# "):
        raise RuntimeError("README.md no longer starts with a '# ' title; place the note by hand.")
    return first + "\n\n" + README_NOTE + "\n" + rest.lstrip("\n")


# * flammable.md: intro, fork-only changes, PRs in, skipped, held, merged.
def render_flammable(base, results, date, fork_url):
    out = [
        FLAMMABLE_INTRO.format(
            date=date,
            base=base,
            base_short=base[:10],
            base_subject=git("log", "-1", "--format=%s", base).stdout.strip(),
        )
    ]
    good = ("ok", "preview")
    forks = [r for r in results if r["kind"] == "fork" and r["status"] in good]
    prs = [r for r in results if r["kind"] == "pr" and r["status"] in good]
    out.append(f"## Fork-only changes ({len(forks)})\n")
    out.append("Not upstream pull requests: changes that only make sense for this fork.\n")
    out.append("| Change | Area | Branch | Commit |")
    out.append("| --- | --- | --- | --- |")
    for r in forks:
        out.append(f"| {cell(r['title'])} | {r['area']} | `{r['branch']}` | {commit_cell(r, fork_url)} |")
    out.append(f"\n## Upstream pull requests in this branch ({len(prs)})\n")
    out.append("| PR | Change | Area | Commit |")
    out.append("| --- | --- | --- | --- |")
    for r in prs:
        out.append(f"| {pr_link(r['pr'])} | {cell(r['title'])} | {r['area']} | {commit_cell(r, fork_url)} |")
    skipped = [r for r in results if r["status"] not in good + ("merged",)]
    found_merged = [r for r in results if r["status"] == "merged"]
    if skipped:
        out.append(f"\n## Skipped in this build ({len(skipped)})\n")
        out.append("These are meant to be in the branch but did not go in this time.\n")
        out.append("| PR | Change | Why |")
        out.append("| --- | --- | --- |")
        for r in skipped:
            out.append(f"| {label(r)} | {cell(r['title'])} | {cell(r['note'], True)} |")
    out.append(f"\n## Open upstream, not in this branch yet ({len(cfg.HOLD)})\n")
    out.append("| PR | Change | Why not yet |")
    out.append("| --- | --- | --- |")
    for h in cfg.HOLD:
        out.append(f"| {pr_link(h['pr'])} | {cell(h['title'])} | {cell(h['why'], True)} |")
    out.append(f"\n## Already in Godot master ({len(cfg.MERGED) + len(found_merged)})\n")
    out.append("| PR | Change | Merged |")
    out.append("| --- | --- | --- |")
    for r in found_merged:
        out.append(f"| {pr_link(r['pr'])} | {cell(r['title'])} | before {date} |")
    for m in cfg.MERGED:
        out.append(f"| {pr_link(m['pr'])} | {cell(m['title'])} | {m['merged']} |")
    return "\n".join(out) + "\n"


# No "#123" or PR URL here: GitHub would add a "referenced this pull request"
# event to the upstream PR on every rebuild. flammable.md carries the links.
def commit_message(e, head, subjects):
    where = f"{cfg.FORK_REMOTE}:{e['branch']} at {head[:10]}"
    if e["kind"] == "fork":
        lines = [e["title"], "", f"Fork-only change from {where}; not an upstream pull request."]
    else:
        lines = [
            e["title"],
            "",
            f"Squashed from upstream pull request {e['pr']} ({where}).",
            "See flammable.md for the link.",
        ]
    if len(subjects) > 1:
        lines += ["", "Commits on the branch:"] + ["- " + s for s in subjects]
    return "\n".join(lines) + "\n"


def commit(message, verify, paths=()):
    # Returns None on success, or the hook/git error text. Hooks that fix
    # files in place fail the first attempt, so re-stage and retry once.
    fd, msgfile = tempfile.mkstemp(suffix=".txt", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(message)
        if not verify:
            r = git("commit", "--no-verify", "-F", msgfile, check=False)
            return None if r.returncode == 0 else err_text(r)
        for retry in (False, True):
            r = git("commit", "-F", msgfile, check=False, env=HOOK_ENV)
            if r.returncode == 0:
                return None
            if not retry:
                git("add", *paths)
        return err_text(r)
    finally:
        os.unlink(msgfile)


def entries():
    return [dict(e, kind="fork", pr=None) for e in getattr(cfg, "FORK", [])] + [dict(e, kind="pr") for e in cfg.INCLUDE]


def preview(outdir):
    base = ref_sha(f"refs/remotes/{cfg.UPSTREAM_REMOTE}/master")
    results = []
    for e in entries():
        head = ref_sha(f"refs/remotes/{cfg.FORK_REMOTE}/{e['branch']}")
        status = "missing" if not head else ("merged" if in_master(head, base) else "preview")
        note = f"no {cfg.FORK_REMOTE}/{e['branch']} branch in the local clone"
        results.append(dict(e, status=status, note=note))
    os.makedirs(outdir, exist_ok=True)
    write_text(os.path.join(outdir, "README.md"), render_readme(base))
    write_text(
        os.path.join(outdir, "flammable.md"),
        render_flammable(base, results, datetime.date.today().isoformat(), fork_web_url()),
    )
    print(f"Preview written to {outdir} (local refs, nothing fetched or changed).")


def build(args):
    if git("status", "--porcelain").stdout.strip():
        sys.exit("Working tree is not clean. Commit or stash first.")
    for remote in (cfg.UPSTREAM_REMOTE, cfg.FORK_REMOTE):
        if git("remote", "get-url", remote, check=False).returncode != 0:
            sys.exit(f"No '{remote}' remote in {GODOT_DIR}.")

    print(f"Fetching {cfg.UPSTREAM_REMOTE} master and {cfg.FORK_REMOTE} ...")
    git("fetch", cfg.UPSTREAM_REMOTE, "master")
    git("fetch", cfg.FORK_REMOTE, "--prune")
    base = ref_sha(f"refs/remotes/{cfg.UPSTREAM_REMOTE}/master")
    remote_branch = ref_sha(f"refs/remotes/{cfg.FORK_REMOTE}/{cfg.BRANCH}")
    local_branch = ref_sha("refs/heads/" + cfg.BRANCH)
    # An unpushed build from this script is fine to replace; anything committed on top of it is not.
    if local_branch and local_branch != remote_branch and not is_finished_build(local_branch) and not args.force:
        sys.exit(
            f"Local {cfg.BRANCH} ({local_branch[:10]}) has commits after the last build, "
            "so it may hold work that isn't pushed.\nPush or delete it, or pass --force to rebuild over it."
        )

    start = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if start == "HEAD":
        start = git("rev-parse", "HEAD").stdout.strip()
    date = datetime.date.today().isoformat()
    git("switch", "-C", cfg.BRANCH, base)
    print(f"Rebuilding {cfg.BRANCH} on {cfg.UPSTREAM_REMOTE} master {base[:10]}\n")
    try:
        assemble(args, base, remote_branch, start, date)
    except RuntimeError as ex:
        print(f"\nSTOPPED: {ex}\nYou are on {cfg.BRANCH}, part-built. Look around, then: git switch {start}")
        sys.exit(1)


def assemble(args, base, remote_branch, start, date):
    results = []
    for e in entries():
        head = ref_sha(f"refs/remotes/{cfg.FORK_REMOTE}/{e['branch']}")
        if not head:
            results.append(dict(e, status="missing", note=f"no {cfg.FORK_REMOTE}/{e['branch']} branch"))
            continue
        if in_master(head, base):
            results.append(
                dict(
                    e,
                    status="merged",
                    head=head,
                    note="in master already, so no commit; move it to MERGED in fpgames_prs.py",
                )
            )
            continue
        mb = git("merge-base", base, head).stdout.strip()
        subjects = git("log", "--reverse", "--format=%s", mb + ".." + head).stdout.splitlines()
        r = git("merge", "--squash", head, check=False)
        if r.returncode != 0:
            git("reset", "--hard", "HEAD")
            results.append(dict(e, status="conflict", head=head, note="conflicts on top of master: " + last_line(r)))
            continue
        if git("diff", "--cached", "--quiet", check=False).returncode == 0:
            results.append(dict(e, status="empty", head=head, note="adds nothing on top of master (merged already?)"))
            continue
        err = commit(commit_message(e, head, subjects), verify=False)
        if err:
            git("reset", "--hard", "HEAD")
            results.append(dict(e, status="commit failed", head=head, note=err.splitlines()[-1]))
            continue
        results.append(dict(e, status="ok", head=head, commit=ref_sha("HEAD"), n=len(subjects)))

    write_text(os.path.join(GODOT_DIR, "README.md"), render_readme(base))
    write_text(os.path.join(GODOT_DIR, "flammable.md"), render_flammable(base, results, date, fork_web_url()))
    git("add", "README.md", "flammable.md")
    docs_err = commit(
        DOCS_SUBJECT + "\n\n"
        "flammable.md lists the fork-only changes and upstream pull requests\n"
        "squashed into this branch, the ones held back, and the ones already\n"
        "in master.\n",
        verify=True,
        paths=("README.md", "flammable.md"),
    )
    if docs_err:
        git("reset", "--hard", "HEAD")

    print("=" * 72)
    for r in results:
        if r["status"] == "ok":
            s = "" if r["n"] == 1 else "s"
            what = f"ok   {r['commit'][:10]}  ({r['n']} commit{s} squashed)"
        else:
            what = f"{r['status'].upper()}: {r['note']}"
        name = f"#{r['pr']}" if r.get("pr") else "fork"
        print(f"{name:<8} {r['branch']:<38} {what}")
    docs = "ok" if not docs_err else "HOOKS REJECTED:\n" + docs_err
    print(f"{'README.md + flammable.md':<47} {docs}")
    print("=" * 72)
    tip = ref_sha("HEAD")
    clean = leak_check_ok(base, tip) if not docs_err else False
    if args.push and not docs_err and clean:
        push(tip, remote_branch, date if args.tag else None)
    elif args.push:
        reason = "the docs commit failed" if docs_err else "the leak check did not pass"
        print(f"Not pushing: {reason}.")
    else:
        print("Nothing pushed. Build and test it, then push this exact build with --push-only (--tag for a dated tag).")

    git("switch", start)
    print(f"Back on {start}. {cfg.BRANCH} is at {tip[:10]}.")


def main():
    ap = argparse.ArgumentParser(description="Rebuild the fpgames branch: master + one squashed commit per branch.")
    ap.add_argument("--push", action="store_true", help="rebuild, then force-push to the fork (with lease)")
    ap.add_argument("--push-only", action="store_true", help="push the local build as it is, no rebuild")
    ap.add_argument("--tag", action="store_true", help="with a push, also tag it fpgames-YYYY-MM-DD")
    ap.add_argument("--force", action="store_true", help="rebuild over a local fpgames with commits after the build")
    ap.add_argument("--preview", metavar="DIR", help="only write README.md and flammable.md into DIR")
    args = ap.parse_args()
    if args.preview:
        preview(args.preview)
    elif args.push_only:
        push_only(args)
    else:
        build(args)


if __name__ == "__main__":
    main()
