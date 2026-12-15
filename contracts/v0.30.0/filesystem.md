# v0.30.0 additive filesystem contract (candidate)

## FS-03 — Exact edit preview

`preview_edit_text_file(workdir, path, expected_revision, edits)` is available in each base filesystem registration. It uses the same Workdir write-authority, relative path, source revision, UTF-8/BOM, exact-match count, and write-size validation as the edit channel. It reads the existing regular file through the owning platform's native source gate. It never creates a temporary file, modifies file contents, reserves a writer lease, submits an Agent task or runs a command.

The result contains the opaque expected revision, physical before/after byte counts (including an existing BOM), edit count, whether bytes differ, SHA-256 of the proposed bytes, and a bounded display-only unified diff. File bytes, including CRLF and BOM, are not implicitly normalized. A diff can be a prefix or empty with `diff_truncated=true`; the byte counts and digest still describe the entire proposed payload. Diff computation is refused above 256 KiB total original/proposed bytes, 2000 lines per side, or 1,000,000 line pairs. Output is capped at 32 KiB and 512 lines, tightened by effective Workdir read limits. Intermediate edits must fit the write byte ceiling before replacement allocation, even when a later edit would shrink them.

Preview success is not a write reservation, approval, metadata-publication proof, or guarantee of later success. Commit through the existing `edit_text_file`, which repeats the revision, policy, writer-lease, native metadata and publication checks. If the file changed, reread and rebuild the request. For Git state inspection, prefer the existing deterministic Repo Ops rather than using this tool to imitate Git.

The candidate includes native tests; CI and physical-host acceptance are separate gates. The historic contracts remain unchanged.
