# Research gate: plan (not built)

Status: planned 2026-12-21 for work order 3e717989. Nothing here is implemented; the verification-status page lists it
as open. It is written down so the evidence record's shape does not have to change when it is built.

## What it would do

A research task's completion claim cites sources. For each citation the agent supplies a source URL and a quoted span.
The harness, not the agent, fetches the URL, normalizes whitespace and punctuation the same way for the page and the
quote, and checks that the span occurs in the fetched text. It records the URL, the fetch time, the final URL after
redirects, the HTTP status, the SHA-256 of the fetched bytes, and where the span was found.

## What a match establishes, and what it does not

A match establishes **provenance**: the quoted words appeared at that address when the harness fetched it. It does not
establish that the statement is true, that the source is reliable, that the agent understood the passage, or that the
page still says it. The review view would say "quoted text found at the source", never "verified", and the claim state
for such a citation is `unverified` unless a separate, named check (a person, or a test) covers the truth of it.

## Design points to settle before building

* **Fetch by the harness only.** The agent is never trusted to have fetched. Fetched content is data: it is never
  passed back to the agent as instructions, and a page that tries to instruct is recorded as such.
* **Network.** The provider run already has uncontained network access; the fetcher is Studio's own process and can
  be limited to http and https, a size cap, a time cap, and a refusal of private addresses unless the owner allows them.
* **Failure is a state, not a pass.** Not found, found only after reformatting beyond the normalization, paywalled,
  script-rendered content with no text, a changed page, a redirect to another site and a fetch error each give
  `unverified` with the reason; none gives a pass.
* **Quote integrity.** Spans that are very short, or that match in many places, are refused as too weak to establish
  anything. A span split across elements is matched on text, not markup.
* **Reproducibility.** The fetched bytes are kept beside the record and hashed into it, so a reviewer sees what the
  harness saw even if the page later changes.

## Acceptance tests to write with it

1. A quote present in a served page is recorded with its fetch hash and offset; the same quote altered by one word is
   not found.
2. A page that changes between two fetches yields two records, not one.
3. A page containing instructions to the agent is recorded and not forwarded.
4. A fetch that is refused or times out leaves the claim unverified with the reason.
5. A match is never worded as truth in the record, the verdict or the review view (a text guard like the one on
   verdict text).
