# Reviewed contract handoffs

A reviewed document can require an explicit owner decision before existing held
candidates land and existing specifications change. `reviewed_handoffs` owns that
transition; dispatch, review, landing and gap reconciliation keep their owners.

Register an immutable version-1 JSON manifest with `register-handoff --manifest
<path> --review <path>`. It contains a source run/review pin (and source landing
receipt), ordered held candidate pins, the plain-English question and choices,
full old/new specs with current state/edges/holds, and any exact wait receipt that
must be refreshed. The independent review file binds `payload_sha256` (SHA-256
of sorted, compact UTF-8 JSON), `verdict: approve`, `reviewer`, `notes` and
`exact_specs_reviewed: true`. This is a trusted operator evidence-import interface,
like recording a review; the caller must actually obtain that independent review.
Registration creates a current decision and a read-only `/handoff/<id>` page.

Only explicit Doug direction authorizes `decide-handoff --id <id> --sha256 <hash>
--decision approve --direction <actual direction>`. A review, agent recommendation
or proxy guess does not authorize this command. Rejection preserves all holds.
Repeated identical decisions are inert; conflicting decisions refuse.

Every tick releases at most the current reviewed candidate, waits for its normal
successful landing receipt, then advances the serial position. Once the contracts
land, one transaction archives old spec/approval/candidate evidence, installs the
exact reviewed and owner-approved specs, invalidates obsolete current candidate
reviews and refreshes the wait receipt with all its prerequisites. Ordinary build
and diff review follow. An amended held item is released only after successful
review of its new-spec candidate. No original design is sent back through review.

Admission rechecks the applicable identities, so generic hold release or spec
approval cannot bypass a pending handoff. Restarting does not duplicate changes.
Stale identities block the handoff and record a Factory repair event. A reviewed
replacement may name `supersedes` for an unapplied blocked/rejected/pending
handoff; it must retain exactly the same targets. After partial serial landing,
`landed_prefix` must preserve the original pins and progress. Those candidates
are neither relanded nor modified. A normal gate failure retains normal repair
under the existing approved spec; a changed repaired candidate requires a new
reviewed remaining proposal. Already applied amendments are never silently undone.
