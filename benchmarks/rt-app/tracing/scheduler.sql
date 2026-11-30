-- One CSV result set, with integer nanoseconds kept exact.
-- @PID@ and @TIDS@ are replaced only with validated positive integers.
-- Raw sched_process_exit is used because thread.end_ts waits for deferred free.
WITH workload_threads AS (
  SELECT t.utid, t.tid, t.name, t.upid, p.pid, t.start_ts, t.end_ts
  FROM thread t JOIN process p USING (upid)
  WHERE p.pid = @PID@ AND t.tid IN (@TIDS@)
)
SELECT 'bounds' AS record_type, NULL AS name, NULL AS idx, NULL AS severity,
       NULL AS value, NULL AS tid, NULL AS pid, NULL AS utid, NULL AS upid,
       start_ts AS ts, end_ts - start_ts AS dur, NULL AS cpu, NULL AS state,
       NULL AS start_ts, NULL AS end_ts
FROM trace_bounds
UNION ALL
SELECT 'stat', name, idx, severity, value, NULL, NULL, NULL, NULL,
       NULL, NULL, NULL, NULL, NULL, NULL
FROM stats
UNION ALL
SELECT 'thread', name, NULL, NULL, NULL, tid, pid, utid, upid,
       NULL, NULL, NULL, NULL, start_ts, end_ts
FROM workload_threads
UNION ALL
SELECT 'sched', NULL, NULL, NULL, NULL, t.tid, t.pid, t.utid, t.upid,
       s.ts, s.dur, s.cpu, s.end_state, NULL, NULL
FROM sched s JOIN workload_threads t USING (utid)
UNION ALL
SELECT 'runnable', NULL, NULL, NULL, NULL, t.tid, t.pid, t.utid, t.upid,
       s.ts, s.dur, s.cpu, s.state, NULL, NULL
FROM thread_state s JOIN workload_threads t USING (utid)
WHERE s.state IN ('R', 'R+')
UNION ALL
SELECT 'exit', NULL, NULL, NULL, NULL,
       CAST(EXTRACT_ARG(arg_set_id, 'pid') AS INT), NULL, NULL, NULL,
       ts, NULL, NULL, NULL, NULL, NULL
FROM ftrace_event
WHERE name = 'sched_process_exit'
  AND CAST(EXTRACT_ARG(arg_set_id, 'pid') AS INT) IN (@TIDS@);
