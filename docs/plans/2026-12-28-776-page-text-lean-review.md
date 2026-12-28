Reviewer: gpt-6.1-terra (medium) via codex-headless-round.sh

~~~~
[Codex Review] [HIGH] Michaël, item 5 checks stored repairs before storage, but that check is not protected by the document’s write lock. In `_insert_chunks`, the lock is acquired only after embedding. A concurrent ingest can therefore publish a repair after another call has checked the old passages; the second call can then publish parser text over it without refusal. The comparison must be repeated under the write lock against the current head.

[Codex Review] [HIGH] Item 5’s refusal happens after `_file_chunks` returns, but `_extract_pdf` has already replaced the extracted image directory and deleted its backup. If a previously repaired PDF now falls back to flat text, parsing removes the newly extracted images; the subsequent repair check refuses the ingest, yet the stored passages’ image references now point to missing files. Keep the earlier figures until the repair check succeeds, and restore them on refusal.

[Codex Review] [MEDIUM] Item 4 cannot identify every passage that *touches* a used page from the current chunk page lists. For an oversized section, `chunk_markdown` assigns `sec_pages`—the pages of the entire section—to every resulting chunk; `_bounded_chunks` then gives every split piece its parent’s pages. A passage containing only page 1 text can consequently be marked as repaired from page 3. Accurate attribution needs page ranges carried through both cuts; changing `chunking.py` is absent from the plan.

[Codex Review] [MEDIUM] Item 6 does not exclude page files when callers explicitly include `.json` in `ingest_directory`’s extensions: the existing suffix filter then ingests `<name>.pdf.pages.json` as a document. Catching `PageTextError` alone cannot make the stated page-file exclusion hold for that supported call.

REVIEW COMPLETE
~~~~
