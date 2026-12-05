# Qdrant owner backfill rollout

The owner backfill is a standalone operator command, not part of application
startup or deployment automation. Legacy points are never backfilled
automatically.

## Run order

1. Complete the source/database ownership migration first. Confirm every
   `Evidence` row in the target Qdrant collection has a resolvable
   `Evidence -> Document -> Source.owner_id` mapping.
2. Before enabling owner-filtered reads, or during a planned maintenance
   window, quiesce **all writers** to the target Qdrant evidence collection.
   Keep them stopped through the backfill and verification. The command does not
   pause writers or readers itself. Existing reads may continue only if they are
   safe under the pre-rollout behavior; do not claim or assume a zero-downtime
   rollout.
3. From `server/`, run:

   ```sh
   uv run backfill-qdrant-owners
   ```

   Ensure the process environment points to the target database and Qdrant
   collection. Do not run this against development or production resources
   while testing the procedure.
4. Require a successful exit and record the reported number of submitted
   updates. The count is submitted updates, not a count of confirmed changed
   points. Then verify that a collection-wide audit finds no missing
   `owner_id` values and that representative owner-filtered reads return only
   their intended owner's evidence. Resume writers only after verification and
   after owner-filtered reads are ready to be enabled.
5. If the command fails because a point has no source mapping or a malformed
   `owner_id`, do not enable owner-filtered reads or resume writers. Preserve
   the error, bounded sample point IDs, and reported count; repair the database
   mapping or malformed payload, then rerun the audit and backfill.

## Concurrency limitation

The backfill selects candidates with Qdrant's `IsEmpty(owner_id)` condition.
That condition includes missing and null values, and also matches an empty
array. In the isolated Qdrant instance used for verification, it did not match
an empty string; do not rely on that behavior to protect malformed empty values
across Qdrant versions or configurations. The filter cannot atomically
distinguish a genuinely legacy missing/null owner from every malformed empty
value. The pre-update audit rejects malformed values it observes, and the
conditional update preserves a concurrently written non-empty owner, but a
malformed empty value written after the audit could still be overwritten.
Therefore writers to the target collection must remain quiesced from before the
audit starts until backfill and verification finish. The command does not enforce
this operational requirement.
