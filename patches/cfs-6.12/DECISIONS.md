# EEVDF-dependent 6.12 features

How the CFS-6.12 series treats the 6.12 features that build on EEVDF or sit
next to it. Commit hashes refer to `COMMITS.md`.

| Feature | Decision | Reason |
| --- | --- | --- |
| `sched_runtime` custom slice for fair tasks (`857b158dc5e`, `aef6987d895`) | Remove | Under EEVDF the slice is the task's request and sets its virtual deadline. CFS has no per-task request: the timeslice comes from `sched_latency`, `nr_running` and weight. Reverting restores 6.5 behavior, where `sched_runtime` is ignored for fair tasks. |
| DELAY_DEQUEUE (11 fair-class commits) | Remove from fair; neutralize the generic hooks | Delayed dequeue keeps a sleeping task queued until its lag is used up. That relies on EEVDF eligibility and lag. CFS dequeues at sleep and gives sleeper credit at wake-up. The class-agnostic hooks in core, PSI, uclamp and external `p->on_rq` users stay, because they act only when `se.sched_delayed` is set and fair no longer sets it. Reverting them would touch core, PSI, KVM, RCU and the freezer without changing behavior. |
| PREEMPT_SHORT (`85e511df3ce`, `d4ac164bde7`) | Remove | It preempts when the waking task has a shorter slice and an earlier deadline. CFS wake-up preemption uses `wakeup_granularity` against the vruntime gap. |
| sched_ext hooks | Keep | A separate class that only runs when a BPF scheduler is loaded. Stock 6.12 has it, so both 6.12 kernels keep it. Hooks that touch fair code are adapted during conflict fixes, never removed. |
| Fair deadline server | Keep | It runs fair tasks through a DL entity when RT tasks starve them. It calls `pick_task_fair()` and does not depend on how fair picks. Stock 6.12 EEVDF has it, so keeping it avoids a difference between the two 6.12 kernels. It is new since 6.6, but Experiment 1 runs only `SCHED_OTHER` tasks, so it should not activate there. |
