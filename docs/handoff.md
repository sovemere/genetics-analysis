# Handoff: v1.1.0 release

Current state only. Earlier milestone entry contracts and acceptance records (M7 to M14,
plus the superseded M15.1 run sheet, network-block preparation notes, and M14.7 handover)
are kept verbatim in [handoff_history.md](handoff_history.md); the dated record of every
milestone is the [progress log](progress_log.md).

- **Phase 1 (`v1.0.0`)** is complete and tagged at `3235628` (2026-11-26), with
  `src/genetics` frozen byte-identical to `325116e` — the exact code
  [M15.1](#m151-record) proved end to end. **M15.5** (real-run calibration review) passed on
  2026-11-26 with zero calibration defects and zero engine changes; **M15.7** rewrote
  [README.md](../README.md) from M15.1's measurements and added the MIT
  [LICENSE](../LICENSE) file.
- **Post-v1 (`v1.1.0`)** is complete as of 2026-12-03 ([below](#after-m151)): all four
  follow-ups landed — the four-module code-health split (scope 4) plus engine items **F1**
  (saved-parts environment contract), **C4** (carrier effect calibration), and **B4**
  (gnomAD exome coverage gate) — followed by local fetch/indexing/lock of
  `gnomad_exomes_r2_1_coverage_grch37` (`f15c5a4`), a diff-driven review of B4/F1/C4
  (`1b7ba98`), and release housekeeping (`gnomad_exome_coverage.sqlite*` in `.gitignore`,
  package version `1.1.0`, docs refreshed). **No roadmap milestones remain open.**

<a id="after-m151"></a>

## v1.1.0 follow-ups (closed 2026-12-03)

- **Code health module splits (scope 4, `2eb757a`):** split all four modules over 2,000
  lines into cohesive, acyclic sibling modules while preserving public and tested re-exports
  ([review_code_health.md](review_code_health.md#5-module-splits-v11-closed-2026-12-03)):
  - `refs/postprocess.py` (2,637 → 473 lines) + `refs/provenance.py` (621),
    `refs/tabular.py` (939), `refs/panels.py` (825)
  - `engine/cards.py` (2,149 → 824 lines) + `engine/card_fields.py` (677),
    `engine/card_declarations.py` (758)
  - `web/views.py` (2,055 → 637 lines) + `web/card_views.py` (1,046), `web/grid.py` (560)
  - `run/bundle.py` (2,044 → 734 lines) + `run/bundle_format.py` (872),
    `run/bundle_validation.py` (634)
- **F1 (`f24a4fa`, tightened in `1b7ba98` — [review_project_engine.md](review_project_engine.md#f-save-read-and-resume-closed-2026-11-21)):**
  `run/parts.py` contract bumped to schema version 2, recording Python version, canonicalized
  PEP 503 installed package versions (active `sys.path` first-seen), and
  `GENETICS_BEAGLE_JAR`/`GENETICS_RSCRIPT`/`JAVA_HOME` override values (hashing the file, or
  `bin/java(.exe)` when `JAVA_HOME` points to a directory).
- **C4 (`6b7d3da`, tightened in `1b7ba98` — [review_m155_prerun.md](review_m155_prerun.md)):**
  `engine/confidence.py` adds `NEUTRAL_EFFECT_SCORE` (0.5) and `carrier_finding: bool` so
  carrier case-composition and carrier-prevalence `proportion` values do not penalize
  clinical-guideline CFTR or expert-curated PAH cards, while preserving penetrance
  (HFE C282Y), non-carrier proportions, §4.1 rare-call gating, and backward-compatible
  bundle validation.
- **B4 (`c88e09b`, locked in `f15c5a4`, tightened in `1b7ba98` — [review_project_engine.md](review_project_engine.md#b-confidence-closed-2026-11-21)):**
  `data/references/manifest.yaml` pins `gnomad_exomes_r2_1_coverage_grch37` (1.69 GB,
  publisher MD5 from GCS) with post-process step `build_gnomad_coverage_index`.
  `health/gnomad_coverage.py` collapses autosomal `over_20 >= 0.80` bases into a compact
  read-only SQLite interval index (`gnomad_exome_coverage.sqlite`, ignored in `.gitignore`
  even outside `data/references/`), wired into ClinVar (`POLICY_WITH_COVERAGE`),
  interpretation cards (`_covered_card_refs`), and PGx (`schema_version` 3) so an absent
  alternate SNV at a well-covered autosomal exome site enters `likely-artifact` while
  uncovered, sex-chromosome, and filtered sites stay `unknown`. Fetched, indexed
  (59,892,682 rows → 34,545,290 covered autosomal bases in 180,041 intervals, 3.15 MB), and
  recorded in `data/references/manifest.lock` on 2026-12-03.

<a id="m151-record"></a>

## Accepted M15.1: full offline run on the real export

Run on 2026-11-26 from `325116e` (`--hla-model-opt-in`, imputation on, `--restart` in session
1 only), under Windows Firewall option A (`scripts/windows/m151/`) with Google Antigravity
exempted. **Passed** (exit 0 in session 3; bundle written outside the checkout; all saved
parts removed).

**Antigravity block trial (2026-11-25, before session 1).** Applied with `-AutoRestoreHours
0.5`, verified with `netblock.ps1 check` (Python, a Python child, and Rscript all refused),
confirmed Antigravity kept working on the PC and through phone remote control, and restored
cleanly: 0 refusals of Antigravity programs, 982 refusals of background apps over ~1.5 min.

**Sessions and wall-clock (not uninterrupted).** Total across three sessions: **475.9 min
(7 h 55.9 min)**, exercising the resume path across all saved parts on the real export:

| Session | Local window | Wall-clock | Resumed from | How it ended | Peak tree / min free |
|---|---|---|---|---|---|
| 1 | 08:41 → 11:06 | 145.5 min | fresh (`--restart`) | stopped at `Reading imputed doses once` | 4.09 GB / 13.37 GB |
| 2 | 13:27 → 17:27 | 240.1 min | `imputation` | stopped on `time: 4 h` (partway through save checks) | 14.55 GB / 0.81 GB |
| 3 | 18:02 → 19:33 | 90.3 min | `imputation`, dose read, 21 PGS, PGx, HLA | exit 0; bundle saved, parts removed | 13.87 GB / 3.94 GB |

**Stage timings vs the run-sheet estimate** (unique stages once: **~372.4 min / 6 h 12 min**):

| Stage | Expected | Measured | Notes |
|---|---|---|---|
| Score references, ingest, ancestry, HIBAG check | 10–30 min | 9.1 min | 7.2 min score refs + ingest, 1.9 min ancestry + HIBAG metadata/strand |
| Imputation (23 regions / 46 Beagle jobs) | ~3.5 h | 136.4 min | All 46 Beagle jobs matched and were reused from the verified Beagle job cache; time was reference marker reads, job verification, and saving the part (a cold run without cached Beagle jobs would add ~1.5–2 h) |
| One read of the imputed doses | ~50 min | 31.9 min | Faster than the 2026-11-05 baseline |
| ClinVar coverage, ROH, archaic | ~12 min | 11.0 min | Repeated in session 3 (`11.9 min`), as expected since these are not saved as parts |
| Polygenic scores (21) | ~3 h | 121.6 min | ~5.8 min/score vs the ~8.5 min/score estimate; zero transient PLINK failures |
| PGx + HLA (HIBAG) | seconds + untimed | ~10 s | First timed real-export HLA run; `rscript.exe` peaked at 0.23 GB |
| Saving & deep checks | ~75 min | 62.2 min | Session 3 (`28.1 → 90.3 min`), writing the deep-check record and removing parts |

**Peak memory and disk sizes.** Process-tree peak across all three sessions: **14.55 GB**
(session 2, minute 199.3). Per-program peaks: `python.exe` `14.54 GB`, `plink2.exe`
`1.46 GB`, `java.exe` `0.38 GB` (low because Beagle jobs were reused), `rscript.exe`
`0.23 GB`. Lowest free memory seen: `0.81 GB` (session 2). Disk sizes after completion:
saved bundle **2.27 GB**, cache **11.2 GB** (`0` saved parts remaining), tools **0.23 GB**.

**Network block (option A).** Verified by `netblock.ps1 check` before every session, held
without lifting across all three (`block_lifted_at: null` in all three summaries), and
restored cleanly after each. **Zero** outbound connection attempts by the run's own processes
in all three sessions (session 3's CSV contained 2 `python.exe` refusals outside the run's
process tree). Caveats to keep on the record: (1) Windows' default Security event log wrapped
under high-volume background app traffic, so the exported refusal CSVs covered the final 15 s
of session 1 (24,565 events), the final 11 s of session 2 (24,585 events), and 86 of 90.3 min
of session 3 (22,711 events); (2) DNS lookups via Windows' DNS client and the Store `pwsh`
package remain outside the firewall block, as documented in the
[archived M15.1 run sheet and network-block notes](handoff_history.md#m151-network-block).
Every outbound connection by the run's processes was refused (none attempted).

<a id="m152-record"></a>

## Accepted M15.2: a structurally different synthetic export, end to end

Run on 2026-11-23 from `f3eb0a0` plus this record's fixes. **Passed**, after finding and
fixing two defects that would otherwise have reached M15.1.

**The export.** A female sample in the 23andMe-like layout (four columns, merged genotype,
letter chromosome codes, `--` no-calls), where every earlier full run was a male
AncestryDNA file. Rendered by the committed generator with no change to it:
`render_fixture(FixtureSpec(name="other_vendor_layout_female.txt", sex="female",
vendor="23andme"))` at the default seed (20260815) and 12,000 markers; written outside the
checkout and never committed. Run with `genetics run --input <it> --restart`, imputation on,
in a data directory of its own that shared only the installed tools and the public
score-reference cache.

**What held with no code change (the plug-and-play claim).** The vendor was sniffed as
`23andme_like`; QC inferred female (non-PAR X heterozygosity 35%, Y call rate 0) with no
warnings; every stage ran; all 119 cards were assembled, none dropped; the run saved, and
every agent read (`runs list --verify`, `runs qc`, `runs imputation`, `runs show`,
`runs clinvar`, `runs secondary`, `pgx calls`, `hla calls`, `runs card`) returned its
schema with exit 0; all twelve dashboard pages rendered and passed the accessibility audit.
No adapter, analysis module or card changed.

**Defect 1, fixed: one sparse chromosome ended the whole run.** Synthetic positions are
random, so chromosome 1 carried 12 typed positions across 249 Mb. That passes the "at least
two anchors" floor, but Beagle phases in windows of genetic distance and refused a window
holding a single position (`Window has only one position`), and on chromosome 6 a window
holding none (`... contains no reference markers`). The stage treated both as fatal. Now
`BeagleSparseTargetError` recognises both from the pinned build's own messages (as a heap
failure is recognised), and a refused region below 1 typed position per megabase is
recorded as `typed_calls_too_sparse`, runs no job and keeps its direct calls, while the
rest of the run goes on. A denser region that Beagle refuses still fails, since the second
message also asks whether reference and target agree: real arrays carry about 200 per
megabase, so this can only ever skip a region that is genuinely sparse. Successful jobs
take exactly the old path, and the policy string and static limitations are unchanged, so
every completed imputation cache and saved run stays valid. Of this run's 27 regions, 5
were imputed, 17 were recorded as too sparse and 5 had fewer than two anchors.

**Defect 2, fixed: `genetics run --restart` was "No such option".** The flag was declared on
`cli/run_cmd.run` but not on the command `cli/main.py` registers, so the M15.1 run sheet's
session-1 command would have failed at once, and nothing in the CLI could discard an
interrupted run's parts. The command now declares it, and a test requires the command to
declare every parameter the pipeline function takes.

**Defect 3, fixed, in the tests: a substituted knowledge pack outlived its test.** Found by
`genetics ci-local` before pushing this record, on Python 3.13 only:
`test_every_section_in_the_committed_pack_has_cards` saw zero cards in nine sections. The
dashboard reads and the reading guide cache the committed pack for the process, and three
tests in `tests/imputation/test_quality.py` replace `KnowledgePack.load` with a small test
pack. Whichever ran first on a worker filled the cache with it; in one process an earlier
test had always filled it with the real pack first, so it never showed until the suite ran
on parallel workers (code health item 1), which vary the order. Reproduced by running
`test_rare_imputed_snapshot_keeps_gate_native_evidence_and_scoped_ppv_in_both_views` just
before it. An autouse fixture in `tests/conftest.py` now clears the three caches after any
test that replaced the loader; with it the pair passes. No product code was involved.

**Not explained: one transient failure.** On the third attempt the reference distribution
for one polygenic score failed ("PLINK reference scoring failed; no reference distribution
accepted.") after three scores had succeeded. Resuming the same run, with identical inputs
and no source change, scored it and the remaining 17 without fault. The error is
categorical by design and PLINK's working files for that step are removed, so its cause
was not recovered; with 141 GB free it was not disk space. For M15.1 the consequence is
covered by the run sheet: a session that ends this way resumes with the same command, and
only the score in progress is repeated.

**Observed, not defects:**

- **Output sizes.** For this sample `runs show` printed 450 MB and `pgx calls` 389 MB of
  JSON, nearly all PGx guideline branches and candidate diplotypes: with so few typed calls
  every unresolved alternative is kept, as designed. A dense export resolves most of them.
- **`runs list --verify` always repeats the deep checks** (22 minutes here) whatever the
  saved record says; ordinary reads use the record and took seconds.

**Review of the fixes** (diff-driven, over every source and test change above):

- *Regression risk for M15.1:* none found. A successful Beagle job takes exactly the old
  path; a refusal in a region at or above the density bar raises, as every refusal did
  before. The fix can only turn an abort into a recorded region, and only for a region a
  real array is about 200 times too dense to be.
- *Resume and saved runs:* the imputation contract's policy string and the static
  limitations are untouched, so no completed imputation cache or saved snapshot stops
  matching. A refusal repeats deterministically, so a resumed stage records the same states
  and its metadata compares equal; a region whose phasing completed before its imputation
  was refused keeps a checkpointed phase job and is recorded the same way.
- *Readers of the new state:* the context validator holds it to resolved ploidy and at least
  two anchors with no job; the snapshot reader, the QC page and the agent schema treat
  region states generically. Older bundles never carry it.
- *Privacy:* neither new message repeats the position Beagle named; tests assert it for
  both stub wordings and the native refusal.
- *Tests:* each guard was neutered in turn and its test failed: the stage's catch (two
  stage tests), the validator branch, and the CLI flag (three CLI tests). Native tests hold
  both refusal wordings to the pinned Beagle build and run on both CI operating systems.
- *Left as is:* the density bar is a constant, not a model of Beagle's windows, on purpose;
  reproducing Beagle's windowing would be more fragile than the margin it protects.

**Timings** (this machine, not comparable with M15.1's): the failed first attempt ended
after 16 minutes; the third ran 2 h 45 min through imputation, ClinVar, ROH, archaic and
three scores; the resume took 1 h 32 min for the other 18 scores, PGx and the save.


<a id="project-review-before-m151"></a>

## Pre-v1 project review summary (all four scopes closed)

| Scope | State | Record |
|---|---|---|
| 1. Engine correctness and consistency | **Done** (pre-v1 2026-11-21; deferred F1 and B4 closed 2026-12-03 in `v1.1.0`). | [review_project_engine.md](review_project_engine.md) |
| 2. Release-gate audits (M15.3, M15.4, M15.6) | **Done** 2026-11-22 (three browser-only correction notices checked 2026-11-23; MIT `LICENSE` added at M15.7). | [review_release_audits.md](review_release_audits.md) |
| 3. Documentation | **Done** (handoff/roadmap trimmed 2026-11-23; README rewritten at M15.7 on 2026-11-26; superseded M15.1 prep archived 2026-12-03). | [handoff_history.md](handoff_history.md) |
| 4. Code health | **Done** (parallel suite, deduplication, and dead-code removal 2026-11-22; four-module split closed 2026-12-03 in `v1.1.0`). | [review_code_health.md](review_code_health.md) |

## Open policy questions & optional post-v1 items

No milestones are open. A few non-blocking items recorded in earlier reviews remain available
if the owner chooses to act on them:

- **Optional real-genome re-run:** the saved `v1.0.0` bundle predates **B4** (gnomAD exome
  coverage gating) and **C4** (neutral carrier `proportion` scoring). Re-running
  `genetics run` on a personal export produces a bundle using both; `genetics runs list
  --verify` refreshes deep-check records for existing bundles after engine changes.
- **Polygenic `same_cohort` replication policy (M15.5 C2):** decide whether UK Biobank
  hold-out validation (`replication: same_cohort`, affecting 15 LDpred2 polygenic cards)
  should stay uncapped or also cap at `moderate`
  ([review_m155_prerun.md](review_m155_prerun.md)).
- **Hosted-agent §1.3 reading (M13.6):** confirm the reading documented in
  [agent_usage.md](agent_usage.md) for hosted-agent review sessions.
- **Manual screen-reader check (M14.7):** automated markup/ARIA/contrast audits pass
  (`genetics.testing.accessibility.audit`), but no live NVDA/Narrator session has been run.
- **Deferred post-v1 features (not yet scoped):** static self-contained HTML export,
  additional vendor input adapters beyond AncestryDNA and 23andMe-like layouts, optional
  manifest sources not wired into shipped stages (`gwas_catalog`, `panukbb_manifest`,
  `finngen_r12`, gnomAD genomes, user-key OMIM enrichment), and further card-corpus expansion.
