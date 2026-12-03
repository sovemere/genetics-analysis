# Code health review (before M15.1)

Working file and to-do list for scope 4 of the
[project review](handoff.md#project-review-before-m151): test-suite time, duplication and
dead code. Scoped on 2026-11-22 at `02603e3` and run before M15.1 at the owner's request,
since no saved part of M15.1 exists yet and session 1 starts with `--restart`, so a source
change now costs that run nothing. The rules are
[scope 1's](review_project_engine.md#rules-for-this-review), with one more: **a change to
`src/genetics` must leave every output unchanged.** Code health is not a reason to change
what a run says.

Timebox: about 10 hours. Splitting the four modules over 2,000 lines (`refs/postprocess.py`,
`engine/cards.py`, `web/views.py`, `run/bundle.py`) is out of scope: high risk before the
release-gate run, low return. Recorded for after M15.1.

Every input is synthetic, fabricated or public. No personal export and no saved real run was
opened.

## To-do

- [x] **1. Test-suite time.** Parallel workers, and the slowest tests.
- [x] **2. Duplication.** The file lock copied in `external/beagle.py` and
  `pgx/locking.py`; the computed-card assembly repeated across six modules; the polygenic
  declaration built twice.
- [x] **3. Dead code.** Eight members removed; the rest of vulture's list is in use.
- [x] **4. Reconcile.** Status lines, the M15.1 run sheet's new item 9, `ci-local`, push, and the CI run.

## 1. Test-suite time (closed 2026-11-22)

**Measured first.** The full suite took **17 min 10 s** on one core here (4,474 passed,
53 skipped, `--durations=60`), and CI's test step about 21 minutes a job. The 60 slowest
tests summed to about 6 minutes; the other 11 were 4,400 tests at a fraction of a second each.
So no single test was the problem, and the lever was running them at once.

**Fixed: the suite runs across worker processes.** `pytest-xdist` is a dev dependency, and
CI's test step is `pytest -q -n auto`, which `genetics ci-local` follows since it reads the
workflow. With every native tool enabled (the three `GENETICS_*_TEST_TOOLS` variables and
Java 17), the full suite passed **4,518 with 9 skips** in:

| Workers | Wall-clock |
|---|---|
| 1 (before) | 17 min 10 s (without native tools) |
| 4, as on a CI runner | 5 min 57 s |
| 16 (`auto`, this machine) | 2 min 54 s to 3 min 6 s, three runs |

No test failed or needed isolating in four parallel runs. *Corrected 2026-11-23:* one did, found
at M15.2 by `ci-local` on Python 3.13: a knowledge pack three tests substitute could stay in
the dashboard's process cache, and a later test on the same worker saw it. Parallel order
exposed it; an autouse fixture now clears those caches (see the
[M15.2 record](handoff.md#m152-record)). The suite already gave every test
its own temporary directory and `GENETICS_DATA_DIR`, and the session fixtures that redirect
run parts and checks are per worker, so there was nothing shared to collide on. **Decision:**
`-n auto` is not in `addopts`. A single test file would then start 16 workers, each
collecting the whole suite (about 12 s), which is slower than running it directly.

**Fixed: four slow tests**, measured on one core:

- **Search, 17 s and 14 s to 6 s each.** Every query tokenized and stemmed every card's
  text again, and that was nearly all of a search's time. `engine/search.py` caches a
  passage's words and stems by its text (`_passage`). It depends on the text alone, so a
  cached answer is the answer and every result is unchanged; the dashboard's search gets the
  same speed-up. This is the one source change, and it lands before M15.1's first session.
- **Carrier references, 3 × 11 s to 11 s.** Each test scanned the dbSNP index for its own
  rsIDs. One scan now reads every rsID the scope declares, and a test asking for one it does
  not declare fails rather than reading nothing. These run only where the references are
  fetched, so never on CI.
- **Repository content scan, 9.5 s to about 1 s.** It ran one `git show` per tracked file.
  It now reads every blob through one `git ls-tree` and one `git cat-file --batch`, still
  from `HEAD` rather than the working tree. Checked: for all 449 tracked files the bytes are
  identical to what `git show` returned.
- **PLINK timeout, 30 s to 3 s.** On Windows the stub is a `.cmd` launcher; killing it on
  timeout leaves its Python child holding the output pipes until the child's sleep ends, so
  the test always took the whole 30 s sleep. The stub now sleeps 3 s. Not a product defect:
  the real binary has no launcher between it and the kill, and M15.1 sets no timeout.

**Not changed: the parity tests**, about ten at 8–10 s each. Each re-renders every page
and runs the CLI about 126 times, because each proves that a changed value is caught. A
cache inside that checker could serve an unchanged answer to a test that changed one, so
the cost stays. Spread across workers, it no longer sets the suite's length.

**Also committed: `uv.lock`.** It predated the `jsonschema` and `types-jsonschema` dev
dependencies (M13.2), so every `uv run` in the checkout rewrote it. It now matches
`pyproject.toml`, including `pytest-xdist`. CI installs with `uv pip install -e ".[dev]"`
and does not read it.

## 2. Duplication (closed 2026-11-22)

**Measured first.** `pylint --enable=duplicate-code` (8 or more similar lines, imports,
docstrings and comments ignored) found 9 similar blocks in 63,000 lines of source, in five
clusters. That is little; three were worth removing, because in each a fix to one copy would
have missed the other.

**Fixed: one file lock.** Beagle's job lock and the PGx publication lock were the same
30 lines: a kernel lock on one byte, `msvcrt` on Windows and `flock` elsewhere, released by
the kernel when a process dies. Both now call `genetics/filelock.py`'s `exclusive_lock`,
each with its own refusal (`BeagleBusyError`, `ProcessError`) and message. The tests that
hold a lock in one process and expect refusal in another, and that kill a holder and expect
release, pass unchanged.

**Fixed: one constructor for computed cards.** Six modules built an `AssembledCard` for a
card whose result is a stage's computation rather than a matched genotype, each in 26
lines that differed only in the values: carrier scope, ClinVar coverage, long ROH, archaic
ranges, sex chromosomes and polygenic scores. They now call
`engine.evidence.computed_card`, which takes those values by name and builds the
`computation` record with the same six keys in the same order, since a bundle's digest
reads it. PGS is the one whose match reason differs from its summary, and passes
`match_reason`.

**Fixed: one polygenic declaration.** `genetics cards evidence` printed a polygenic card's
score, trait and decile outcomes from `engine/declaration.py`, and scoring built its result
from a copy of the same record in `pgs/cards.py`. Both now call
`engine.declaration.polygenic`, so what the card says it scores and what it scores cannot
drift apart.

**Not changed, with reasons:**

- **HLA and PGx cards** also build an `AssembledCard` by hand, but differ from the six in
  five fields (the card shown, confidence, citations, outcome name, risk context). Folding
  them in would give the helper as many options as the constructor.
- **The two vendor adapters'** shared lines are each one's closing call to
  `normalize_rows` and `ParseResult`. AGENTS.md §2 keeps adapters independent, and a base
  class to save twelve lines would couple them.
- **`engine/evidence.py`'s own four constructions** are the genotype-matching path, each
  with an observation, confidence and frequencies of its own.

**Output unchanged.** Every argument maps one to one onto the field it replaced (reviewed
line by line in the diff). The full native suite passed: 4,518 passed, 9 skipped. It
includes the parity tests, the saved-run round trips and the frozen historical bundles
that are re-read and re-assembled.

Then end to end: the synthetic export (`ancestry_v2_male.txt`) was run with `genetics run
--no-impute` once on this item's code and once on `efe0ae6` (a worktree, sharing the
installed tools and the public score-reference cache), and the two bundles compared field
by field. Both hold the same 31 files. Every card, ClinVar, ancestry, HLA and imputation
record is equal. What differs is the run id, its time, and digests that trace to **line
endings, not code**: this checkout's working copy holds `knowledge/pharmacogenomics/
guidelines.yaml` and `data/tools.yaml` with CRLF, the worktree holds them with LF, and the
two files are byte-identical once CRLF becomes LF. So the knowledge-pack digest differs,
and so does `tool_manifest_sha256` in each score file and the `score_sha256` and file
digests that cover it.

**Finding, for M15.1 (not a code change):** 60 tracked files in this checkout's working copy
have CRLF or mixed line endings (24 under `src/genetics`, one knowledge file, the tools
manifest, one file under `data/references`, the rest docs and tests). Git normalises them, so
`git status` is clean and commits are unaffected, but a run digests the working copy. A
run from this checkout therefore records knowledge, tool-manifest and (for `src/`) engine
digests that a fresh clone of the same commit would not reproduce. Rewriting those files
from the index (LF) before M15.1's first session would make the run's provenance match its
commit. Doing it between sessions would stop saved parts from being reused.

## 3. Dead code (closed 2026-11-22)

**Measured first.** `vulture` at 60% confidence listed 167 names. Most are not dead: Typer
commands, properties templates read, dataclass fields that are saved, and `_repr_fields`
names read by `getattr`. Each name left after that was searched for across source, tests,
scripts, templates and docs.

**Removed, eight members and their eight tests:**

| Member | Why it was dead |
|---|---|
| `refs.fetcher.cleanup_partials` | No caller. A download's `.part` is resumed or replaced by the fetcher itself |
| `refs.manifest.Source.needs_manual_step` | No caller; it only read `manual is not None` |
| `ingest.keys.lookup_rsids`, `add_current_rsid` | Tests only. The matcher resolves retired rsIDs itself through `MergeTable.resolve` (`engine/matcher.py`), so these were a second route nothing took |
| `ingest.keys.locus_keys`, `MergeTable.resolve_all` | Tests only; one line each over what callers use |
| `ingest.indels.excluded_count`, `matchable` | Tests only. `excluded_count`'s docstring said the coverage card showed it; that card counts excluded indels itself (`indel_excluded`), so the claim was stale |
| `ingest.schema.empty_frame` | Tests only |
| `privacy.scan_paths` | Tests only; a loop over `find_genotypes`, which the scanners call directly |

**Kept, with the regression they carried.** The no-call test in `test_indels.py` (a null
allele once made the indel mask drop every no-call from matching) and the whitelist test
now check `matchable_mask` directly, which is what the matcher uses, instead of the removed
wrappers.

**Kept, though vulture named them:** `MergeTable.from_pairs` and `IndelPolicy.with_whitelist`
(how tests build a merge table and AGENTS.md §4.2's explicit indel whitelist; the whitelist
has no entries yet, so only tests build one); `Manifest.needing_opt_in` (a committed-manifest
test reads it); `n_warnings`, `n_loci` and `n_variants` (named in `_repr_fields`);
`ReferencePCA.n_excluded` (a result's count, tested); `resolve_all_results` (PGx calls it);
the `modified` parameter of `_map_stats` (part of its cache key).

The full native suite passed: 4,510 passed and 9 skipped, the 8 fewer being the removed
functions' own tests.

## 5. Module splits (v1.1, closed 2026-12-03)

Completed after the `v1.0.0` tag (`3235628`), keeping every output and public API unchanged.
Each split uses flat sibling modules with acyclic imports and explicit re-exports on the
original module path:

- **`refs/postprocess.py`** (2,637 → 473 lines): extracted step registry, types, hashing and
  provenance to `refs/provenance.py` (621), restartable chunked Parquet and dbSNP/ClinVar
  transforms to `refs/tabular.py` (939), and PLINK 2 PCA/modern-panel builds to
  `refs/panels.py` (825). Updated the two `_sha256` monkeypatch targets in
  `tests/refs/test_postprocess.py` and `tests/refs/test_pca_subset.py` to `provenance`.
- **`engine/cards.py`** (2,149 → 824 lines): extracted evidence/template primitives and
  validation helpers to `engine/card_fields.py` (677), and variant matching, carrier,
  polygenic and HLA declarations to `engine/card_declarations.py` (758).
- **`web/views.py`** (2,055 → 637 lines): extracted card-detail view models and bundle-reading
  helpers to `web/card_views.py` (1,046) and grid sorting/filtering/grouping to `web/grid.py`
  (560), using absolute imports throughout for `parity.engine_functions()`. Updated
  `parity.view_classes()` to scan all four view modules (`views`, `card_views`, `grid`,
  `polygenic`) and the two `related_links`/`limit_links` monkeypatch targets in
  `tests/test_parity.py` to `grid`.
- **`run/bundle.py`** (2,044 → 734 lines): extracted format constants, payload types,
  serialization and provenance to `run/bundle_format.py` (872), and format-gated consistency
  validators and `StoredCard` deserialization to `run/bundle_validation.py` (634).

No module under `src/genetics` exceeds 2,000 lines (largest is `testing/parity.py` at 1,794).
All checks pass: `ruff check`, `ruff format --check`, strict `mypy` (285 source files),
`genetics cards lint --schema-only`, `pytest -m privacy` (346 passed), `pytest -q -n auto`
(4,499 passed, 55 skipped locally without native tools), `genetics fixtures --check`, and
`genetics ci-local`.
