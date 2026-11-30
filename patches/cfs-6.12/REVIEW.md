# CFS-6.12 review guide

Scope: the **66 project commits** in `main..cfs-6.12` before this guide: `main` was `988a756806ef0cabb1f430e713bac71b500739d3`, and the last commit was `e317711da775b34eef52a712d3527dd509c0f504`. This guide is one additional commit. The five tables below list each original commit once, in suggested reading order.

Read the final [commit inventory](COMMITS.md), [feature decisions](DECISIONS.md), [series](series), and [source pin](../../configs/kernel-source-6.12.env) first. Then use the kernel branch to read source diffs instead of diffs of patch files. The series has **53 patches for 49 upstream reversals**: 0001–0032 plus the original 17 reversals, with 0042 split four ways and 0045 split two ways.

## Kernel review branch

- Path: `/Users/kp/Documents/cis7000-project/.claude/worktrees/cfs-6.12/work/linux-cfs-6.12-review`
- Branch: `cfs-6.12-review`; head: `2731786b1af5a39d0a2c19a510e5a8a9445a3168`.
- Base: `v6.12` = `adc218676eef25575469234709c2d87185ca223a`.
- Final tree: `5f5e3012cfdc716a917fa5a64fde5531587c7081`, **identical** to validated authoring commit `250cc54ccab8605600e34ae13646980562c50a8e`.

All 53 patches were applied with `git am` in series order. Only message subjects and review cross-references were changed; every message starts with its patch number and retains its full upstream reversal SHA and conflict notes. `Project-commit:` links each kernel commit to its patch-file commit. The 0033–0049 redo also has upstream SHAs; its manual adaptations are listed below. This is a sparse local worktree sharing `work/linux.git`; its Git trees contain the full kernel.

```sh
cd "/Users/kp/Documents/cis7000-project/.claude/worktrees/cfs-6.12/work/linux-cfs-6.12-review"

# (a) Step through the scheduler changes, oldest first
git log -p --reverse v6.12..cfs-6.12-review -- kernel/sched

# (b) Total kernel diff against v6.12, including headers and documentation
git diff v6.12 cfs-6.12-review

# (c) Compare fair.c with the v6.5 reference
git diff 2dde18cd1d8fac735875f2e4987f11817cc0bc2c cfs-6.12-review -- kernel/sched/fair.c
```

Omit `-- kernel/sched` in (a) to include header and documentation hunks. Comparison (c) includes the intentionally retained 6.12 changes; it should not be empty.

## Reading order and sizes

“Lines” means additions + deletions, a rough reading-size measure, not net growth. “Project / kernel” separates patch-file/message/context churn from actual source changes. `—` means no review-driven correction is recorded, not that a patch was unreviewed. Carry notes identify requirements checked in later reversals rather than rejected patches.

The recorded review gates were Opus for 0001–0013, Opus batches for 0014–0017 and 0018–0032, Astra per patch for 0014–0048, and Opus for each 0042–0048 part. Opus also passed 0049 and the complete final series. These are historical reviews; preparing this guide did not start another review or runtime test.

### (a) Setup, inventory and decisions — 4 commits, 127 project lines

| Project commit | Read for | Lines | Review-driven change |
| --- | --- | ---: | --- |
| `1351134` | `COMMITS.md`: 32 newer reversals and retained changes | 98 | — |
| `0def2ba` | `DECISIONS.md`: five feature decisions | 12 | — |
| `39c8c1b` | `configs/kernel-source-6.12.env`: exact base pin | 3 | — |
| `0829a3d` | Explicit reversal order in `COMMITS.md` | 14 | — |

The `series` file starts in 0001 and is extended in each patch commit below; there is no separate series-only commit.

### (b) Newer upstream reversals, 0001–0032 — 32 commits, 2,921 project / 1,067 kernel lines

| Patch | Project commit | Read for | Project / kernel lines | Review-driven change |
| --- | --- | --- | ---: | --- |
| [0001](0001-revert-delayed-dequeue-race-fix.patch) | `c29220d` | The delayed-dequeue wake-up race fix | 116 / 55 | — |
| [0002](0002-revert-fair-class-switch-delayed-cleanup.patch) | `c459f83` | Partly revert the switched_from_fair() delayed-dequeue fix | 44 / 16 | — |
| [0003](0003-revert-wakeup-preempt-nr-running.patch) | `c66121b` | The PREEMPT_SHORT nr_running fix | 27 / 2 | — |
| [0004](0004-revert-delayed-dequeue-bandwidth-fix.patch) | `c3428b3` | The delayed-dequeue bandwidth fix | 35 / 9 | — |
| [0005](0005-revert-runnable-tasks-layout.patch) | `f7c15db` | The EEVDF runnable-tasks layout in debugfs | 78 / 31 | — |
| [0006](0006-revert-delayed-dequeue-util-est-fix.patch) | `d137080` | The delayed-dequeue util_est fix | 55 / 16 | — |
| [0007](0007-revert-delayed-dequeue-class-change.patch) | `dab9def` | The delayed-dequeue class-change fix | 66 / 25 | — |
| [0008](0008-revert-min-slice-propagation.patch) | `43d1fb3` | Min_slice propagation | 169 / 58 | — |
| [0009](0009-revert-custom-fair-slice.patch) | `43c98e8` | The sched_runtime custom slice for fair tasks | 168 / 43 | — |
| [0010](0010-revert-preempt-short.patch) | `56c0646` | PREEMPT_SHORT | 150 / 69 | — |
| [0011](0011-revert-relative-deadline.patch) | `99d64d0` | The relative deadline kept across migrations | 116 / 33 | — |
| [0012](0012-revert-delayed-dequeue-pelt.patch) | `db25006` | The delayed-dequeue PELT fix | 59 / 8 | — |
| [0013](0013-revert-delay-zero.patch) | `26d66b0` | DELAY_ZERO | 96 / 27 | — |
| [0014](0014-revert-delayed-dequeue.patch) | `12971af` | Fair-class delayed dequeue | 224 / 92 | Opus 0004/0006 carry: remove delayed bandwidth/util-est remnants; batch review passed. |
| [0015](0015-revert-enqueue-delayed.patch) | `20f8802` | ENQUEUE_DELAYED | 76 / 27 | Opus 0006/0014 carry: remove delayed enqueue paths; retain the generic flag. |
| [0016](0016-revert-pick-next-delayed.patch) | `6f0593c` | The delayed-dequeue pick preparation | 71 / 23 | — |
| [0017](0017-revert-delayed-dequeue-exit-cleanup.patch) | `1a90394` | The delayed-dequeue exit/cleanup preparation | 114 / 57 | Opus 0007/0013 carry: finish cleanup with DELAY_ZERO already removed. |
| [0018](0018-revert-pick-task-fair-curr.patch) | `d35a733` | Curr handling in pick_task_fair() | 40 / 10 | — |
| [0019](0019-revert-remove-min-vruntime-copy.patch) | `8ca4e44` | Min_vruntime_copy | 54 / 9 | — |
| [0020](0020-revert-eevdf-feature-comments.patch) | `d64f457` | The EEVDF feature comments | 34 / 7 | — |
| [0021](0021-restore-cfs-rq-debug-counters.patch) | `9b2f3ff` | Cfs_rq nr_spread_over and exec_clock | 73 / 10 | Opus noted retained accounting leaves `exec_clock` at zero; documented, no correction. |
| [0022](0022-revert-new-task-enqueue-placement.patch) | `a9a8225` | Place new tasks at fork again | 57 / 17 | — |
| [0023](0023-revert-reweight-vlag-bounds.patch) | `fc5ff99` | The reweight_eevdf() vlag bound | 56 / 18 | — |
| [0024](0024-revert-reweight-entity-avruntime.patch) | `f877d8e` | The reweight_entity() non-curr fix | 63 / 11 | — |
| [0025](0025-revert-always-update-v-on-reweight.patch) | `4bc60ee` | Always updating V on reweight | 32 / 5 | — |
| [0026](0026-revert-remove-next-buddy-marked.patch) | `a76e19c` | Next_buddy_marked in check_preempt_wakeup_fair() | 35 / 2 | — |
| [0027](0027-revert-reweight-min-vruntime-update.patch) | `56c8e2d` | The reweight_entity() min_vruntime update | 48 / 20 | — |
| [0028](0028-revert-eevdf-selection-fastpath.patch) | `a3ba75c` | The EEVDF O(1) selection fastpath | 70 / 14 | — |
| [0029](0029-revert-eevdf-deadline-tree-order.patch) | `e702053` | Order the fair rbtree by vruntime again | 369 / 182 | — |
| [0030](0030-revert-eevdf-reweight-adjustment.patch) | `566c045` | The EEVDF reweight vruntime adjustment | 212 / 151 | Astra restored average-accounting pairs; Opus required lag/deadline/heap hunks to stay for later reversals. See (e). |
| [0031](0031-revert-pick-next-entity-curr-argument.patch) | `4198634` | Pass curr to pick_next_entity() again | 40 / 4 | Re-exported after Opus 0030 correction; no independent policy change. |
| [0032](0032-restore-sched-child-runs-first.patch) | `871dcdf` | The sched_child_runs_first sysctl | 74 / 16 | Re-exported after Opus 0030 correction; no independent policy change. |

### (c) Redo of the 6.6 series, 0033–0049 — 21 commits, 3,223 project / 1,580 kernel lines

**0042a–0048 are the core.** Read their split parts consecutively; their intermediate states are not standalone restoration candidates.

| Patch | Project commit | Read for | Project / kernel lines | Review-driven change |
| --- | --- | --- | ---: | --- |
| [0033](0033-eevdf-heap-followup.patch) | `e5419b8` | The EEVDF heap follow-up fix | 28 / 3 | The Opus 0030 correction restores this reversal’s separate scope. |
| [0034](0034-revert-eevdf-picker-fix.patch) | `38ba67a` | The EEVDF picker fix | 133 / 72 | — |
| [0035](0035-eevdf-heap-update.patch) | `e49a214` | The min_deadline heap integrity fix | 27 / 1 | — |
| [0036](0036-eevdf-average-rounding.patch) | `473cdf4` | The avg_vruntime() rounding | 44 / 10 | — |
| [0037](0037-eevdf-slice-update.patch) | `ab36f74` | The slice update on placement | 35 / 6 | — |
| [0038](0038-lag-helper-linkage.patch) | `fbf9dec` | The static lag helper | 42 / 3 | Astra verified the extra prototype required by 6.12; removed with the helper in 0046. |
| [0039](0039-eevdf-run-to-parity.patch) | `51f5ebe` | The run-to-parity preemption rule | 57 / 13 | — |
| [0040](0040-cfs-placement-argument.patch) | `46273c8` | The initial-placement argument | 78 / 11 | — |
| [0041](0041-cfs-granularity-name.patch) | `7fd6721` | The CFS granularity tunable name | 111 / 20 | — |
| [0042a](0042a-cfs-tunables.patch) **CORE** | `ea0ffcc` | CFS tunables | 147 / 49 | — |
| [0042b](0042b-restore-period-slice-tick.patch) **CORE** | `0d66988` | CFS period, slice and tick policy | 316 / 188 | Opus 0042a carry: scaling/count, spread, idle helper and hrtick hunks included. |
| [0042c](0042c-cfs-selection-buddies.patch) **CORE** | `03df324` | CFS selection and buddy policy | 335 / 201 | Opus 0042a carry: LAST_BUDDY and cache-hot check included. |
| [0042d](0042d-cfs-wakeup-preemption.patch) **CORE** | `4ff069a` | CFS wakeup preemption | 112 / 51 | Opus cumulative audit passed: no inverse hunks omitted across a–d. |
| [0043](0043-cfs-migration-placement.patch) **CORE** | `7545c2b` | CFS migration and fork placement | 260 / 145 | Opus 0019/0022 carry: migration reader and fork normalization completed. |
| [0044](0044-cfs-sleeper-placement.patch) **CORE** | `848eb5f` | CFS sleeper placement | 113 / 67 | — |
| [0045a](0045a-restore-cfs-selection-budgets.patch) **CORE** | `07b40bd` | CFS selection and runtime budgets | 344 / 197 | Opus required exact clean-inverse text and direct wakeup `update_curr` call; fixed before project commit. |
| [0045b](0045b-remove-deadline-state.patch) **CORE** | `cfd9944` | Remove EEVDF deadline state and tree bookkeeping | 354 / 159 | Opus carry: helper order, min-vruntime traversal, debug format and declaration guard; full a+b inverse passed. |
| [0046](0046-remove-eevdf-lag.patch) **CORE** | `6dd3e0b` | Remove EEVDF lag placement | 302 / 181 | Astra found the placement-base change belonged to 0047; removed from this draft, then Opus passed. |
| [0047](0047-cfs-initial-debit.patch) **CORE** | `76206ef` | CFS initial debit and placement base | 72 / 27 | Opus confirmed placement-base/START_DEBIT ownership after the 0046 correction. |
| [0048](0048-remove-eevdf-average.patch) **CORE** | `c619ac9` | Remove EEVDF average-vruntime bookkeeping | 285 / 174 | Astra/Opus confirmed removal of the 0030 average-accounting carry. |
| [0049](0049-cfs-setting-documentation.patch) | `e317711` | The documented CFS granularity setting | 28 / 2 | — |

### (d) Scripts and tooling — 6 commits, 586 project lines

| Project commit | Read for | Lines | Review-driven change |
| --- | --- | ---: | --- |
| `ecabea9` | Scheduler compile helper and build container | 79 | — |
| `527a80f` | Compare each kernel commit with an actual upstream revert | 35 | — |
| `4ea92ca` | QEMU debug boot/workload check and guest image | 162 | Local stock-boot trials refined guest setup and warning matching; no separate reviewer finding recorded. |
| `cbdc794` | 6.12 prepare/apply/build/install selection | 163 | Astra rejected silent fallback to current config/module inputs; require and hash-check saved seed and lsmod. |
| `3eb0de4` | Explicit kernel series in experiment plans, workers and verification | 135 | Astra review passed; no requested change. |
| `dca7e10` | QEMU serial CRLF normalization and mandatory CFS tunables | 12 | Coordinator found missing-tunable checks were ineffective; parser fix, not an Opus/Astra rejection. |

### (e) Follow-up records and rewritten history — 3 commits, 43 project lines

| Project commit | Read for | Lines | Review-driven change |
| --- | --- | ---: | --- |
| `5725e52` | Correct 0001 scope in `COMMITS.md` | 2 | Records its sched.h change as well as fair.c; no separate reviewer attribution recorded. |
| `faf7b04` | Replace stale pending labels for sched_ext and fair server | 4 | Synchronizes inventory with existing decisions; no policy change. |
| `d1d412a` | Record retained interfaces, comments and merge resolutions | 37 | Second audit of 282 non-merge diffs and 36 path-selected merges; no additional reversal. |

The following are preserved historical versions, **outside the 66 current commits**:

| History | Old → current project commits | Size and review reason |
| --- | --- | --- |
| 0030 redo | `6cd5cad` → `566c045` | Patch-file correction: +36/−27 lines. Astra first retained average add/sub accounting; Opus then rejected prematurely removing lag/deadline scaling and the heap guard. |
| Rebuilt 0031 | `aac9ffa` → `4198634` | 40-line project commit re-exported on corrected 0030; same intended kernel change. |
| Rebuilt 0032 | `4cae33d` → `871dcdf` | 74-line project commit re-exported on corrected 0030; same intended kernel change. |
| Attribution-only rewrite | `cfs-6.12-before-strip` at `15862ac` → `e702053` | 18 commit messages after `db25006` changed at the user’s request; **zero file changes**. Both tips have tree `ccac40ddec0a40997139aa9e44faeb6c0cad925f`. |

`cfs-6.12-before-0030-redo` preserves the old tip `4cae33d0cde8feded42dd79f1c38ea6a4d2f7500`, branching after 0029 (`e702053`). Review both histories from the **project worktree**, not the kernel worktree:

```sh
cd "/Users/kp/Documents/cis7000-project/.claude/worktrees/cfs-6.12"
git range-diff e702053..cfs-6.12-before-0030-redo e702053..871dcdf
git range-diff db25006..cfs-6.12-before-strip db25006..e702053
git diff cfs-6.12-before-strip e702053
```

The last diff is empty. Separately, 0045a and 0046 were corrected in unlanded Linux drafts before their project commits; they are not later “fix review” commits. Their final patch messages and the table above record the correction. Existing histories and patch metadata were left intact for this review.

## Places to review beyond a plain revert

Patch numbers below link to the committed messages that record the hand resolutions. Preserving later, non-EEVDF code is also why a clean inverse need not produce a v6.5-identical file.

- **Partial delayed-dequeue reversal:** [0002](0002-revert-fair-class-switch-delayed-cleanup.patch) keeps `__setscheduler_class` and generic class-change/sched_ext hooks; its header lists the restored-HEAD files. [DECISIONS.md](DECISIONS.md) records the inert-hook policy.
- **Delayed-dequeue conflicts:** [0013](0013-revert-delay-zero.patch) removes the now-unused local and already-restored DELAY_ZERO cleanup; [0014](0014-revert-delayed-dequeue.patch) keeps the newer set-next helper/guard, scopes its variable for UP, removes the carried warning, and leaves the DL NULL-pick warning absent; [0015](0015-revert-enqueue-delayed.patch) keeps the generic flag and adapts the already-simplified helper; [0017](0017-revert-delayed-dequeue-exit-cleanup.patch) accounts for the DELAY_ZERO lines already gone.
- **Unified picking and comment context:** [0018](0018-revert-pick-task-fair-curr.patch) preserves the newer `pick_task_fair` comment; [0031](0031-revert-pick-next-entity-curr-argument.patch) restores `curr` at the one shared call without resurrecting obsolete loops. Their headers and [COMMITS.md](COMMITS.md#kept-although-related) record the retained picking/dequeue refactors.
- **Comment/declaration conflicts:** [0030](0030-revert-eevdf-reweight-adjustment.patch) (reweight comment headings), [0036](0036-eevdf-average-rounding.patch) (ceil/ceiling), [0040](0040-cfs-placement-argument.patch) (adjacent enqueue flags), and [0048](0048-remove-eevdf-average.patch) (spelling and neighboring RT/interface/sched_ext declarations). The corrected 0030 boundary is also recorded in (e).
- **Temporary build adaptation:** [0038](0038-lag-helper-linkage.patch) adds the lag-helper prototype for 6.12 missing-prototype checks; [0046](0046-remove-eevdf-lag.patch) removes that same declaration with the helper. These are the documented deviations from their clean inverses.
- **Split selection reversal:** [0042a](0042a-cfs-tunables.patch)–[0042d](0042d-cfs-wakeup-preemption.patch) together reverse `5e963f2bd465`; the wakeup conflict retains the 6.12 normal-policy and matching-entity/idle-hierarchy guards. Headers record the split and cumulative inverse check. Local working audit: [work/0042-AUDIT.md](../../work/0042-AUDIT.md).
- **Split deadline reversal:** [0045a](0045a-restore-cfs-selection-budgets.patch)–[0045b](0045b-remove-deadline-state.patch) together reverse `147f3efaa241`; hand resolutions preserve the wakeup guards and temporary lag prototype while removing comment-modified lag/placement blocks. Other inverse text is unchanged. Local working audit: [work/0045-AUDIT.md](../../work/0045-AUDIT.md).
- **Retained runtime accounting:** [0021](0021-restore-cfs-rq-debug-counters.patch) explicitly records that restored `exec_clock` stays zero. Shared accounting (`5d69eca542e`, `c708a4dc5ab`, `5fe6ec8f6ab`), the reweight class hook, picking/dequeue restructuring, SCHED_IDLE hierarchy fix and set-next refactor remain listed in [COMMITS.md](COMMITS.md#kept-although-related).
- **Retained generic interfaces:** normal_policy, wake-hook renames, wake-flags pointer, header/syscalls relocation and yield_to cleanup are listed with their upstream SHAs in [COMMITS.md](COMMITS.md#related-comments-and-interfaces-retained).
- **Merge resolutions kept:** `d7b01aef9db` (sched_ext/pick-put-set/DL integration), `0df340ceae2` (normal-policy guard and SCX/DL integration), and `7b9f6c864a3` (reweight hook/load argument), with rationale in [COMMITS.md](COMMITS.md#merge-resolutions-retained).
- **Feature decisions:** [DECISIONS.md](DECISIONS.md) records removal of custom fair slices and PREEMPT_SHORT, removal of fair delayed dequeue with generic hooks neutralized, and retention of sched_ext and the fair deadline server. The kept 6.12 features explain remaining differences from v6.5.
- **Final-review notes left for the reader:** the kept dequeue interface still has a stale “−1 — dequeue delayed” comment and inert negative-return check; later CFS documentation still mentions `base_slice_ns`, and `sched-eevdf.rst` remains. The ext.c-only `69d5e722be` inert-hook fix falls outside the five-file inventory. The final Opus review identified these documentation/interface leftovers, plus differing author emails in 0042b, 0042d, 0043, 0044, 0045a, 0045b and 0048; this guide records them without rewriting those patches.
