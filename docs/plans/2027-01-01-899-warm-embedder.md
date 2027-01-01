# The embedder's connection kept warm, and its vector in base64 (#899)

## Outcome
While `knowledge-base --http` runs, each declared embedder URL has a connection open, so a search does not pay for a new one, and the vector comes in base64, a quarter of the size. Between machines 104 ms apart that is 126 ms for a question's embedding instead of 479. The vectors, the failover and the errors stay as they are.

## Constraints
- "A `HEAD` at an interval, off the searches' path, from the start of the server."
- "It carries no key, changes no URL's failover record, and a silent URL holds up no other."
- "The interval holds on the path that serves, shown with a real run, and KB's own idle limit is above it. Against a llama-server reached directly nothing is worse than before."
- "An answer in either form is taken." "A server that refuses the field is asked again without it, and is not asked with it again."
- The service reaches its embedder through a proxy that ends TLS. Measured there: a connection silent for 2, 8, 20, 40, 90, 180 and 300 s is still the same one; its next request takes 0.10 to 0.16 s, a first one 0.33 to 0.36 s. So one `HEAD` every 60 s, 1,440 a day, and a limit of 150 s on KB's side, both well under what the path keeps.
- llama-server b12048 reached directly closes a connection silent for 5.0 s, after 100 requests, and at once after an answer 401 or 404. A search then opens a new one, as before this change. Keeping that one open would take a `HEAD` every 3 s, 29,000 a day, for a set-up where a new connection is cheap. No setting for it.
- The `HEAD` goes to `/health`, which llama-server answers 200 without the key; the base URL gives 404 and `/v1/embeddings` 401. A server without `/health` answers 404, which proves the connection too where it is kept.
- The commands and the stdio server do not warm: they run once, or beside a local embedder.
- `ollama` and `onnx` are untouched: the one has a client per call, the other no connection.
- A declared URL carries no userinfo, query or fragment (`settings._parse_url`), so the `HEAD` has no secret to drop.

## Implementation sequence
- [ ] **The vector in base64.** Files: `src/knowledge_base/embeddings.py`, `tests/test_embeddings.py`, and the tests that compare a request's whole body (`tests/test_embeddings.py`, `tests/test_embed_identity.py`).
  - Tests first, over `http_requests`:
    1. a server that answers base64 gives the same vectors, `==`, as one that answers the same float32 numbers as JSON; the request holds `"encoding_format": "base64"`. Red today.
    2. a server that answers 400 (and 422) while the field is there: the call succeeds, two requests; a second call sends one, without the field. Red today.
    3. an input refused in both forms raises the second answer's error and is not taken for a refusal of the field: the next call asks for base64 again. `test_a_trial_answered_with_an_input_rejection_leaves_the_url_up` counts one request a rejection today: it gets two.
    4. with two URLs, one that refuses the field does not change what the other is asked.
    5. a string that is no base64, or not a whole number of float32, is that URL's failure, and the next URL gives the vector. `struct.error` is no `ValueError`, so the length is checked first and raises one.
    6. with one URL, a kept connection that breaks without an answer (reset or closed as the request is sent): the same request goes once more on a new connection and the call succeeds; broken twice, the error is raised; a timeout is not sent again; with several URLs the next one is asked, as today. Over a real loopback server. Red today.
    7. under a search's deadline, a 400 and then a second request that stalls: one URL's share for both, the turn held until the failure is recorded, then the next URL answers; a call that waited for the turn finds the URL down.
  - Change: in `_call_api`, `body["encoding_format"] = "base64"` unless URL *i* is in `self._as_numbers: set[int]`. On 400 or 422 to a request with the field, the same request goes once more without it; a success puts *i* in the set. `_numbers(embedding)` gives the list as it is, or `struct.unpack("<nf", base64.b64decode(s, validate=True))`; any other type is refused as today. The two requests are one attempt in one turn: nothing is recorded between them. With one URL, `httpx.ReadError`, `WriteError` or `RemoteProtocolError` sends the request once more; an embedding stores nothing, so twice does no harm.
  - Cost, accepted: an input that the server refuses for itself is sent twice.
  - Command: `uv run pytest tests/test_embeddings.py tests/test_embed_failover.py tests/test_embed_identity.py tests/test_embed_limits.py -q`
  - Commit: `perf(embeddings): ask for the vector in base64`
- [ ] **The connection kept warm.** Files: `src/knowledge_base/embeddings.py`, `src/knowledge_base/server.py`, `tests/test_embed_warm.py` (new), `tests/test_server.py`.
  - Tests first, over a real loopback server of the test's own that counts connections and closes one silent for longer than its limit, or after any answer but 200, as llama-server does. Times are shrunk: limit 0.5 s, interval 0.1 s.
    1. two embeddings with a silence of three limits between them use one connection, which the warm-up had opened before the first. The control without the warm-up uses two.
    2. a connection that the server closes is open again before the next embedding.
    3. the `HEAD` has no `Authorization`, with a key declared.
    4. of two URLs, one that never answers does not keep the other cold, and neither record (`_health`, `_search_health`) changes, whatever the `HEAD` meets.
    5. a provider that is not warmed keeps httpx's 5 s, as today: the commands and stdio meet no dead connection that they would not meet now.
    6. `main(["--http", …])` warms the provider that a search of the active space gets (`get_provider` returns the same object); a store whose embedder is `ollama` starts all the same; stdio starts no thread.
  - Change: `WARM_INTERVAL = 60.0`, and a `HEAD` gets 5 s. `OpenAICompatProvider.keep_warm(interval: float = WARM_INTERVAL) -> threading.Event`, called once, before the provider serves: it builds the provider's client anew, by the one function that `__init__` uses, with `keepalive_expiry` of two and a half intervals (150 s: two `HEAD`s in a row may fail before a good connection is dropped) and no count limit on idle connections, which the client's URLs share. Then one daemon thread a URL: the floor's check (`validate_base_url`, as before every request), `self._http.head(f"{url}/health")` inside `egress_deadline(5)`, which bounds the whole of it, a header that comes in drops too, any failure dropped in silence, then a wait of `interval`. The event it returns ends the threads at their next wait; the server sets it on its way out and waits for none, since they touch neither the store nor its lock and are daemons. The 5 s cover the connection too, so a TLS handshake longer than the list's 250 ms ends, and the searches then find it open.
  - `server.main`, with `--http` only: after `open_declared_db`, which has refused a store without an active space, the active space's `declared_provider_config`, its provider, `keep_warm`.
  - Command: `uv run pytest tests/test_embed_warm.py tests/test_server.py -q`
  - Commit: `perf(embeddings): keep a connection open to each embedder URL`
- [ ] **The documents.** Files: `docs/usage/ingesting-documents.md` ("Several embedder URLs": "nothing probes on its own" gains the `HEAD`; a section "The connection to the embedder"), `docs/design/adr/0018-provider-abstraction.md` (one sentence at its failover amendment). No executable behaviour.
  - Command: `uv run --group docs sphinx-build -W -E -q -b html docs docs/_build`
  - Commit: `docs(embeddings): how the connection is kept`

## What it does not promise
A search still opens a connection of its own when it comes in the round trip of a `HEAD` (105 ms of every 60 s), in the first second after the start, or after the other side closed the connection, until the next `HEAD`.

A connection that died without a word, the embedder's machine cut off or restarted hard, can be met by a search for up to one interval; today that window is 5 s. When the machine is back it answers with a reset, and the search asks once more on a new connection. When nothing answers at all, the search fails at its deadline, as it does when the embedder is away, and the next `HEAD` drops the connection.

## Documentation
The third item.

## Testing
Unit tests over `http_requests` for the form, a real loopback server for the connections. By hand, outside the suite: the built provider on the path that serves, in the release's rehearsal, for some minutes of silence, the connections counted; the same against a llama-server of our own, where each search after 5 s opens a new one and none fails; and the vectors of the 172 judged questions in both forms, compared bit for bit.

## Verification
AGENTS.md's list at the final head. The image step does not apply: no image input changes.

## Resolution
Codex (gpt-6.1-terra, high), one review, `2027-01-01-899-warm-embedder-lean-review.md`. Between the review and this page the interval changed from 3 to 60 s, on a measure of the path that serves.
1. **High, the longer idle limit changes the commands and stdio.** Accepted: only a warmed provider has it; test 5.
2. **High, 20 idle connections are shared by all URLs.** Accepted: no count limit on a warmed client; the time limit still ends each.
3. **High, the stop does not end a `HEAD` in flight.** Accepted in part: the server sets the event on its way out and waits for no thread. A `HEAD` lasts 5 s at most, touches neither the store nor the lock, and its daemon thread ends with the process.
4. **Medium, the interval counts from the end of a `HEAD`.** Accepted: at most 65 s between two, against a limit of 150 s and a path that keeps 300. A `HEAD` has no body that could go on.
5. **Medium, a store without an active space does not start.** Accepted: the case is out of the test.
6. **Medium, the second request's deadline and failover are not tested.** Accepted: test 6, and the named test's count.
7. **Low, `struct.error` is no `ValueError`.** Accepted: the length is checked first, and the test asks that the next URL answers.

The same reviewer read the revision (`2027-01-01-899-warm-embedder-lean-review-2.md`):
1. **High, a dead connection fails a search although the embedder is there.** Accepted: one URL sends a request once more when its connection breaks without an answer. A timeout is not repeated: the deadline is spent by then.
2. **High, a `HEAD` every 60 s does not keep a llama-server reached directly.** Decided by the lane's coordinator on 2027-01-01, after the measure of the path that serves; the ticket's criterion says so now.
3. **High, a hundred `HEAD`s at once fill the client's pool.** Not taken: it needs a hundred declared URLs.
4. **Medium, a `HEAD` can last longer than 5 s.** Accepted: `egress_deadline` bounds the whole of it.
5. **Medium, the threads go on after `main` returns.** Accepted: the event is set on every way out.
6. **Medium, the interval is not shown yet.** Accepted: the path was then measured up to 300 s of silence and kept the connection each time, by a rule written before that result. It is shown again with the built provider in the rehearsal.
