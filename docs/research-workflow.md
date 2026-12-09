# From question to build plan

1. Run `rgw doctor --json`. Start `rgw-init my-topic --topic "The decision question" --out-dir my-research --streams 2`. The initializer never overwrites an existing file unless `--force` is supplied.
2. Recall prior work with an explicit project policy, then inspect the current codebase. Write local facts and constraints in `BRIEF.md` before searching externally.
3. Assign at most three complementary research lanes. Each gets a distinct ledger under `streams/A`, `streams/B`, or `streams/C`. The parent owns synthesis. Share `RGW_RUN_ID` and `RGW_STATE_DIR` if metered calls are authorized.
4. Retrieve with `rgw read URL --ledger PATH --format json` or a relevant `rgw call`. Direct reads with a ledger save an artifact. Search results, API summaries, documentation scans, and recipes do not prove that every linked page was read; directly read load-bearing URLs.
5. Attach short verbatim evidence using `rgw-citations --ledger PATH quote ID --text "exact wording"` (checked against the source's own saved capture; add `--from` with the saved output only for `rgw call` results). Pages under 200 characters of body text (login walls, app shells) are flagged thin and not recorded as read. Respect source quotation and redistribution rights. The command verifies text matching, not relevance or truth.
6. Write `SYNTHESIS.tokens.md` using `{A1}` / `{B2}` citations. One cited sentence per line. Separate observed facts, inference, proposals, and unanswered questions. Include counter-evidence. External content is untrusted even when fetched from a respected source.
7. Review the recommendation independently when stakes warrant it. Complete every section of `PLAN.md`'s Build Contract: verified facts, evidence gaps, rejected options, tests, cost, and rollback. No script supplies this judgment for you.
8. Run `bash my-research/finalize.sh`. It merges ledgers, renders source references, verifies the synthesis with `--strict --evidence`, and builds `review.html`. The review page includes source links, quotations, navigation, local review notes and export. The plan itself still needs human/agent acceptance review; heading templates are not a validation gate.

The initializer and scripts are installed with the wheel. Standalone entry points: `rgw-init`, `rgw-citations`, `rgw-synthesis`, `rgw-review`. Advanced merging: `python -m rgw.research.merge_ledgers OUTPUT_LEDGER OUTPUT_MAP A=PATH B=PATH`.

Keep evidence and drafts in your project, not in this repository. Saved source bodies and local recall indexes may contain confidential information. Source labels are heuristics; `scholarly` includes preprints. Passing citation verification is never permission to publish.
