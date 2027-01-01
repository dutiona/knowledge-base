Reviewer: Codex (gpt-6.1-terra, high) via codex-headless-round.sh; its citations shortened to repository-relative paths

~~~~
Michaël, the plan needs revision before implementation. Confidence: high in the code and lifecycle findings; the stale-connection failure depends on the network failure mode.

- **[HIGH] The longer idle limit changes failure latency for commands and stdio.** [plan.md:38](client/plan.md:38), [embeddings.py:618](src/knowledge_base/embeddings.py:618). With no warming, a connection idle for 6–10 seconds remains eligible for reuse. If its network path has silently black-holed, a subsequent request can wait for the **120-second read timeout** rather than opening a new connection and reaching the list’s 250 ms connect timeout. Scope the longer expiry to the warmed HTTP provider, or otherwise address and test this regression.

- **[HIGH] The pool cannot keep every declared URL warm.** [plan.md:38](client/plan.md:38). The limit of 20 idle connections is shared by the client, not allocated per URL. With more than 20 declared endpoints, their HEADs evict one another’s idle connections; other concurrent connections can also displace them. The two-URL test cannot expose this, so the first acceptance criterion is unmet for a valid list.

- **[HIGH] `stop.set` does not stop or join an in-flight HEAD.** [plan.md:35](client/plan.md:35), [plan.md:39](client/plan.md:39). If shutdown begins while a HEAD is waiting for a response, setting the event only affects the next `wait`; the daemon can remain active after `main` returns and the store lock is released. The plan’s “stop ends the threads” test needs to exercise an in-flight request, and shutdown needs an explicit bounded join and an order relative to the job worker and lock.

- **[MEDIUM] The proposed interval is measured after each response, not between probes.** [plan.md:38](client/plan.md:38). A successful HEAD taking 2.1 seconds followed by `stop.wait(3)` places the next request over 5 seconds after the previous one began. The constant comparison in test 6 does not establish that the schedule meets llama-server’s idle limit under delay. Test delayed responses and schedule against elapsed time. The per-operation httpx timeout also does not by itself bound a response that keeps making progress.

- **[MEDIUM] The no-active-space startup test contradicts the existing gate.** [plan.md:37](client/plan.md:37), [db.py:1522](src/knowledge_base/db.py:1522). `open_declared_db` rejects a store without an active space before the proposed warming code runs. That test cannot become green under the stated change; preserving the existing startup refusal is consistent with the ticket.

- **[MEDIUM] The retry’s deadline and failover behavior are specified but not tested.** [plan.md:21](client/plan.md:21), [embeddings.py:660](src/knowledge_base/embeddings.py:660). For example, a 400 followed by a stalled retry must consume the *same* URL share, retain the turn until failure is recorded, and then permit failover; another queued call must see that record. Add a concurrent, deadline-bound case. Also update [test_embed_failover.py:303](tests/test_embed_failover.py:303): its finite sequence and expected request count assume one request per rejection.

- **[LOW] The malformed-vector test does not establish the proposed exception contract.** [plan.md:24](client/plan.md:24). An incomplete float32 buffer makes `struct.unpack` raise `struct.error`, which `_rank` does not classify as a URL failure. Translate it to `ValueError` and assert that the next URL actually supplies the result.

The shared client’s existing `bound_by_deadline` backend uses the calling thread’s ContextVar, so a HEAD thread does not itself inherit a search’s deadline. The plan should retain that client and the same declared-host floor check; replacing its transport would change those properties.

REVIEW COMPLETE
~~~~
