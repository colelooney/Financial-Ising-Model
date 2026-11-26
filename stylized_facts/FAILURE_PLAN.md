# Failing tests in stylized_facts/tests: diagnosis and fix options

Written 2026-11-26. Diagnosis only: no source or test file was changed.

## What "failing" means here

`uv run pytest stylized_facts/tests` gives **97 passed, 35 xfailed** (30 s). Nothing fails outright. The 35
xfails are tests that fail on purpose against the current code, one or more per REVIEW.md item. Each is
`xfail(strict=True, raises=<exception>)`. This has two consequences for any fix:

1. When a fix works, the test XPASSes. Under `strict=True` that is reported as a **failure** until the
   marker is removed.
2. A fix that makes the code raise a *different* exception from the pinned one (for example a
   `ValueError` where the marker says `AssertionError`) is also reported as a failure. A few of the
   options below do this. They are marked **test conflict**: picking one means you decide to change what the
   test expects.

The values quoted below as "Observed" come from a scratch probe run against the current code (outside
the repo) or from the committed `results/*/figdata.pkl`.

**Categories used:** none of the failures is a syntax error.
- *Physics/model*: the simulated system differs from the stated Hamiltonian or dynamics.
- *Estimator*: a statistical estimator gives a wrong or undefined value on valid input.
- *Pipeline logic*: the calibration bookkeeping combines numbers that don't belong together.
- *Input validation*: bad input is accepted and fails later with an unrelated error, or not at all.
- *Edge case (numerical)*: short, tied or boundary inputs break indexing or linear algebra.
- *Reproducibility*: random streams depend on things they shouldn't.
- *Legacy bug*: in `FinancialIsingModel` / `plot_*`, which the pipeline does not use.
- *Data handling* and *Packaging/config*.

## Summary

| # | REVIEW | Tests | Category | Affects committed results? | Recommended option |
|---|---|---|---|---|---|
| 1 | A1 | 1 | Pipeline logic | No (all runs use 8 seeds) | 1b: per-run SE from τ_int |
| 2 | A2 | 2 | Pipeline logic | Yes, slightly (us100 σ0 −0.14 %) | 2c: re-thin all seeds at one measured k |
| 3 | A3 | 4 | Physics/model + input validation | No (J_ii = 0, J symmetric) | 3a + 3d + 3e |
| 4 | A4 | 1 | Physics/model | No at threshold 0.3 | 4a: warn |
| 5 | A5 | 1 | Physics/model (legacy) | No | 5a |
| 6 | A6 | 1 | Pipeline logic / docs | No | your call (6a vs 6b) |
| 7 | A8 | 1 | Input validation | No | 7a |
| 8 | A9 | 1 | Input validation | No | 8a |
| 9 | A10 | 1 | Estimator | No (n_pilot = 10,000) | 9a |
| 10 | A11 | 2 | Estimator | No (min τ_int in saved runs is 0.89) | 10b + 10d |
| 11 | A13 | 1 | Edge case (numerical) | No (it would have crashed) | 11a |
| 12 | A14 | 1 | Pipeline logic | No (default grid is sorted) | 12a |
| 13 | A15 | 3 | Edge case (numerical) | No (targets are thousands of days) | 13a/b/c |
| 14 | A16 | 1 | Estimator / edge case | Not checked | 14b |
| 15 | A17 | 1 | Estimator | Not checked | your call (15a/b vs 15c) |
| 16 | A18 | 4 | Legacy bug | No | 16a–d |
| 17 | A19 | 2 | Data handling | Only if calibrate_real.py is re-run | 17a + 17b |
| 18 | A20 | 2 | Packaging | No | 18a + 18b (lazy proxy) |
| 19 | A21 | 1 | Reproducibility | Yes on re-run (all streams change) | 19a |
| 20 | A22 | 1 | Reproducibility | Yes on re-run of that script | 20a |
| 21 | B8 | 1 | Input validation | No (grid max a = 0.3) | 21a |
| 22 | D1 | 1 | Packaging/config | No | 22a |
| 23 | D6 | 1 | Packaging/config | No | 23a |

Total: 35 tests.

---

## Severity 1: wrong numbers without an error

### 1. A1: the equilibration check passes vacuously with one run per start
**Test:** `test_calibration.py::test_equilibration_fails_when_starts_disagree_with_one_seed`
**Point of error:** `model.py:638-640` (`mean_se`) and `model.py:672-676` (the comparison).
**Diagnosis:** with one value, `std(ddof=1)` is NaN, so SE = NaN. `abs(diff) > 2·NaN` is always False, so
`equilibrated` stays True even when the random and all-up starts differ by a factor of 5 in σ_m.
Observed: `mean_se([0.3]) = (0.3, nan)`.
**Category:** pipeline logic.

| Option | Fix | Physical / statistical backing | Impact |
|---|---|---|---|
| 1a | Treat a NaN SE as "can't confirm": set `equilibrated = False` if either start has < 2 runs. | The check compares two ensembles started in opposite basins (disordered vs fully magnetised). With one sample per start there is no ensemble error bar, so equality can't be shown. Failing closed is the conservative reading. | Any `n_seeds = 1` calibration then selects no row. Quick checks with one seed stop working. Passes the test. |
| 1b | When a start has one run, use that run's own SE of the mean, σ·√(2τ_int/n), instead of the across-run SE. | Within one stationary run the variance of a time average is 2τ_int σ²/n (the same formula the z test already uses). It is the textbook MCMC error bar, so one long run does carry an error estimate. Works for σ_m only roughly (σ_m is a function of m², whose τ differs from m's). | Keeps one-seed runs usable and still flags the 5× case. Needs τ for m² for a correct SE on σ_m; using m's τ is an approximation. Passes the test. |
| 1c | Raise `ValueError` if `n_seeds < 2`. | Same as 1a, made explicit. | **Test conflict** (the test expects AssertionError). Simplest and clearest for users. |

**Recommendation:** 1b if one-seed quick runs matter to you; otherwise 1a. Committed results use 8 seeds, so none change.

**Status (2026-11-26): 1a implemented.** `aggregate_by_T0` now starts with `equilibrated = len(random_runs) >= 2 and len(up_runs) >= 2`; xfail marker removed. Suite: 98 passed, 34 xfailed.

### 2. A2: `consensus_row` mixes k across seeds and includes failed seeds
**Tests:** `test_calibration.py::test_consensus_k_is_a_measured_clock`, `::test_consensus_ignores_seeds_where_the_row_failed`
**Point of error:** `scripts/make_figures.py:244-246`.
**Diagnosis:** two separate problems.
1. `k = int(nanmedian(k per seed))`. With an even number of seeds the median can be a k that no seed
   measured (10 and 30 → 20), and `int()` truncates.
2. `sigma0` and `eps` are `nanmean`s over every seed, including seeds where the row failed. Each seed's
   `s_mean` was also measured at *that* seed's k, not at the deployed k.

Observed in committed results: for `figures_us100_2005_2024` the chosen row has k = 248, 248, 258 and
seed 43 failed it (`eps_defined`). Deployed σ0 = 0.5642; the mean over passing seeds only would be 0.5634
(−0.14 %). eps is unaffected because seed 43's eps is already NaN. In `results/figures` (29 stocks) all three seeds have
k = 18 and pass, so nothing changes.
**Category:** pipeline logic.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 2a | Average σ0 and ε only over seeds with `first_failure == "none"`; take k as `np.percentile(ks, 50, method="lower")` over those seeds. | A failed row's statistics weren't validated, so they shouldn't feed the deployed parameters. A lower median is always a measured value. | Smallest change. Passes both tests. Still deploys a σ0 that is partly measured at a different k (258 vs 248). |
| 2b | Take k = max over passing seeds. | Thinning more never hurts independence: if k decorrelates m in every seed, a larger k does too. | Deploys a slower clock, so fewer independent days per sweep and slightly different feedback timing. σ0 still mismatched unless re-measured. |
| 2c | Choose k as in 2a, then **re-compute** s and ε for every passing seed at that k from the raw runs (`thinned_stats(run["m"], k, window)`). | σ0 is the reference level of the feedback T = T0(σ/σ0)^−α. σ is measured on m sampled every k sweeps, and s(k) depends on k (with fewer samples per correlation time the 20-day rolling std rises towards σ_m). So σ0 must be measured at the deployed k, or the feedback has a built-in bias of s(k_seed)/s(k_deploy). | The only option that removes the mismatch REVIEW A2 describes. Needs the raw `m` traces at consensus time. `figdata.pkl` does **not** keep them (its `runs` table has only per-run statistics, `s_k` and `ac1_k`), so `run_calibrations` must either keep `m` in memory until `consensus_row` runs or compute `s` at a few candidate k values per run. Memory: 13 rows × 16 runs × 10,000 floats ≈ 17 MB per seed. Changes us100 σ0 by a small amount; re-running make_figures would change fig6/fig7 within noise. Passes both tests. |

**Recommendation:** 2c. 2a is a fine first step.

**Status (2026-11-26): 2c implemented.** `model.eps_at_k` is factored out of `aggregate_by_T0` (same arithmetic). `make_figures.run_calibrations` keeps each run's trace as int16 M = N·m (lossless) under `"raw"`. `consensus_row` uses only passing seeds, takes k as their lower median, and re-measures s and ε at that k (`measure_at_k`). A seed with no raw traces counts only if its own k equals the deployed k. `main` drops `"raw"` before `figdata.pkl` is written. Both xfail markers removed; suite 100 passed, 32 xfailed. Check on Curie–Weiss N = 29 with 3 seeds: re-measuring at each seed's own k reproduces its table (s to 1e-16, ε exactly). The committed `results/` were **not** regenerated, so they still use the old rule.

### 3. A3: J_ii enters the local field; no symmetry check; `lattice(L)` wrong for L ≤ 2
**Tests:** `test_spin_known.py::test_diagonal_of_J_does_not_change_dynamics`, `::test_asymmetric_J_is_rejected`, `::test_lattice_small_L_has_four_bonds_per_site[1]`, `[2]`
**Points of error:** `model.py:556-558` (`_metropolis_pilot`), `model.py:909-911` (`_deploy_kernel`),
`compare_return_models.py:184-186` (`_ours_kernel`) and the other kernels; `compare_return_models.py:530-540` (`lattice`).
**Diagnosis:**
- The loop `for j in range(N): f += J[i, j]*s[j]` includes j = i, so ΔE = 2 s_i Σ_j J_ij s_j gets an extra
  2 J_ii s_i² = 2 J_ii. Observed: adding 0.3 on the diagonal changes the trajectory from sweep 1, and 90 % of recorded m values differ.
- No kernel or wrapper checks J = Jᵀ.
- `lattice(1)` sets J_00 = 1 (the site is its own neighbour). In `lattice(2)` each neighbour is reached
  twice through the periodic wrap, but the second assignment overwrites the first, so each row sums to 2, not 4.

**Category:** physics/model (diagonal, lattice) + input validation (asymmetry).

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 3a | In every kernel, skip j = i (or compute f then subtract `J[i,i]*s[i]`). | In H = −½ Σ_ij J_ij s_i s_j the diagonal term is −½ J_ii s_i² = −½ J_ii, a constant. Constants don't change Boltzmann weights, so they must not change ΔE. | **Bit-identical** on every committed run: `build_empirical_J` zeroes the diagonal, and adding 0.0 to a float leaves it unchanged. Fixes the test, which calls `_metropolis_pilot` directly (so a wrapper-only fix would not). |
| 3b | Zero the diagonal in the Python wrappers before calling the kernels. | Same physics. | Simpler, but **does not pass** the test, which calls the kernel. |
| 3c | Raise if `diag(J) != 0`. | Treats J_ii ≠ 0 as a caller mistake. | Also fails the test as written (the kernel is called directly). |
| 3d | In `simulate_deployed` / `_run_pilot` / `calibrate_parameters`: `if not np.allclose(J, J.T): raise ValueError`. | Metropolis samples exp(−H/T) only if a Hamiltonian exists, which needs J_ij = J_ji. An asymmetric J gives a kinetic (non-equilibrium) Ising model with no detailed balance and no Boltzmann distribution, so none of the calibration's equilibrium statistics mean what they claim. | O(N²) per call, negligible. Passes the test. Symmetrising silently ((J+Jᵀ)/2) would change the model without telling the caller, and fails the test. |
| 3e | `lattice(L)`: accumulate (`J[a,b] += 1; J[b,a] += 1`) and reject `L < 3` (or `L == 1`). | On an L = 2 torus each site really has two bonds to each of its 2 neighbours, so a coupling of 2 per pair reproduces z = 4. L = 1 has no distinct neighbour; it's not a lattice. | Accumulating fixes L = 2; L = 1 can't give "4 bonds, zero diagonal", so the L = 1 case can only be handled by raising, which is a **test conflict** (the test expects AssertionError). Either reject L = 1 and change that parametrisation, or accept L = 1 as an unfixable case. L ≥ 3 (all real uses) unchanged. |

**Status (2026-11-26): 3a implemented.** All five local-field loops skip j = i: `_metropolis_pilot` and `_deploy_kernel` (`model.py`), `_ours_kernel`, `_bornholdt_kernel` and `_krawiecki_kernel` (`compare_return_models.py`). xfail marker removed; suite 101 passed, 31 xfailed. With a zero diagonal, all 21 kernel outputs checked (3 networks × 7 kernel/mapping cases, fixed seeds) are bit-identical to the old code. 3d (symmetry check) and 3e (`lattice`) are still open. The legacy `glauber_energy` takes neighbours from `J[i] > 0`, so it would still count a positive J_ii; that's not covered by 3a.

### 4. A4: isolated stocks are kept silently
**Test:** `test_edge_cases.py::test_isolated_stocks_are_flagged`
**Point of error:** `model.py:528-538` (`build_empirical_J`): nothing checks for zero rows.
**Diagnosis:** after thresholding, a stock with no correlation above 0.3 has a zero row. Its local field is 0, so ΔE = 0
and Metropolis accepts every attempt (min(1, e⁰) = 1). It flips every time it is picked: pure noise in m.
**Category:** physics/model.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 4a | `warnings.warn(UserWarning)` naming the isolated stocks. | A decoupled spin is a free paramagnet at every T: it adds variance ±1/N to m but no correlation, which dilutes the collective signal the model is about. The caller should know. | No change to results (no isolated stocks at 0.3 on us100; 6 at 0.5 and 36 at 0.6 per `data/freeze_us100_2005_2024.txt`). Passes the test. |
| 4b | Drop isolated stocks and return the kept tickers. | Same. | Changes N and the order of stocks, so tickers, sectors and figures must follow. Larger change; fails the test unless it also warns. |
| 4c | Keep them, attached to the market mode with a weak coupling. | Real stocks are never fully uncorrelated with the market. | Changes the model by hand; not recommended. |

**Status (2026-11-26): 4a implemented.** `build_empirical_J` warns (`UserWarning`) with the count and names of stocks that have no coupling above the threshold. `freeze_data.network_table`, which builds J at high thresholds on purpose and already counts isolated stocks, suppresses it. xfail marker removed. No result changes (J is unchanged).

### 5. A5: `rolling_susceptibility` returns var(m), not a susceptibility
**Test:** `test_edge_cases.py::test_rolling_susceptibility_is_n_var_over_T`
**Point of error:** `model.py:290-300`.
**Diagnosis:** the comment says χ = (⟨m²⟩−⟨m⟩²)/T, the code drops the 1/T, and the per-spin susceptibility needs a factor N.
**Category:** physics/model (legacy code).

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 5a | Return `N * var(m_window) / self.T`. | Fluctuation–dissipation: χ = β(⟨M²⟩−⟨M⟩²)/N with M = N m, so χ = N var(m)/T. | Legacy only; no pipeline change. Passes the test. Under feedback (α > 0) T moves and detailed balance fails (REVIEW B3), so this is only an analogy there; document it. |
| 5b | Rename to `rolling_var_m` and add a separate `rolling_chi`. | var(m) is itself the standard early-warning indicator (critical slowing down), so keep it under an honest name. | Fails the test unless `rolling_susceptibility` also changes. Relevant for `early_warning`, which must reimplement rather than import it. |

**Status (2026-11-26): 5a implemented.** `rolling_susceptibility` returns N·var(m)/T over each window, using the current `self.T` (exact only at fixed T; comment says so). xfail marker removed.

### 6. A6: `calibrate_parameters` says it derives κ but doesn't
**Test:** `test_calibration.py::test_calibration_returns_kappa`
**Point of error:** docstring `model.py:833-839`; `target_vol` unused; `kurtosis_by_T0`, `m_std_by_T0` dead (`model.py:859-860`).
**Category:** pipeline logic / documentation. *(known in REPORT.md: κ not calibrated)*

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 6a | Return `kappa = target_vol / sigma_r`, with σ_r the std of m at the selected row (α = 0, sampled at k). | r = κ m, so matching daily vol at α = 0 fixes κ. | Scale only: `moments` standardises returns, so every scale-free result (kurtosis, ACFs, Hill) is unchanged. Caveat: with feedback σ_r changes with α, so κ matched at α = 0 doesn't give the target vol when deployed. Passes the test. |
| 6b | Remove `target_vol`, the dead dicts and the κ claim from the docstring. | Honest about what is calibrated. | **Test conflict**: the test asserts `"kappa" in res`. |

**Recommendation:** your decision. 6b matches what the project actually does; 6a matches the test.

**Status (2026-11-26): 6b implemented.** `target_vol`, the dead `kurtosis_by_T0`/`m_std_by_T0` dicts and an unused `N` are removed; the docstring now says T0, k and σ0 are calibrated and the return scale is not. `sigma_empirical` is still reported. The test is redefined as `test_calibration_does_not_claim_a_return_scale`: no `target_vol` parameter, no "derives/calibrated kappa" in the docstring, no `kappa` key, and T0, k, σ0 returned. README and REPORT notes updated.

---

## Severity 2: crashes on unusual input

### 7. A8: J with no edges fails inside `np.geomspace`
**Test:** `test_calibration.py::test_no_edges_gives_a_clear_error`
**Point of error:** `model.py:853-855`. λ_max(0) = 0 and `geomspace(0, 0, 13)` raises a ValueError whose message mentions neither edges nor λ, so `pytest.raises(match=...)` fails.
**Category:** input validation.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 7a | `if lam <= 0: raise ValueError("J has no positive coupling (lambda_max <= 0) ...")` before the grid. | Temperatures are quoted in units of λ, and with J = 0 there is no crossover to scan. Also, at J = 0 every ΔE is 0, so Metropolis accepts every flip at any T: the dynamics don't depend on T at all, ε = 0, and no row could pass `eps_negative`. | None for real data. Passes the test. |
| 7b | Fall back to an absolute T grid. | None: see above. | Runs a calibration that can't succeed. Not recommended. |

### 8. A9: `simulate_deployed(sigma0=None)` fails at `float(None)`
**Test:** `test_calibration.py::test_simulate_deployed_rejects_missing_calibration`
**Point of error:** `model.py:943` (`float(sigma0)`) raises TypeError.
**Category:** input validation.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 8a | At the top of `simulate_deployed`: raise `ValueError` unless σ0 is finite and > 0. | σ0 is the reference volatility in T = T0(σ/σ0)^−α; without it the feedback is undefined. | Passes the test. Clear message when calibration selected no row. |
| 8b | As 8a, but allow σ0 = None when α = 0. | With α = 0 the feedback term is (σ/σ0)⁰ = 1 and σ0 is unused. | Convenient for α = 0 checks; test passes (it uses α = 0.5). |
| 8c | Make `calibrate_parameters` raise when no row passes. | Fail at the source. | Breaks `make_figures`, which expects `None` per seed and picks the consensus row. Not recommended. |

### 9. A10: runs shorter than 100 samples give τ_int = 0 and z = ∞
**Test:** `test_edge_cases.py::test_short_pilot_run_gives_finite_or_nan_z`
**Point of error:** `model.py:614-625`. `max_lag = n//50 = 1`, `range(1, 1)` is empty, τ_int stays 0, and z divides by √0. Observed: n = 60 gives τ = 0, z = inf.
**Category:** estimator.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 9a | Initialise `tau_int = np.nan`; it stays NaN when the window loop never runs, so z = NaN. | Sokal's windowed estimator needs W ≥ 6τ and the run long enough (here n ≥ 50·W). A run too short to estimate τ has no τ, not τ = 0 (which would claim perfectly independent samples). | NaN z is already counted as "high" (`not (z <= 3)`) and the row fails. No change at n_pilot = 10,000. Passes the test. |
| 9b | Raise `ValueError` for n < 100. | Same. | **Test conflict** (pinned AssertionError). |
| 9c | Use a minimum window (e.g. `max_lag = max(n//50, 10)`). | Gives a number, but from a window that can't satisfy Sokal's criterion. | Not recommended. |

### 10. A11: τ_int < 0 for anti-correlated m, giving k ≤ 0
**Tests:** `test_calibration.py::test_tau_int_positive_for_alternating_m`, `::test_thinning_interval_at_least_one_for_alternating_m`
**Points of error:** `model.py:619-623` and `model.py:666`.
**Diagnosis:** for m alternating ±1 (N = 1, J = 0: the spin flips on every attempt), ρ(1) = −1, so at W = 1
τ = 0.5 − 1 = −0.5. The stopping rule W ≥ 6τ is trivially true for negative τ, so it "converges" at once.
Then k = ceil(3·(−0.5)) = −1; `m[::-1]` reverses the series, and k = 0 would raise. Observed: τ = −0.4999, k = −1.
**Category:** estimator.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 10a | Floor: `tau_int = max(tau_int, 0.5)`. | True τ_int = n·Var(m̄)/(2σ²) ≥ 0. Negative estimates are a truncation artefact. Flooring at 0.5 (iid) is conservative: it overstates the SE for anti-correlated chains. | k ≥ 2. Saved runs all have τ ≥ 0.89, so no committed number changes. Passes both tests. |
| 10b | Only accept convergence when τ > 0 (`if tau_int > 0 and W >= c*tau_int`). | Keeps Sokal's rule meaningful. For perfect alternation τ̂ oscillates −0.5, 0.5, … and converges at W = 4 with τ = 0.5. | Same impact as 10a here; more principled. |
| 10c | Geyer's initial positive sequence estimator (sum ρ in pairs while the pair sum is positive). | Standard for reversible MCMC chains; well-defined for anti-correlated chains. | Changes τ estimates slightly for every run, so re-calibration would differ within noise. Larger change. |
| 10d | Guard k: `k = max(1, ...)`. | k is a number of sweeps and must be ≥ 1. | Belt and braces with 10a/10b. |

### 11. A13: singular OLS when a valid neighbour has no finite s at this row's k
**Test:** `test_calibration.py::test_eps_with_undefined_neighbour_does_not_raise`
**Point of error:** `model.py:741-751`. Row 0 has k = 29; row 1's runs have 400 samples, so `m[::29]` has 14 points, fewer than the 20-day window, so s = NaN for all of row 1. Every (x, y) comes from row 0, x takes one value, and `inv(X.T @ X)` raises `LinAlgError: Singular matrix`.
**Category:** edge case (numerical).

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 11a | Before the fit, require at least 2 distinct x values and `len(y) > 2`; otherwise ε = NaN. | ε = d ln s/d ln T0 is a slope and needs points at ≥ 2 temperatures. | Row gets ε = NaN and fails `eps_defined`, which is what the test expects. No change to committed results (it would have crashed). |
| 11b | Build `use` from neighbours whose s is finite at this k, not just `valid_run`. | Same. | Also fixes it; can be combined with 11a. |
| 11c | Use `pinv` / lstsq residuals. | — | Hides the problem: returns a number for an undefined slope. Not recommended. |

### 12. A14: ε neighbours follow list order, not temperature
**Test:** `test_calibration.py::test_eps_neighbours_follow_temperature_not_list_order`
**Point of error:** `model.py:737` (`p-1, p, p+1` are table positions, sorted by `i_T0` at `model.py:722`).
**Diagnosis:** grid [1, 4, 2]: the row at T = 2 uses T = 4 and itself (observed `eps_rows = '1,2'`), not T = 1 and T = 4. Observed ε = −2.079 vs −1.386 expected.
**Category:** pipeline logic.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 12a | Sort rows by T0 for the neighbour search (e.g. `order = np.argsort(T0)` and take neighbours in that order). | A local slope needs the nearest temperatures. ln s(ln T) is curved near the crossover, so a secant between distant points is a different number. | Default grid is `geomspace`, already sorted, so nothing changes. Passes the test. |
| 12b | Sort `T0_search` inside `calibrate_parameters`. | Same. | Doesn't fix `aggregate_by_T0` called directly (as the test does). |
| 12c | Raise if the grid is unsorted. | — | **Test conflict.** |

### 13. A15: `hill`, `moments`, `block_bootstrap` on short series
**Tests:** `test_edge_cases.py::test_hill_on_two_points`, `::test_moments_on_short_series_give_nan_beyond_length`, `::test_block_bootstrap_shorter_than_block`
**Points of error:**
- `compare_return_models.py:406-407`: `k = max(int(frac·n), 2)` and then `x[k]`; with n = 2, x[2] is out of range (IndexError).
- `compare_return_models.py:395-400, 427, 433`: `_acf` pads to 2n, so lags ≥ n read the zero padding. Observed `AC|r| 25` on n = 20 is 0.0025 (FFT round-off around 0), not NaN.
- `compare_return_models.py:449`: `integers(0, n − block + 1)` with n = 30, block = 50 gives `ValueError: high <= 0`.

**Category:** edge case (numerical).

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 13a (hill) | Return NaN when `k >= len(x)` (or n < some minimum, e.g. 20). | The Hill estimator uses the top k order statistics and the (k+1)-th as threshold; with 2 points there is no tail. | Real series are thousands of days: no change. Passes. |
| 13b (moments) | In `_acf`, set lags ≥ n (or with fewer than, say, 10 pairs) to NaN. | The lag-L ACF uses n − L pairs; at L ≥ n there are none, so 0 is a made-up value that suggests "no clustering". | No change on real series. Passes. |
| 13c (bootstrap) | `block = min(block, n)`. | A moving-block bootstrap needs blocks no longer than the series. With block = n every resample is the whole series, so the spread is 0: valid output, meaningless spread. | Passes the test (length 5). Alternative: raise for n < block (**test conflict**), or pick block ∝ n^(1/3) (Politis–Romano), which changes bootstrap bands for every run. |

### 14. A16: tied breadth values leave decile bins empty
**Test:** `test_edge_cases.py::test_decile_diagnostic_with_tied_breadth`
**Point of error:** `garch_x_breadth.py:242-247`.
**Diagnosis:** m is a mean of N signs, so it takes at most N+1 values. With N = 10, m² takes 6 values; observed decile edges `[0, 0, 0, 0.04, 0.04, 0.04, 0.04, 0.16, 0.16, 0.36, 1]`. Repeated edges leave bins empty, giving NaN means.
**Category:** estimator / edge case.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 14a | `edges = np.unique(edges)` and fewer bins. | Bins can't split identical values. | Output has fewer than 10 rows; finite, passes. Plots must handle a variable row count. |
| 14b | Bin by rank with ties broken by order (`pd.qcut(pd.Series(x).rank(method="first"), n_bins)`). | Equal-count bins; the diagnostic asks how E[z²] varies with m², and equal-count bins keep the SE comparable. Days with the same m² may land in neighbouring bins, which then share an x mean. | Always 10 finite rows. With N = 100 real data, m² has ≤ 51 values and zero returns pile up at m ≈ 0; whether committed garch_x figures change was **not checked**. |
| 14c | Bin on the distinct values of m² when there are fewer than `n_bins`. | Exact conditioning on the lattice of possible breadths. | Clean for small N; unequal bin sizes. |

### 15. A17: numerical Hessian steps across a bound into the 1e10 penalty
**Test:** `test_edge_cases.py::test_robust_se_near_a_bound`
**Point of error:** `garch_x_breadth.py:132-157` with the penalty at `garch_x_breadth.py:110-116`.
**Diagnosis:** at a = 1e-6 the step h = 1e-4 makes a − h < 0, `nll` returns 1e10, and the finite differences are dominated by the penalty. Observed: SE(a) = 0.00000 at the bound vs 0.0142 at a = 0.03.
**Category:** estimator.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 15a | One-sided differences for any parameter whose ±h step violates a constraint. | Gives a finite curvature from the feasible side. | Passes the test. But see 15c: the number has no standard meaning at a bound. |
| 15b | Reparametrise (a = softplus(θ), ν = 2.05 + …) and fit/differentiate in θ; delta-method SEs. | Removes the bound from the optimiser and the Hessian. | Changes every fitted SE slightly (different finite-difference geometry); point estimates should not change. Larger change. |
| 15c | Detect a penalty hit and return NaN SE with a warning. | At a parameter on the boundary, MLE asymptotics are non-standard (Self & Liang 1987; Andrews 1999): the estimator isn't normal and a Hessian SE isn't valid. The LR test for a = 0 has a 50:50 mixture of χ²₀ and χ²₁. | Honest, but **test conflict**: the test requires finite SE > 1e-4. |

**Recommendation:** your decision. 15c is the statistically correct report; 15a/15b match the test.

### 16. A18: legacy `FinancialIsingModel` and `plot_*`
**Tests:** `test_edge_cases.py::test_unknown_network_type_raises_value_error`, `::test_zero_temperature_is_rejected`, `::test_legacy_temperature_is_bounded`, `::test_plot_with_one_alpha`
**Points of error:** `model.py:92-100` (no `else`, so `G` is unbound: UnboundLocalError); `model.py:36-48` (T0 = 0 accepted); `model.py:211-212` (no clip); `model.py:310-315` and `model.py:385` (`plt.subplots(1, 1)` returns one Axes, not an array: TypeError).
**Category:** legacy bug. None is used by the pipeline.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 16a | `else: raise ValueError(f"unknown network_type {...}")`. | — | Passes. |
| 16b | `if not T0 > 0: raise ValueError` in `__init__`. | At T = 0 Metropolis is greedy energy descent and exp(−ΔE/T) divides by zero; temperature must be positive. | Passes. |
| 16c | Clip T to [0.05, 20]·T0 in `update_temperature`, as `_deploy_kernel` does. | Matches the deployed model. As σ → 0 the flipped feedback sends T → ∞ (the system disorders without limit); the clip keeps it finite. | Passes. Makes legacy and compiled dynamics consistent. |
| 16d | `plt.subplots(..., squeeze=False)` and iterate `axes[0]`. | — | Passes. |
| 16e | Delete the legacy class and `plot_*`. | CLAUDE.md says they aren't used. | Removes 4 tests' targets plus A5 and A19; those tests would then need removing. Bigger decision. |

### 17. A19: `fetch_market_data` drops a ticker for one missing quote; duplicate tickers
**Tests:** `test_edge_cases.py::test_fetch_market_data_keeps_ticker_with_one_gap`, `::test_model_main_ticker_list_has_no_duplicates`
**Points of error:** `model.py:509` (`prices.notna().all()`); the `TICKERS` list in `__main__` has `WM` (lines 1045, 1091), `TWX` and `CMCSA` (lines 1074, 1107).
**Category:** data handling.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 17a | Keep tickers with, say, ≥ 95 % of quotes, then drop the dates where any kept ticker is missing (`dropna(how="any")` on rows). | Correlations need returns on the same days. Dropping a few common dates keeps every return synchronous; forward-filling would create a fake zero return plus a two-day return. | Passes. Only matters if `calibrate_real.py` is re-run, and that re-downloads anyway (Yahoo data are revised), so its results would change for two reasons. `freeze_data.py` already does this properly. |
| 17b | De-duplicate preserving order (`list(dict.fromkeys(TICKERS))`) or fix the list by hand. | — | Passes. Note `WM` in the financials block was presumably Washington Mutual, but Yahoo's `WM` today is Waste Management, so that entry fetches the wrong company regardless. |

### 18. A20: import side effects
**Tests:** `test_edge_cases.py::test_import_does_not_create_folders`, `::test_import_does_not_load_yfinance`
**Points of error:** `model.py:20-21` (`os.makedirs(FIGURES_DIR)` at import) and `model.py:15` (`import yfinance`).
**Category:** packaging.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 18a | Move `os.makedirs(FIGURES_DIR, exist_ok=True)` into the `plot_*` functions that save. | — | Every script already makes its own `--out` folder (`make_figures.py:988`, `compare_return_models.py:1080`, `garch_x_breadth.py:476`), so nothing else depends on it. CLAUDE.md's "model.py creates results/figures/" note and conftest's import-in-a-temp-dir workaround become unnecessary. Passes. |
| 18b | Lazy yfinance: a module-level `__getattr__` (PEP 562) that imports yfinance when `yf` is first accessed, and `fetch_market_data` uses it. | — | **Watch out:** `test_fetch_market_data_keeps_ticker_with_one_gap` does `monkeypatch.setattr(im.yf, "download", ...)`. A plain `import yfinance` inside the function would remove `im.yf` and break that test with AttributeError. The `__getattr__` proxy keeps `im.yf` working. Passes both. |
| 18c | Move yfinance to an optional extra in `pyproject.toml`. | REVIEW D4. | Combine with 18b. Needs `uv lock`. |

---

## Severity 3: reproducibility

### 19. A21: pilot seeds keyed by grid position
**Test:** `test_calibration.py::test_pilot_runs_do_not_depend_on_the_rest_of_the_grid`
**Point of error:** `model.py:866`: `default_rng([seed, i_T0, seed_id, start])`.
**Diagnosis:** inserting 0.9λ at the front shifts λ from i_T0 = 0 to 1, so its runs get a different stream.
**Category:** reproducibility.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 19a | Key by the temperature value: `int(np.float64(T0).view(np.uint64))` (exact) in place of `i_T0`. | A run at a given (J, T0, seed) should be one fixed sample whatever else is on the grid, so grids can be extended or refined without re-running old rows. | **Every pilot stream changes**, so re-running would not reproduce the committed calibrations bit-for-bit: T0, k, σ0 and ε would move within Monte Carlo error, and a row on the edge of a criterion could flip. REPORT.md's numbers would need regenerating, or the change noted. Passes the test. |
| 19b | Key by a rounded T0/λ (e.g. `round(T0/lam*1e6)`). | Same, and stable if J is rescaled. | Same impact. Rounding could merge two very close grid values into one stream. |

### 20. A22: `k_under_feedback.py` seeds with `int(100*G)`
**Test:** `test_edge_cases.py::test_k_under_feedback_gains_get_distinct_seeds`
**Point of error:** `scripts/k_under_feedback.py:51`.
**Diagnosis:** G = 0.501 and 0.509 both give 50, so they share a stream and their difference is not independent noise.
**Category:** reproducibility.

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 20a | Use the float's bits: `int(np.float64(G).view(np.uint64))`. | Distinct gains get distinct streams; the same gain gets the same stream across invocations. | Default gains (0, 0.5, 0.75, 1.0) get new streams, so printed numbers change within noise on re-run. Passes. |
| 20b | Use the gain's index in `--gains`. | — | Same flaw as A21 (depends on the list). |
| 20c | Common random numbers on purpose (same stream for all G), documented. | Reduces variance of differences between gains. | Opposite of what the test asks; **test conflict**. A valid design choice if you want it. |

### 21. B8: cluster activity a > 0.5 is accepted
**Test:** `test_spin_known.py::test_cluster_activity_above_half_is_rejected`
**Point of error:** `compare_return_models.py:210`: trade probability `2·act`, which exceeds 1 for act > 0.5 and saturates silently.
**Category:** input validation (model concept).

| Option | Fix | Backing | Impact |
|---|---|---|---|
| 21a | `if act < 0 or act > 0.5: raise ValueError("...")` at the top of `_ours_kernel` (numba supports `raise` with a constant message). | In Cont–Bouchaud each cluster buys with probability a, sells with a, and stays out with 1 − 2a, so a ≤ ½. | The test calls the kernel directly, so the check must be in the kernel, not a wrapper. Grid max is 0.3: no result changes. |
| 21b | Redefine the parameter as the trade probability p ∈ [0, 1]. | — | Changes the meaning of `a` in `compare.pkl` and figures; doesn't make the test pass by itself. |

---

## Configuration

### 22. D1: `requires-python = ">=3.9"`
**Test:** `test_edge_cases.py::test_requires_python_matches_the_code`
**Point of error:** `pyproject.toml:9`. Scripts use `zip(strict=True)` (3.10+); tests use `tomllib` (3.11+).
**Category:** packaging/config.

| Option | Fix | Impact |
|---|---|---|
| 22a | `">=3.12"` to match `.python-version`. | `uv lock` drops the 3.9-era forks (numpy 2.0.2, numba 0.60, scipy 1.13). Ruff's target version follows, so the `tomllib` import in `test_edge_cases.py` could move back to the top. Passes. |
| 22b | `">=3.11"` (tomllib). | Same, broader. Passes. |

### 23. D6: `testpaths = ["tests"]` doesn't exist
**Test:** `test_edge_cases.py::test_pytest_testpaths_exist`
**Point of error:** `pyproject.toml:35`.
**Category:** packaging/config.

| Option | Fix | Impact |
|---|---|---|
| 23a | `testpaths = ["stylized_facts/tests", "early_warning/tests"]`. | Bare `uv run pytest` already finds these tests today by recursing from the root, so the change is mostly documentation. When `early_warning/tests` gets its own `conftest.py`, two same-named `conftest`/helper modules in folders without `__init__.py` may clash under pytest's default import mode; plan for `--import-mode=importlib` or distinct helper names. Passes. |

---

## Suggested order

1. The ones that can change numbers: A2 (2c), A3 (3a, 3d), then A1, A11, A13, A14. Run the full suite and the Curie–Weiss checks after each.
2. The cheap validation fixes: A8, A9, A10, B8, A4, A15, A18, A19, D1, D6, A20.
3. The ones that change random streams, together, with a note in REPORT.md: A21, A22.
4. The decisions that are yours: A6 (6a vs 6b), A17 (15a/b vs 15c), A3 L = 1, A22 (20c), and whether to keep the legacy class (16e).

After each fix: remove the matching `xfail` marker (a strict XPASS is reported as a failure) and run
`uv run pytest stylized_facts/tests -q`.
