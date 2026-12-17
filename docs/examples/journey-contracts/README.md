# Factonio cold sidebar journey contracts (benchmark example)

[`factonio-cold-sidebar.json`](factonio-cold-sidebar.json) preserves the original `journeys-cold-sidebar` contract.
Factonio runs the workload in the manually dispatched full CI suite, outside the everyday Harness. The example's
strict bound illustrates how other Repositories can enforce a latency target. Here elapsed times are advisory.

It is a **synthetic proxy of the dashboard API reads** the Desktop sidebar mounts with, on a fixed synthetic workload:
a regression tripwire. It is **neither a real-history guarantee** (the workload is about 4x lighter than the live
board, see [Real-history gap](#real-history-gap-owner-accepted)) **nor an Electron render guarantee** (Desktop
rendering is excluded).

## The bound

Every journey uses `statistic: max`, `target: 3000`, `target_comparison: lt`: every measured sample, including every
whole 8-client batch, must finish strictly under 3.000 s; never an average, a percentile or a first-result-only figure.
10 samples are measured after 1 warmup, no failure is allowed and each sample has a 30 s timeout. There is no
`ceiling` and no retry. This is the Factonio sidebar owner's choice (`d_27e321e9ff39`, raised from 2 s to 3 s by `d_50759eaae332` and `d_56cf059879c3`), not a factory-wide default:
Factonio has no global latency target.

## Journeys

All three are `scope: proxy` of the Desktop sidebar cold open. `cache: cold` means a fresh interpreter and a fresh copy
of the seeded home per sample (empty projection memo); the router import is untimed and the OS page cache is not dropped.

| id | phase | concurrency | end boundary (`signal`) |
| --- | --- | --- | --- |
| `factonio.sidebar.cold.first-useful` | `first_useful_result` | 1 | `GET /status` and the first `GET /v2/workstreams` page both 200 with at least one row (`sidebar.workstreams`) |
| `factonio.sidebar.cold.complete` | `completion` | 1 | `/status`, every `/v2/workstreams` page listing every seeded workstream and `GET /v2/inbox` holding every seeded needs-you item (`sidebar.inbox`) |
| `factonio.sidebar.cold.concurrent-batch` | `completion` | 8 | 8 clients released together, each running the complete read set; one sample is the whole batch, first request start to last parsed response, failing if any client fails (`sidebar.batch`) |

Workload (`workload.scale`): 177 workstreams, 6 Kanban cards each (a done Define, 4 done Builds carrying a Change, one
Build blocked `needs_input`) and 2,000 Decision Trail rows, seeded with a fixed RNG seed through the public Hermes
Kanban (`create_task`, `complete_task`, `block_task`) and Factonio trail (`log_decision`) APIs into a temporary home.
Card ids and timestamps come from Hermes and differ between runs; counts, titles, statuses and metadata do not.

## Real-history gap (owner-accepted)

Same probe read sets, 10 measured after 1 warmup, all samples successful, max ms (measured 2026-12-13 at `38e25e35`;
the 4-core rows at `f79da828`):

| Home | Interpreter / CPUs | first-useful | complete | 8-client batch |
| --- | --- | --- | --- | --- |
| Contract workload: 177 x 6 cards (1,062), 2,000 trail rows | py3.11, 32 cores | 586.7 | 430.4 | 918.7 |
| Same | py3.14, pinned to 4 cores | 449.2 | 472.8 | 857.0 |
| Synthetic at live counts: 203 x 22 (4,466 cards), 12,420 rows | py3.11, 32 cores | 1448.0 | 1493.4 | 2299.9 |
| Real frozen snapshot 2026-12-11: 177 workstreams, 4,310 cards, 11,715 rows | py3.11, 32 cores | 1919.2 | 1996.0 | 3078.2 |
| Same | py3.14, pinned to 4 cores | 2148.1 | 2196.5 | 2689.1 |

The cold workload has 6 cards per workstream against the recorded average of 22. Compare the separate history
benchmark for larger workloads. At adoption on 2026-12-13, the cold workload recorded maxima of 410.8 ms for
first-useful, 436.6 ms for complete and 876.0 ms for the 8-client batch on a shared 32-core aarch64 host.

## Reproduce

From a checkout, with a Python that imports Hermes and FastAPI:

```sh
python3 tools/journeys/cold_sidebar_probe.py --scale proposal --out "$TMPDIR/cold-sidebar.json"
python3 tools/journeys/sidebar_history_probe.py measure --scale contract --out "$TMPDIR/sidebar-history.json"
```

The probes write evidence, not a pass against a latency target. Use **CI → Run workflow → full_suite** to run
both alongside the exhaustive tests. The workflow checks the revision, journey identities, sample counts and
outcomes and uploads both reports. It does not publish a release. Confirm all samples completed before comparing
maxima. A smoke run only checks the probe with a smaller workload.
