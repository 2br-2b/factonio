# Factonio cold sidebar journey contracts (active, merge-blocking)

[`factonio-cold-sidebar.json`](factonio-cold-sidebar.json) is the documented copy of the required
`journeys-cold-sidebar` hook in the live `.factonio/harness.json`. The live hook is this object verbatim plus two
scheduling keys: `exclusive: true` (it runs alone before the other hooks, so they do not distort its timings) and
`timeout: 600`. `tests/test_journey_dogfood.py` pins live == example field for field. The contract is **active and
merge-blocking** (owner decisions `d_27e321e9ff39` and `d_0947798e1a78`).

It is a **synthetic proxy of the dashboard API reads** the Desktop sidebar mounts with, on a fixed synthetic workload:
a regression tripwire. It is **neither a real-history guarantee** (the workload is about 4x lighter than the live
board, see [Real-history gap](#real-history-gap-owner-accepted)) **nor an Electron render guarantee** (Desktop
rendering is excluded).

## The bound

Every journey uses `statistic: max`, `target: 2000`, `target_comparison: lt`: every measured sample, including every
whole 8-client batch, must finish strictly under 2.000 s; never an average, a percentile or a first-result-only figure.
10 samples are measured after 1 warmup, no failure is allowed and each sample has a 30 s timeout. There is no
`ceiling` and no retry. This is the Factonio sidebar owner's choice (`d_27e321e9ff39`), not a factory-wide default:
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

- The contract workload has 6 cards per workstream against a live average of 22, and the live board grows by 125 to
  590 cards a day. The real sidebar is over 2 s on the batch today; this gate says nothing about it.
- Real-history performance and a representative-scale journey belong to a separate follow-up Workstream, added as new
  journeys so the three here stay untouched.

Fresh exact-head measurement at adoption (2026-12-13; probe and dashboard API code identical to `main` @ `18db1d7e`;
contract workload, py3.11, Linux aarch64, 32 cores shared with other workers): `harness journeys --evidence` exit 0,
every journey `met` with 10/10 successes, max 410.8 ms first-useful, 436.6 ms complete, 876.0 ms 8-client batch. The
adoption PR records the exact head SHAs and the CI pilot maxima on `ubuntu-24.04` (job `Verify .factonio/ harness`)
with each run id.

## Reproduce

From a checkout, with a Python that imports Hermes and FastAPI:

```sh
python3 tools/journeys/cold_sidebar_probe.py --scale proposal --out "$TMPDIR/cold-sidebar.json"
hermes factonio harness journeys . --evidence "$TMPDIR/cold-sidebar.json" --json
```

Exit 0 means every journey is `verdict: met` with 10 successes, 0 failures and `value_ms < 2000`. Evidence from another
commit fails `stale_evidence`. `--scale smoke` (3 workstreams, 1 sample per journey) only proves the probe runs; its
evidence fails `evidence_mismatch` and `insufficient_samples`. The probe writes nothing outside `--out` and its
temporary directory. `hermes factonio harness journeys . --json` lists the live contracts.

## Enforcement

- **CI** (`.github/workflows/ci.yml`, job `Verify .factonio/ harness`, `ubuntu-24.04`): `harness check --run-hooks
  --parallel-hooks` executes the required hook at the checked-out head; its evidence must carry that head's SHA and
  must not pre-exist. `harness check --base <PR base sha>` fails any journey loosening against the committed base:
  raising a `target`, editing `tools/journeys/cold_sidebar_probe.py` or removing the hook each exit 1 with a
  `gate_loosening.loosened_journeys` entry. The job approves in a throwaway `HERMES_HOME`, which proves nothing; the
  trust anchors are branch protection (required check `CI passed`), the base comparison and the hook itself.
- **Mechanical Verification** runs hooks only when the live command digest equals the owner's approved digest, reports
  journey loosening against the base, and binds a journey receipt to the UTC day and the base commit.
- Known limit: a Change that edits `.github/workflows/ci.yml` is not blocked by the Harness; Code Check and the owner's
  merge review cover it.

## Owner approval

Adding the hook changes the Harness command digest. The owner, never an agent (workers get `owner-only`), approves the
adoption PR's exact head outside any worker profile or Kanban run, after reviewing the printed command list:

```sh
hermes factonio harness approve omnim-ai/factonio --ref <full 40-hex head sha of the adoption PR>
```

A new journey is not loosening, so `--accept-journey-loosening` is not used. The store holds one active digest per
Repository: approve and merge back to back, then restack other open Changes on `main`.
