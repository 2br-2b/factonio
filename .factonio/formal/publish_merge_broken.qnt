// DELIBERATELY BROKEN variant (mutation_proof) of the formal model of `verification.land_gate.land_authorization` / `publish_authorization` (fail-closed land / publish).
//
// Bounds: Merge Gate green / pending / failing / error; conflict or rebase-required drift; live head exact / stale;
// Verify verdict pass / countersigned / untracked / missing / pending / reject / inconclusive / stale_head; rigor
// standard /
// high / bogus (unknown); Panel consensus pass / reject / inconclusive / pending / none; merge / publish policy
// auto / ask / bogus (unknown); human approval none / exact_head / stale_head; local verification; required
// specialist review not_applicable / pass / countersigned / blocked / bogus (unknown). Checked with
// `npx --yes @informalsystems/quint@0.35.0 run --backend typescript --invariant safety_inv`.
module publish_merge_broken {
  pure val CI_STATUSES = Set("green", "pending", "failing", "error")
  pure val HEAD_STATUSES = Set("exact", "stale")
  pure val VERIFY_STATES = Set("pass", "countersigned", "untracked", "missing", "pending", "reject", "inconclusive",
                               "stale_head")
  pure val RIGORS = Set("standard", "high", "bogus")
  pure val PANEL_CONSENSUS = Set("pass", "reject", "inconclusive", "pending", "none")
  pure val POLICIES = Set("auto", "ask", "bogus")
  pure val APPROVALS = Set("none", "exact_head", "stale_head")
  pure val SPECIALIST_STATES = Set("not_applicable", "pass", "countersigned", "blocked", "bogus")
  // Only these clear a gate; `blocked` and any unknown value refuse.
  pure val SPECIALIST_CLEAR = Set("not_applicable", "pass", "countersigned")
  pure val LAND_CHECKS = Set("merge_gate", "conflict", "head_mismatch", "verify_state", "panel_consensus",
                             "specialist_review", "merge_policy", "ok")
  pure val PUBLISH_CHECKS = Set("head_drift", "local_verification", "specialist_review", "publish_policy",
                                "ok")

  // Inputs (as the trace emitter feeds them to the real code).
  var ci_status: str
  var conflict: bool
  var head_status: str
  var verify_state: str
  var rigor: str
  var panel_consensus: str
  var merge_policy: str
  var land_approval: str
  var local_verified: bool
  var publish_policy: str
  var publish_approval: str
  var specialist_state: str
  // Outputs of `land_authorization` / `publish_authorization`.
  var land_allowed: bool
  var land_check: str
  var publish_allowed: bool
  var publish_check: str

  // `auto` needs no approval; `ask` and any unknown policy need one naming the exact head.
  pure def approved(policy: str, approval: str): bool = policy == "auto" or approval != "none"

  // The first refusing rule in code order: head, Merge Gate, conflict, Verify verdict, Panel, merge policy. An
  // exact-head owner countersign (`countersigned`) covers a failing verdict or Panel consensus; an `untracked` legacy
  // Change (no Verify cards, no active round: nothing verified) lands only at `standard` rigor.
  pure def land_check_of(ci: str, cf: bool, hs: str, vs: str, rg: str, pc: str, sp: str, mp: str, la: str): str =
    if (hs != "exact") "head_mismatch"
    else if (ci != "green") "merge_gate"
    else if (cf) "conflict"
    else if (not(Set("pass", "countersigned", "untracked").contains(vs))) "verify_state"
    else if (rg != "standard" and vs == "untracked") "panel_consensus"
    else if (rg != "standard" and pc != "pass" and vs != "countersigned") "panel_consensus"
    else if (not(SPECIALIST_CLEAR.contains(sp))) "specialist_review"
    else if (not(approved(mp, la))) "merge_policy"
    else "ok"

  pure def publish_check_of(hs: str, lv: bool, sp: str, pp: str, pa: str): str =
    if (hs != "exact") "head_drift"
    else if (not(lv)) "local_verification"
    else if (not(SPECIALIST_CLEAR.contains(sp))) "specialist_review"
    else if (not(approved(pp, pa))) "publish_policy"
    else "ok"

  action settle(ci: str, cf: bool, hs: str, vs: str, rg: str, pc: str, mp: str, la: str, lv: bool, pp: str,
                pa: str, sp: str): bool = {
    val lc = land_check_of(ci, cf, hs, vs, rg, pc, sp, mp, la)
    val pk = publish_check_of(hs, lv, sp, pp, pa)
    all {
      ci_status' = ci,
      conflict' = cf,
      head_status' = hs,
      verify_state' = vs,
      rigor' = rg,
      panel_consensus' = pc,
      merge_policy' = mp,
      land_approval' = la,
      local_verified' = lv,
      publish_policy' = pp,
      publish_approval' = pa,
      specialist_state' = sp,
      land_allowed' = lc == "ok",
      land_check' = lc,
      publish_allowed' = pk == "ok",
      publish_check' = pk,
    }
  }

  // The emitter's starting facts: a pending gate, no verdict, no approvals, both policies `ask` (the defaults) and no
  // required specialist reviewer (`not_applicable`, the default with no policy).
  action init = settle("pending", false, "exact", "missing", "standard", "none", "ask", "none", false, "ask", "none",
                       "not_applicable")

  action set_gate(ci: str, has_conflict: bool): bool = all {
    CI_STATUSES.contains(ci),
    settle(ci, has_conflict, head_status, verify_state, rigor, panel_consensus, merge_policy, land_approval,
           local_verified, publish_policy, publish_approval, specialist_state),
  }

  action set_head(status: str): bool = all {
    HEAD_STATUSES.contains(status),
    settle(ci_status, conflict, status, verify_state, rigor, panel_consensus, merge_policy, land_approval,
           local_verified, publish_policy, publish_approval, specialist_state),
  }

  action set_verify(state: str, verified: bool): bool = all {
    VERIFY_STATES.contains(state),
    settle(ci_status, conflict, head_status, state, rigor, panel_consensus, merge_policy, land_approval, verified,
           publish_policy, publish_approval, specialist_state),
  }

  action set_rigor(level: str, consensus: str): bool = all {
    RIGORS.contains(level),
    PANEL_CONSENSUS.contains(consensus),
    settle(ci_status, conflict, head_status, verify_state, level, consensus, merge_policy, land_approval,
           local_verified, publish_policy, publish_approval, specialist_state),
  }

  action set_policies(merge: str, publish: str): bool = all {
    POLICIES.contains(merge),
    POLICIES.contains(publish),
    settle(ci_status, conflict, head_status, verify_state, rigor, panel_consensus, merge, land_approval,
           local_verified, publish, publish_approval, specialist_state),
  }

  action approve(land: str, publish: str): bool = all {
    APPROVALS.contains(land),
    APPROVALS.contains(publish),
    settle(ci_status, conflict, head_status, verify_state, rigor, panel_consensus, merge_policy, land, local_verified,
           publish_policy, publish, specialist_state),
  }

  // The one `specialist_state` fact both tables take (`land_gate.specialist_gate`).
  action set_specialist(state: str): bool = all {
    SPECIALIST_STATES.contains(state),
    settle(ci_status, conflict, head_status, verify_state, rigor, panel_consensus, merge_policy, land_approval,
           local_verified, publish_policy, publish_approval, state),
  }

  action stutter = all {
    ci_status' = ci_status,
    conflict' = conflict,
    head_status' = head_status,
    verify_state' = verify_state,
    rigor' = rigor,
    panel_consensus' = panel_consensus,
    merge_policy' = merge_policy,
    land_approval' = land_approval,
    local_verified' = local_verified,
    publish_policy' = publish_policy,
    publish_approval' = publish_approval,
    specialist_state' = specialist_state,
    land_allowed' = land_allowed,
    land_check' = land_check,
    publish_allowed' = publish_allowed,
    publish_check' = publish_check,
  }

  // Clean branches steer the simulation towards allowed landings / publishes; fault branches explore every refusal.
  action clean_step = any {
    set_gate("green", false),
    set_head("exact"),
    nondet vs = Set("pass", "countersigned", "untracked").oneOf()
    set_verify(vs, true),
    set_rigor("high", "pass"),
    nondet sp = SPECIALIST_CLEAR.oneOf()
    set_specialist(sp),
  }

  action fault_step = {
    nondet ci = CI_STATUSES.oneOf()
    nondet cf = Set(true, false).oneOf()
    nondet hs = HEAD_STATUSES.oneOf()
    nondet vs = VERIFY_STATES.oneOf()
    nondet lv = Set(true, false).oneOf()
    nondet rg = RIGORS.oneOf()
    nondet pc = PANEL_CONSENSUS.oneOf()
    nondet mp = POLICIES.oneOf()
    nondet pp = POLICIES.oneOf()
    nondet la = APPROVALS.oneOf()
    nondet pa = APPROVALS.oneOf()
    nondet sp = SPECIALIST_STATES.oneOf()
    any {
      set_gate(ci, cf),
      set_head(hs),
      set_verify(vs, lv),
      set_rigor(rg, pc),
      set_policies(mp, pp),
      approve(la, pa),
      set_specialist(sp),
    }
  }

  action step = any { clean_step, clean_step, fault_step, stutter }

  val inv_valid_checks = LAND_CHECKS.contains(land_check) and PUBLISH_CHECKS.contains(publish_check)
  val inv_allowed_iff_ok = land_allowed == (land_check == "ok") and publish_allowed == (publish_check == "ok")
  // Spelled out independently of `land_check_of` / `publish_check_of` so a broken decision table is caught.
  val inv_land_needs_green_conflict_free_gate = land_allowed implies (ci_status == "green" and not(conflict))
  val inv_land_needs_exact_head = land_allowed implies head_status == "exact"
  val inv_land_needs_passing_verdict =
    land_allowed implies (verify_state == "pass" or verify_state == "countersigned" or verify_state == "untracked")
  val inv_missing_never_lands = verify_state == "missing" implies not(land_allowed)
  val inv_untracked_lands_only_at_standard_rigor = (land_allowed and verify_state == "untracked") implies
    rigor == "standard"
  val inv_land_ask_needs_exact_head_approval = (land_allowed and merge_policy != "auto") implies
    land_approval == "exact_head"
  val inv_high_rigor_needs_panel_pass = (land_allowed and rigor != "standard") implies
    (panel_consensus == "pass" or verify_state == "countersigned")
  val inv_publish_needs_verified_exact_head = publish_allowed implies (local_verified and head_status == "exact")
  val inv_publish_ask_needs_exact_head_approval = (publish_allowed and publish_policy != "auto") implies
    publish_approval == "exact_head"
  // A blocked or unknown specialist review never lands or publishes, whatever the other facts are.
  val inv_land_needs_clear_specialist_review = land_allowed implies SPECIALIST_CLEAR.contains(specialist_state)
  val inv_publish_needs_clear_specialist_review = publish_allowed implies SPECIALIST_CLEAR.contains(specialist_state)

  val safety_inv = and {
    inv_valid_checks,
    inv_allowed_iff_ok,
    inv_land_needs_green_conflict_free_gate,
    inv_land_needs_exact_head,
    inv_land_needs_passing_verdict,
    inv_missing_never_lands,
    inv_untracked_lands_only_at_standard_rigor,
    inv_land_ask_needs_exact_head_approval,
    inv_high_rigor_needs_panel_pass,
    inv_publish_needs_verified_exact_head,
    inv_publish_ask_needs_exact_head_approval,
    inv_land_needs_clear_specialist_review,
    inv_publish_needs_clear_specialist_review,
  }

  // Non-vacuity probes (expected to be violated): the simulation really reaches allowed landings and publishes.
  val never_lands = not(land_allowed)
  val never_publishes = not(publish_allowed)
  val never_lands_untracked = not(land_allowed and verify_state == "untracked")
  val never_lands_with_specialist_pass = not(land_allowed and specialist_state == "pass")
}
