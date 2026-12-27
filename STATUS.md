# Hugging App status, 2026-12-27

## Scope

Austin approved the local-first release on 2026-11-05 (ADR-0001): the public catalog built from Apple's public feeds, with boards saved on the visitor's device. Cloud accounts and shared boards need their own reviewed release. Routes, storage keys, export fields and reference IDs stay stable.

## Current state

- PRs [#11](https://github.com/PatchworkMD/open-app-catalog/pull/11) through [#20](https://github.com/PatchworkMD/open-app-catalog/pull/20) merged into `master` on 2026-11-09.
- The catalog is live at [catalog.patchworkmd.dev](https://catalog.patchworkmd.dev/).
- The daily **Update catalog** workflow is active, scheduled for 06:17 UTC, and commits refreshed catalog snapshots to `master`.
- `Validate catalog` runs on pull requests and `push/**` branches.

## Gates for Austin

These are decisions, not done. No agent may implement them before Austin answers.

| Gate                                              | Decided? | Recommended option                                                                                           | Alternative                                                                                        |
| ------------------------------------------------- | -------- | ------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------- |
| Show the `#flows` route as **Collections**        | No       | **Yes, A:** change the visible nav label and copy only; keep `#flows`, `flows:` board keys and export fields | B: keep **Flows** as an accepted visible alias and record its meaning in GLOSSARY.md               |
| Durable triage mechanism                          | No       | **Yes, A:** create `needs-triage`, `needs-info`, `ready-for-agent` and `ready-for-human` on GitHub           | B: approve another durable, queryable mechanism and update `docs/agents/triage-labels.md` to match |
| Keep PRs #4 to #7 open as cloud-release reference | No       | **Yes**, keep them open                                                                                      | Archive the branches, with Austin's approval                                                       |

These gates remain open; this status does not change any product decision.
