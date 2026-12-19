# CLAUDE.md — topchicken-labeler

A Bluesky labeller for the "Top Chicken" meme, built on the vendored
off-the-shelf `bsky-watch/labeler` (Go) plus a Python poller (`poller.py`) with
two loops: a crown **mirror** (announcer feeds → crown/alumni/record labels) and
a computed **eligible sweep** (`top-chicken-eligible` on unjudged posts, with a
state file on the volume for negation bookkeeping). See `README.md` for the meme
rules, label set, architecture, env vars, deploy, and the two gotchas
(cid-matched negations; WebSocket compression behind Railway's proxy). Design docs live in
`docs/plans/` — update them in the same commit when implementation diverges.

## Push and merge policy

Solo personal repo, no GitHub-triggered CI. **Push freely to `main`** — commits
and pushes don't need per-action confirmation. Production deploys are
gated separately (see Deploy), not by pushes here.

## Deploy

Runs on the R720 since 2026-12-18 (moved off Railway): the infra repo's
`hosts/r720/topchicken-labeler.nix` builds this repo (flake input
`topchicken-labeler`) into two systemd units, labeler + poller, with state in
`/var/lib/topchicken-labeler`. A deploy is: push here, bump that input in the infra
repo, deploy the R720. The signing key and the app password are sops secrets there
(`topchicken-signing-key`, `topchicken-app-password`) — never commit them. Resetting
the account's password revokes its app passwords: make a new one and update sops.

## Data note

The crowning history is mirrored live from the announcer feeds at runtime; there
is no checked-in dataset. The scratch extractor used during initial development
lives outside this repo at `~/src/scratch/topchicken/`.
