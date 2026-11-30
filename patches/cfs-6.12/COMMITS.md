# v6.6..v6.12 commits that build on EEVDF

Base: upstream `v6.12`, commit `adc218676eef25575469234709c2d87185ca223a`.
Reference: `v6.5`, commit `2dde18cd1d8fac735875f2e4987f11817cc0bc2c`.

Scope: the 282 non-merge commits and 36 path-selected merges in
`v6.6..v6.12` that touch
`kernel/sched/{fair.c,features.h,sched.h,debug.c,core.c}`. A commit is listed
when its subject, message or `Fixes:` tag ties it to EEVDF, lag, deadlines,
slices or delayed dequeue, or when it removes CFS-only state. Everything else
(load balancing, NUMA, PELT, uclamp, renames, sched_ext, dl_server) is kept
and only adapted where the reversals conflict with it.

The tables group commits by topic. Reversal order is upstream history,
newest first (`git rev-list --topo-order v6.6..v6.12`), then the 17 commits in
`patches/cfs-6.6/series`:

1. `b55945c500c` 2. `98442f0ccd8` 3. `d4ac164bde7` 4. `9b5ce1a37e9`
5. `2cab4bd024d` 6. `729288bc685` 7. `75b6499024a` 8. `aef6987d895`
9. `857b158dc5e` 10. `85e511df3ce` 11. `82e9d0456e0` 12. `fc1892becd5`
13. `54a58a78779` 14. `152e11f6df2` 15. `781773e3b68` 16. `f12e148892e`
17. `2e0199df252` 18. `c97f54fe6d0` 19. `949090eaf0a` 20. `f25b7b32b0d`
21. `2c2d9624697` 22. `c40dd90ac04` 23. `1560d1f6eb6` 24. `afae8002b4f`
25. `11b1b8bc2b9` 26. `fbb66ce0b1d` 27. `5068d84054b` 28. `ee4373dc902`
29. `2227a957e1d` 30. `eab03c23c2a` 31. `4c456c9ad33` 32. `17e7170645e`

## To reverse (32)

### Delayed dequeue, fair-class side (11)

| Commit | Subject |
| --- | --- |
| `b55945c500c` | Fix pick_next_task_fair() vs try_to_wake_up() race |
| `98442f0ccd8` | Fix delayed_dequeue vs switched_from_fair() |
| `9b5ce1a37e9` | Fix sched_delayed vs cfs_bandwidth |
| `729288bc685` | Fix util_est accounting for DELAY_DEQUEUE |
| `75b6499024a` | Properly deactivate sched_delayed task upon class change |
| `fc1892becd5` | Fixup PELT vs DELAYED_DEQUEUE |
| `54a58a78779` | Implement DELAY_ZERO |
| `152e11f6df2` | Implement delayed dequeue |
| `781773e3b68` | Implement ENQUEUE_DELAYED |
| `f12e148892e` | Prepare pick_next_task() for delayed dequeue |
| `2e0199df252` | Prepare exit/cleanup paths for delayed_dequeue |

### Slices and short-slice preemption (5)

| Commit | Subject |
| --- | --- |
| `d4ac164bde7` | Fix wakeup-preempt by checking cfs_rq->nr_running |
| `aef6987d895` | Propagate min_slice up the cgroup hierarchy |
| `857b158dc5e` | Use sched_attr::sched_runtime to set request/slice suggestion |
| `85e511df3ce` | Allow shorter slices to wakeup-preempt (PREEMPT_SHORT) |
| `82e9d0456e0` | Avoid re-setting virtual deadline on 'migrations' |

### Cleanups that drop CFS state (7)

| Commit | Subject |
| --- | --- |
| `949090eaf0a` | Remove min_vruntime_copy |
| `f25b7b32b0d` | Add feature comments |
| `c97f54fe6d0` | Cleanup pick_task_fair()'s curr |
| `2cab4bd024d` | Fix the runnable tasks output (EEVDF columns) |
| `2c2d9624697` | Remove cfs_rq::nr_spread_over and cfs_rq::exec_clock |
| `fbb66ce0b1d` | Remove unused 'next_buddy_marked' in check_preempt_wakeup_fair() |
| `4c456c9ad33` | Remove unused 'curr' argument from pick_next_entity() |

### New-task placement (2)

| Commit | Subject |
| --- | --- |
| `c40dd90ac04` | Initialize the vruntime of a new task when it is first enqueued |
| `17e7170645e` | Remove the sched_child_runs_first sysctl |

### Reweight under EEVDF (5)

| Commit | Subject |
| --- | --- |
| `1560d1f6eb6` | Prevent vlag from going out of bounds in reweight_eevdf() |
| `afae8002b4f` | Fix miscalculation in reweight_entity() when se is not curr |
| `11b1b8bc2b9` | Always update V if se->on_rq when reweighting |
| `5068d84054b` | Update min_vruntime for reweight_entity() correctly |
| `eab03c23c2a` | Fix vruntime adjustment on reweight |

### Deadline-ordered tree (2)

| Commit | Subject |
| --- | --- |
| `ee4373dc902` | O(1) fastpath for task selection |
| `2227a957e1d` | Sort the rbtree by virtual deadline |

## Kept although related

| Commit(s) | Reason |
| --- | --- |
| `abc158c82ae`, `e1459a50ba3`, `dfa0a574cbc`, `e8901061ca0`, `863ccdbb918`, `c662e2b1e8c`, `cd9626e9ebc`, `f5aaff7bfa1`, `c6508124193` | Class-agnostic delayed-dequeue hooks in core, uclamp, PSI and external `p->on_rq` users. Inert once fair never sets `sched_delayed`. |
| `fab4a808ba9`, `3b3dd89b8bb`, `8e2e13ac612`, `e28b5f8bda0` | Restructure fair.c picking and dequeue without changing policy. |
| `faa42d29419` | SCHED_IDLE cgroup-hierarchy fix; independent of EEVDF. |
| `d3296052870`, `e83edbf88f1` | `reweight_task()` class hook; independent of EEVDF. |
| `5d69eca542e`, `c708a4dc5ab`, `5fe6ec8f6ab` | Shared runtime accounting across classes. |
| dl_server series (`63ba8422f87`, `557a6bfc662`, `a110a81c52a`, `d741f297bce`, ...) | Keep: it calls the fair picker without depending on EEVDF selection, and retaining it in both 6.12 kernels avoids a confound. See [DECISIONS.md](DECISIONS.md). |
| sched_ext series | Keep: separate class, inactive unless a BPF scheduler loads; adapt its fair hooks during conflicts. See [DECISIONS.md](DECISIONS.md). |

### Related comments and interfaces retained

A second pass over the actual diffs identified these additional commits
touching the affected helpers. They do not add another policy reversal.

| Commit(s) | Reason |
| --- | --- |
| `b9e6e286639`, `be8858dba9a2` | Comment spelling and formatting, including EEVDF math comments. Keep unrelated corrections; EEVDF-only comments disappear with their owning code. These explain the comment conflicts in reversals 0030 and 0036. |
| `dae4320b29f0` | Keep the `set_next_task_fair()` refactor and its shared bookkeeping. Delayed-dequeue checks are handled by the delayed-dequeue reversals, not by reverting this refactor. |
| `2c8d046d5d5` | `normal_policy()` is an equivalent wrapper for the normal-policy test. Preserve the 6.12 helper in restored wakeup preemption. |
| `b62933eee41` | Pass wake flags by pointer through generic task placement. Independent of the fair selection algorithm. |
| `e23edc86b09`, `82845683ca6` | Generic wakeup-hook and fair implementation renames. Restore CFS behavior under the 6.12 names. |
| `127f6bf1618`, `04746ed80bc` | Header reorganization and the move of scheduler syscalls into `syscalls.c`; retain the current interfaces and file locations. |
| `7a50f76674f` | Generic `yield_to()` lock/control-flow cleanup. Keep it while restoring the fair class's yield policy. |

### Merge resolutions retained

The combined diffs of the 36 path-selected merges contain changes in these
three merges. They reconcile interfaces retained by this series; none adds
an independent EEVDF algorithm change to reverse.

| Merge | Resolution retained |
| --- | --- |
| `d7b01aef9db` | Combine sched_ext class switching with the updated pick/put/set interfaces and fair deadline-server bookkeeping. |
| `0df340ceae2` | Preserve the `normal_policy()` wakeup guard when merging short-slice changes, plus sched_ext and deadline-server integration. The restored CFS wakeup path retains the normal-policy restriction. |
| `7b9f6c864a3` | Combine the `reweight_task` class hook with its `load_weight` argument; retain the interface while reversing EEVDF reweight math. |

Audit commands, using the five paths in the scope above:

```sh
git log --no-merges --format='%H %s' -p --unified=0 v6.6..v6.12 -- <paths>
git log --merges --format='%H %s' --cc -p --unified=0 v6.6..v6.12 -- <paths>
```

## Effect on the 6.6 reversals

All 17 reversals in `patches/cfs-6.6/series` must be redone against 6.12
context: renamed functions (`check_preempt_wakeup_fair`, `wakeup_preempt`),
the reworked `pick_next_task()`/`put_prev_task()` interface, unified
`update_curr()`, and the dl_server hooks in `pick_task_fair()`. Of the 17
6.6 patch files, only 0017 (documentation) passes `git apply --check` on v6.12.
