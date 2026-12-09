# Contributing

Thanks for helping. The Agent Software Factory is open core: everything outside `licensed/` is Apache-2.0 and
welcomes contributions; `licensed/` is under a commercial licence and is maintained by the project.

## Before you start
- Read [AGENTS.md](AGENTS.md) (how the code is organised and the rules every change keeps) and
  [docs/planning/README.md](docs/planning/README.md) (the plan: what's next and why).
- For anything bigger than a fix, open an issue first so we can agree on the shape.
- Security problems go to [SECURITY.md](SECURITY.md), never a public issue.

## Developer Certificate of Origin
Every commit is signed off under the [Developer Certificate of Origin 1.1](https://developercertificate.org/): you
certify that you wrote the change or have the right to submit it under the project's licence. Sign off with
`git commit -s`; the trailer must name the commit author's email. CI (`scripts/dco-check.py`) checks every commit of a
pull request (Dependabot's commits excepted: a bot cannot certify, so whoever merges them answers for them). We
don't ask for a contributor licence agreement.

## Making a change
1. Branch from `main`.
2. Develop with the quiet checks: `scripts/check changed` while you work, `scripts/check all` (= CI) before you push.
3. Tests are the contract: a new rule gets a test that also shows an ordinary case doesn't trip it.
4. Update the plan in the same branch when your change finishes, starts or reshapes a roadmap item.
5. Record a significant decision as an ADR in `docs/adr/` with its Best practices section.
6. Open a pull request with the template filled in. Keep it to one subject.

## Dependencies
A new dependency needs a licence `scripts/third-party.py --check` accepts, and `THIRD_PARTY.md` regenerated in the same
pull request. Images and downloads are pinned by digest and checksum (`scripts/pin-images.py`).

## Code of conduct
Taking part means following our [code of conduct](CODE_OF_CONDUCT.md).
