Reviewer: Codex (gpt-6.1-terra, high) via codex-headless-round.sh; its citations shortened to repository-relative paths

~~~~
Michaël, the revision settles four of the seven findings. The 60-second interval still needs evidence on the serving path, and the longer stale-connection window needs a recovery policy. Confidence: high in the lifecycle and timeout findings; the best retry policy depends on the failure observed.

Earlier findings:

1. **Commands and stdio:** settled in the plan; only the warmed client gets the longer expiry.
2. **Shared idle-connection limit:** addressed for idle connections, subject to the total pool limit noted below.
3. **Shutdown:** not settled. An event alone does not end an in-flight HEAD, and the server no longer signals it at all.
4. **Interval measured after the response:** not settled. The claimed 65-second maximum assumes the HEAD finishes within five seconds.
5. **No active space:** settled; the contradictory test was removed.
6. **Retry deadline and failover test:** settled in the plan.
7. **Malformed float32 length:** settled in the plan.

New or remaining problems:

- **[HIGH] A stale connection can fail a search while the embedder is available.** [plan2.md:50](client/plan2.md:50). If the old connection dies silently and the embedder recovers before the next HEAD, a search can encounter that connection for up to 60 seconds. With one URL, telling the caller to retry makes a recoverable failure visible; with multiple URLs, immediately failing over can mark the preferred URL down despite its being reachable. The plan needs a bounded fresh-connection retry for failures attributable to a stale connection, within the existing turn and deadline, before recording failure. A stalled request may consume the whole deadline, so the retry cannot guarantee recovery in every case.

- **[HIGH] The revised interval does not meet the attached ticket for direct llama-server connections.** [plan2.md:9](client/plan2.md:9), [plan2.md:12](client/plan2.md:12). A directly connected llama-server closes the idle connection after five seconds, so a HEAD every 60 seconds does not keep it warm. The revised constraint narrows the original acceptance criterion to the serving proxy; that change needs Michaël’s approval.

- **[HIGH] An idle-connection limit alone does not remove contention for the shared pool.** [plan2.md:39](client/plan2.md:39). If the client retains its 100-connection total limit and enough HEADs are in flight to fill it, a search or another URL’s HEAD waits for a pool slot. Test pool saturation and ensure silent probes cannot hold up another URL or the search path.

- **[MEDIUM] A HEAD can run longer than five seconds.** [plan2.md:39](client/plan2.md:39), [plan2.md:66](client/plan2.md:66). A server that drips response-header bytes within each read timeout can keep the request alive beyond five seconds even though HEAD has no body. The next probe may then miss the proxy’s idle limit, and the thread may outlive shutdown. Use an overall deadline and test a slow header.

- **[MEDIUM] Warming continues after the server returns.** [plan2.md:39](client/plan2.md:39). If `main()` returns after failed HTTP startup, or is called by a longer-lived process or test suite, the daemon threads continue probing and hold the provider client. Signal and join them on every exit path; they need not hold up the store lock once they have stopped.

- **[MEDIUM] The fallback interval is not yet demonstrated either.** [plan2.md:11](client/plan2.md:11). The evidence reaches 40 seconds; if 180 seconds fails, a 30-second wait following a slow HEAD can still exceed 40 seconds. Select the interval only after measuring the actual path and accounting for request duration, then verify the built provider there.

REVIEW COMPLETE
~~~~
