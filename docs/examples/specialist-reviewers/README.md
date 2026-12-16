# Example specialist reviewers

Two example briefs for [specialist reviewers](../../configuration.md#specialist-reviewers), plus an offline walkthrough that shows what each one does to a Verify round and to the Merge Gate.

| File | Reviewer | Role | Flags |
| --- | --- | --- | --- |
| [`maintainability.md`](maintainability.md) | `maintainability` | `advisory` | Duplicated logic added by the Change. Shown, never waited for. |
| [`sdk-compatibility.md`](sdk-compatibility.md) | `sdk-compat` | `required` | A removed or renamed public SDK name, against the checked-in `api/public-api.txt` baseline. Blocks publication and landing until it passes or the owner countersigns. |

## Use them on a Repository

Only the owner writes the policy, from a terminal outside the `factonio` worker profile:

```sh
hermes factonio specialists set <repo> maintainability --name "Maintainability" --role advisory \
  --brief-file docs/examples/specialist-reviewers/maintainability.md --confirm
hermes factonio specialists set <repo> sdk-compat --name "SDK compatibility" --role required \
  --brief-file docs/examples/specialist-reviewers/sdk-compatibility.md --confirm
hermes factonio specialists list <repo> --json
```

The brief text is stored in the Repository registry under the Hermes home. Editing a file here later changes nothing until you run `specialists set` again. The SDK brief expects a checked-in `api/public-api.txt` on the base branch. Adapt the path and the package names to your SDK.

## The offline walkthrough

[`tests/test_specialist_examples.py`](../../../tests/test_specialist_examples.py) runs the four cases below over [`walkthrough-fixture.json`](walkthrough-fixture.json): two small SDK Repositories, `acme-sdk` with the baseline and `legacy-sdk` without it.

```sh
python3 tools/run_tests.py tests.test_specialist_examples
```

It builds disposable local Git Repositories in a throwaway Hermes home, sets both briefs with `specialists set --brief-file`, then runs the real `verify`, `specialists status`, `countersign --specialist` and `land-change` commands. No forge, network or SDK download is used: any forge CLI call, or a Factonio Git call that would reach a remote, fails the test. A deterministic script stands in for the two specialist workers: it applies each brief's rule using only its Card, the base branch and checked-in files, and completes the Card with a `verdict`, `reason` and `findings`.

| Case | Change | `sdk-compat` (required) | `maintainability` (advisory) | Gate |
| --- | --- | --- | --- | --- |
| `advisory-duplication` | Adds two request helpers with the same body | `pass` | `reject`, one duplication finding | `pass`: lands |
| `removed-public-method` | Removes `Client.close` for 2.0 and updates the baseline | `reject`: `close` is in the base branch's baseline | `pass` | `blocked`, then `countersigned` after the owner's `countersign --specialist sdk-compat`: lands |
| `docs-only` | Edits `README.md` only | `pass`, with the reason that a docs-only diff keeps every baseline name | `pass` | Both reviewers still get a Card: lands |
| `missing-baseline` | Adds `Client.ping` to `legacy-sdk` | `inconclusive`: no `api/public-api.txt` on the base branch | `pass` | `blocked` and countersignable: not landed |

The advisory `reject` in the first case never changes the gate. In the second, a countersign that names the advisory reviewer is refused, because it must name exactly the failing required reviewers. The `land_change` Decision Trail row then records the `specialist_review` and the countersign that decided it.
