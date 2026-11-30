# How fpgames is built

`fpgames` is generated, never edited by hand. Every commit in it above
upstream `master` comes from a branch on the fork, squashed into one commit:

1. Fork-only branches (`FORK` in `fpgames_prs.py`), such as this tooling and
   the FASTBuild build.
2. Upstream pull requests (`INCLUDE`), in order.
3. A last commit that adds the note at the top of `README.md` and writes
   `flammable.md` from the same list.

A pull request whose head is already in `master` is dropped automatically and
reported, so a rebuild after a merge sheds its commit. To change anything,
change the branch it comes from, push it, and rebuild.

## Files

| File | What it is |
| --- | --- |
| `fpgames_prs.py` | The list: remotes, branch name, `FORK`, `INCLUDE`, `HOLD` (open PRs left out, with the reason shown in flammable.md) and `MERGED`. |
| `build_fpgames.py` | Rebuilds the branch from that list. |
| `readme_note.md` | The note placed under the title of `README.md`. |
| `flammable_intro.md` | The top of `flammable.md`; `{date}` and the `{base...}` fields are filled in. |

## Adding a fork-only branch

Cut it from `master`, add it to `FORK`, and give every new path it adds a line
in `.github/CODEOWNERS` owned by `@kimau`, or the `validate-codeowners` hook
fails. Godot's hook also wants `@godotengine/buildsystem` on `.py`, `SCsub`,
`.bat` and `.sh` files, so a path with any of those lists both. Put each line
in the section for its top-level folder (`/fpgames/` sits before `# Main`,
`/misc/fastbuild/` in `# Misc`): lines from different branches that touch the
same spot would conflict when fpgames is assembled.

## Running it

```
python fpgames/build_fpgames.py              # rebuild locally, push nothing
python fpgames/build_fpgames.py --push-only --tag
python fpgames/build_fpgames.py --preview DIR
```

The rebuild needs a clean working tree. It fetches `origin` (godotengine/godot)
and the fork, resets the local `fpgames` branch to the latest `master`, adds the
commits, prints a summary and switches back to the branch you started on.
Squashed commits skip the pre-commit hooks so they match what was reviewed; the
README/flammable.md commit runs them.

`--push-only` pushes the local build exactly as it is, so you can test it first.
`--push` rebuilds and pushes in one go. Both force-push with a lease, so they
never overwrite something newer on the fork, and `--tag` adds a dated
`fpgames-YYYY-MM-DD` tag. `--force` rebuilds even when the local branch has
commits on top of the last build.

## Leak check

Before any push the script scans everything the branch adds over `master`
(added lines, file names, commit messages) for terms that must never be
published. The term list is private and lives outside this repository: point
`FPGAMES_LEAK_TERMS` at it. Without a list, or with any hit, nothing is pushed.

## Commit messages

Squashed commits name their pull request by number, without a link: a link in a
commit message pushed to a fork adds a "referenced this pull request" entry to
the upstream PR, and every rebuild would add another. `flammable.md` has the links.
