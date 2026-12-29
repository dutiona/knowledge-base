Reviewer: gpt-6.1-terra via codex-headless-round

~~~~
Michaël, the plan needs revision before implementation. Confidence: high.

- **[HIGH] Implementation sequence §2 — fitting rows can still be split.** The current `_fit` chooses a line ending only if it lies in the latter half of its candidate; otherwise it cuts at whitespace or inside the line ([embeddings.py:236](src/knowledge_base/embeddings.py:236)). A row shorter than the input limit can therefore be cut when it starts early in a piece. The continuation starts inside the row, so `table_header` returns nothing, and the row no longer appears in exactly one piece. The plan needs an explicit row-boundary cut when the row fits with its header, plus a test with an unevenly sized row.

- **[HIGH] Implementation sequence §1–2 — an overlong row does not reliably leave the table unchanged.** The ticket decides that a table with a row longer than a piece is cut as today. The proposed lookup decides independently at each piece’s starting offset: it can repeat the header for earlier or later rows of that same table even though another row is too long. Recalculating the share then changes subsequent cuts too ([embeddings.py:299](src/knowledge_base/embeddings.py:299)). Detect the exception for the whole table before changing its cuts; test a long row surrounded by enough ordinary rows to produce several pieces.

- **[MEDIUM] Where text is counted or compared: citations — the stated justification is incorrect.** Citation matching also checks the concatenation of adjacent passage borders ([links.py:110](src/knowledge_base/links.py:110)). Inserting a header at a boundary can interrupt a title spanning that boundary, losing a citation; conversely, the repeated header can form a new title with adjacent text or change the selected evidence passage. Assess this effect and test a title across a changed boundary.

- **[MEDIUM] Where text is counted or compared: extraction — a reader and its behavior change are missed.** Extraction sums stored passage lengths and switches from one model call to map-reduce above 8,000 characters ([extraction.py:1056](src/knowledge_base/extraction.py:1056), [extraction.py:1093](src/knowledge_base/extraction.py:1093)). Repeated headers can push an otherwise short paper across that threshold, changing its extraction path and reported character count. The table’s claim that extraction is affected only by short pieces being sent is incomplete; document and assess this consequence.

- **[MEDIUM] Implementation sequence §4 — images in repeated headers lack matching metadata.** The proposed metadata assignment considers only the piece’s own source range, while the stored text includes the repeated header. If the header contains an image reference, each continuation contains that reference but only the original piece lists the image. Existing image discovery uses references in the parent text ([ingest.py:621](src/knowledge_base/ingest.py:621)). Specify and test how repeated header references are represented so the stored text and image metadata agree.

REVIEW COMPLETE
~~~~
