# Contributing

Thank you for looking. Fixes, new importers, adapters for another library, better tests and corrections to a score
are all welcome.

## How a change gets in

This repository is a one-way mirror of the open part of selftrials. Its history is written only by syncs, so a pull
request here is never merged directly. Instead:

1. **Open a pull request here**, against `main`. CI runs the Python suites, the TypeScript package and the sign-off
   check below.
2. **A maintainer reviews it here**, in the open. Discussion and requested changes happen on the pull request.
3. **Once accepted, a maintainer applies it to selftrials' own repository**, with your commits, your name as author
   and your sign-off kept as they are.
4. **The next sync brings it here**, and the maintainer closes your pull request with a link to that sync.

If a change can't be applied as it stands (it conflicts with work not yet synced, say), the maintainer says so on
the pull request and asks before changing it.

## Sign your work: the Developer Certificate of Origin

Every commit needs a `Signed-off-by` line with your name and email, matching the commit's author:

```
Signed-off-by: Avery Example <avery@example.com>
```

`git commit -s` adds it for you. It certifies the [Developer Certificate of Origin 1.1](https://developercertificate.org/):
that you wrote the change, or otherwise have the right to submit it under this project's licence. There is no
separate contributor agreement. To sign commits you already made: `git rebase --signoff main`, then force-push.

What you contribute is licensed under Apache-2.0, as section 5 of [LICENSE](LICENSE) says.

## What makes a change easy to accept

- **A test first.** Each Python package has a `tests/` folder run by `uv run pytest`; the TypeScript package's
  tests are in `ts/test`, run by `pnpm test`.
- **Synthetic data only.** A fixture is made by hand or by `selftrials_core.synth`, never cut from a real export
  and never copied from a vendor's documentation or another project's sample files; if it follows a published format,
  say which in the pull request. No real names, email addresses, device serial numbers, tokens or keys. selftrials' export refuses a tree holding
  anything that looks like a secret or a real address, so such a change can't be synced.
- **A method change is a new version.** Results pin the version of a score they were worked out with, so version 1
  of a score never changes its numbers. Bump the version, and say why on its method card.
- **Constants stay on the card.** Every number a score uses is in its `constants` and its card's words. A new
  constant that isn't printed there won't be accepted.
- **Keep the contract.** A new type goes into `schema/types.yaml` with its unit, shape and sensitive flag, an entry
  in `schema/mappings.yaml`, and a minor version; then regenerate `schema/FORMAT.md` (`uv run python -m
  selftrials_core.spec --write` in `py/core`). The importers emit only canonical units. A device maker's own score keeps its maker's name (`readiness.oura`) and
  never stands in for anyone else's.
- **An adapter hands over, it doesn't reimplement.** `bodydata.to.<library>` builds the input that library's own
  documentation describes and cites the version it was checked against; the library stays an optional extra, never
  a dependency of the reader.
- **No new dependencies without a reason** given in the pull request.

## Not here

The site (accounts, sharing, privacy, the device connections and the pages) is not open source, so a change to how
selftrials looks or behaves can't be made in this repository. Open an issue describing it instead.

Security problems go privately, as [SECURITY.md](SECURITY.md) explains, never in a public issue.
