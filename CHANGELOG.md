# Change history

Keep the current and previous release entries here. Before adding a release,
archive older entries verbatim, including links, in dated root-level
`CHANGELOG-ARCHIVE-YYYY-MM-DD.md` files (date of the newest archived entry).
Keep each archive within the same 800-word documentation cap and register
its exact path in `scripts/release_hygiene.py` as history. Root placement
preserves relative links. Keep the cut separator after the archive payload marker.
Archives are historical records, not current policy.

[Releases through 1.9.4, and earlier history](CHANGELOG-ARCHIVE-2026-10-08.md).

## 1.9.6 (2026-10-29)

Twelve-stream routing, updated models and preserved upgrades. [Migration](MIGRATION-v1.9.5-to-v1.9.6.md).

## 1.9.5 (2026-10-28)

AWF-210 version bump.

AWF-201 7/9: planning retention/recovery, 4,000 events/cycle ceiling, restricted sidecar permissions.

AWF-220: upgrade keeps strict-JSON PROJECT_CONFIG valid JSON.

Inventory covers planning/controller operation; bounded review/publication/provenance; installation/upgrade safety; Windows portability; diagnostics; manifests; release documentation. The release's first-parent log lists all ticketed and ticketless changes.

The 1.9.5 release includes the `.gitignore` replace-in-place installer and a retained Codex machine-log credential detector that refuses only high-confidence secret formats and exact environment credential values.

### Known issues (1.9.5)

- The Windows installed-runtime self-test can exceed its 3600-second budget on a loaded host.
- A stored bounded reason may not replay identically across a future status-report redaction change if the redaction grammar changes.
- `.git` metadata whose link count is greater than 1 is refused by the pinned file reader (#263).

Fixed in 1.9.5: AWF-18 (#63), AWF-19 (#88), AWF-21 (#61), AWF-22 (#75), AWF-23 (#82), AWF-24 (#52), AWF-31 (#80), AWF-32 (#78/#83/#190), AWF-33 (#102), AWF-34 (#131/#218), and AWF-35 (#113).
