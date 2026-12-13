# Factonio Define API and Client Design Reference

Load with `skill_view(name="factonio:define", file_path="references/api-and-client-design.md")` when a Workstream adds or modifies an HTTP/RPC/IPC API, a wire payload, or a client data-fetching flow. Decide the wire contract in `spec.md` before any handler or fetcher exists, so Build, Code Check, and Behavior Check all judge the same shape.

The required output is the observable contract: behavior, failure cases and, where relevant, compatibility. Repository-enforced rules (One Domain Core, no silent truncation) still apply. The mechanisms below (caching, singleflight, pagination strategies, polling, rollout fallbacks) are options to weigh, not requirements, unless the actual contract or a measured need calls for one; fill only the template lines that apply.

## When to load and the Information Barrier

- Add an `### API & Client Contract` subsection under `## Technical approach` in `spec.md` (template below).
- Pair every contract rule with an observable check in `acceptance.md` (public routes, status codes, payload fields, page limits), never internal names.
- Author prose edge-case Holdouts for the contract's failure modes (truncation past a page limit, unreadable store, concurrent mutation, rollout skew). Never mention or leak Holdouts inside `spec.md` or `acceptance.md`.

## 1. Contract-first and evolution

- Write request, response, and error schemas before handlers; the schema is the contract, handlers implement it.
- **Hyrum's Law and the One-Version Rule:** every observable field, ordering, and error text becomes depended on, and clients cannot all upgrade at once. Prefer additive evolution (new optional fields, new endpoints) over renames or removals; use open enums and tolerant readers that ignore unknown fields and unknown enum values.
- One consistent error envelope (for example `{"error": {"code", "message"}}`) with honest HTTP status semantics: `400`/`422` for invalid input, `404` for unknown entities, `409` for conflicts, `5xx` only for server faults.
- Validate strictly at the boundary of new contracts or explicitly authorized breaking changes: wrong types, empty or whitespace-only strings, `NaN`/`inf`, and out-of-range limits are rejected, not coerced. When modifying an existing endpoint, preserve its currently accepted or coerced inputs unless the Workstream explicitly authorizes tightening them.
- Non-idempotent writes accept an idempotency key (or are naturally idempotent) so a retried request never duplicates effects.
- Zero leaks: responses never expose internal filesystem paths, storage schema, row ids that are not public identifiers, or stack traces.

## 2. View-shaped read models (Summary vs. Detail)

- Shape reads around what the client renders (backend-for-frontend): never force a client to reconstruct aggregate parent state (lists, counts, badges, status) by fetching and folding a flat child collection.
- Split a lightweight parent-grain **summary** endpoint (counts, status, timestamps; zero raw nested child dumps) from a lazy per-entity **detail** endpoint loaded on expand or focus.
- Summary aggregates must agree with what the matching detail endpoint returns for the same snapshot.
- **One Domain Core (zero client-side mirroring):** domain rules (state transitions, policy and eligibility checks, verdict and panel aggregation, slug and vendor normalization, validation, Information Barrier filtering) live only in the backend core. Clients render server-computed projections (`state`, typed enums, `actions[]` with `enabled`/`disabled_reason`/`pins`); they never re-derive aggregate state from raw child lists or port backend helpers into frontend code.
- **Never gate mutations on display strings:** action eligibility and confirmation payloads come from typed server descriptors, never from matching human-readable badge labels.

## 3. Pagination grain and no silent truncation

- Paginate at the entity grain the UI renders (parents in a parent list, children inside one parent's detail).
- Never silently clip a cross-parent child list that clients aggregate across parents: a global `LIMIT 100` drops whole parents without any signal.
- Use cursor/keyset pagination for growing or real-time collections; use offset pagination only for small, bounded admin tables.
- Always expose explicit pagination or truncation metadata (`next_cursor`, `has_more`, `truncated`, totals) or return unclipped per-parent detail.

## 4. Query and snapshot consistency

- Read paired projections (summary plus counts, list plus totals) over one database connection inside one read transaction/snapshot, so a concurrent write cannot make them disagree.
- Batch multi-entity reads with chunked `IN (...)` queries instead of N+1 connection opens or per-entity queries.
- Never fetch governing state rows (latest status, supersession, verdicts) through an arbitrary recent-N window; use targeted queries that preserve supersession and history semantics.

## 5. Client data fetching, state, and rollout skew

- Poll compact summaries, not heavy details; fetch details only for the expanded or focused entity.
- Eliminate request waterfalls (issue independent reads in parallel) and deduplicate concurrent reads of the same resource.
- Keep the server cache (fetched data) distinct from local UI state (selection, expansion, drafts) so a refresh never clobbers user input.
- Guard mutations with single-flight, idempotent locks that survive background refreshes and late detail arrival; a refresh must not re-enable a pending action.
- Cancel stale in-flight fetches (`AbortController` or a request epoch) so an older response never overwrites a newer one.
- Handle all four screen states: `loading`, `error`, `empty`, and `content`. A refresh error over cached content is non-destructive: keep the content and surface the error.
- **Rollout skew is transport-only, never domain mirroring:** advertise features through a server capability list (`capabilities[]`) or additive optional fields. When a newer UI talks to an older backend that lacks a capability, degrade gracefully (hide or disable the feature with a clear notice); never rebuild backend domain logic in the client.
- When UI and backend deploy independently, design backward-compatible rollout fallback: for example, fall back per poll to the older endpoint on `404`/`405`, but never mask `5xx` or network errors as "endpoint missing".

## 6. Scale and cache discipline

- Name the growth axis (parents, history rows, files) and measure at that scale: a seeded multi-parent growing history, never a single-entity fixture.
- **No per-row scan over another growing collection:** index the other collection once by the scope key (map, `GROUP BY`, indexed column) instead of filtering it per row.
- **Deduplicate before expensive per-row transforms:** collapse repeated rows before scrubbing, parsing, or rendering, so each transform runs once per distinct input.
- **Per-entity cache grain:** a per-entity cache key holds only that entity's inputs (its rows, files, config read-set), never a global store/directory fingerprint; an unrelated write keeps every other entity warm, and a write the entity read re-projects it on the next read.
- **Singleflight shared read caches:** a shared read cache behind polling or live feeds coalesces concurrent misses for one key into one computation; every waiter gets the same result or the same exception, and exceptions are never cached.
- **Bootstrap never blocks scoped reads:** scoped UI reads fire on mount in parallel with a heavy global status/bootstrap aggregate and never wait on it; capability gaps degrade per read (`404`/`405`).

## `### API & Client Contract` template for `spec.md`

```markdown
### API & Client Contract
- Endpoints / wire shapes: <route or RPC> -> <summary vs. detail payload; fields; open enums>
- Errors: <envelope>; <status codes per failure>; fail-closed on <unreadable store / invalid input>
- Pagination: <entity grain>; <cursor | offset (bounded only)>; <limit bounds>; <truncation metadata or unclipped per-parent detail>
- Consistency: <one connection + one read snapshot for paired projections>; <chunked IN batching>; <no recent-N windows over governing rows>
- Evolution: <additive fields only | versioning>; <idempotency key on non-idempotent writes>
- Client: <poll summaries at N s>; <lazy detail on expand>; <dedup + AbortController/epoch>; <single-flight mutations>; <loading/error/empty/content>
- Thin client boundary: <server-projected state / enums / actions[]>; zero backend-logic mirrors in frontend code; <capability flag for rollout skew>
- Scale: <growth axis>; <index/dedupe>; <cache key grain>; <singleflight>; <bootstrap not blocking>
- Rollout skew: <old UI + new backend and new UI + old backend behavior>; <404/405 fallback; 5xx/network surfaced>
```
