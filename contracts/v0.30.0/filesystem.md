# v0.30.0 additive filesystem contract (candidate)

## FS-03 — Exact edit preview

`preview_edit_text_file(workdir, path, expected_revision, edits)` is available in each base filesystem registration. It uses the same Workdir write-authority, relative path, source revision, UTF-8/BOM, exact-match count, and write-size validation as the edit channel. It reads the existing regular file through the owning platform's native source gate. It never creates a temporary file, modifies file contents, reserves a writer lease, submits an Agent task or runs a command.

The result contains the opaque expected revision, physical before/after byte counts (including an existing BOM), edit count, whether bytes differ, SHA-256 of the proposed bytes, and a bounded display-only unified diff. File bytes, including CRLF and BOM, are not implicitly normalized. A diff can be a prefix or empty with `diff_truncated=true`; the byte counts and digest still describe the entire proposed payload. Diff computation is refused above 256 KiB total original/proposed bytes, 2000 lines per side, or 1,000,000 line pairs. Output is capped at 32 KiB and 512 lines, tightened by effective Workdir read limits. Intermediate edits must fit the write byte ceiling before replacement allocation, even when a later edit would shrink them.

Preview success is not a write reservation, approval, metadata-publication proof, or guarantee of later success. Commit through the existing `edit_text_file`, which repeats the revision, policy, writer-lease, native metadata and publication checks. If the file changed, reread and rebuild the request. For Git state inspection, prefer the existing deterministic Repo Ops rather than using this tool to imitate Git.

The candidate includes native tests; CI and physical-host acceptance are separate gates. The historic contracts remain unchanged.

## FS-02 — Native image content

`read_image(workdir, path)` is registered if any Workdir enables binary transfer and checks the selected Workdir's binary permission on every request. It reuses the native bounded binary-read pipeline and returns one standard MCP ImageContent block with the same size, MIME, SHA-256 and revision metadata model as binary download. The bytes are unchanged. Existing download still returns its original EmbeddedResource, including for unsupported image formats.

The first candidate deliberately accepts only non-interlaced, 8-bit grayscale (with or without alpha), RGB and RGBA PNGs. It requires the PNG MIME inferred by the existing file read and validates the signature, chunk lengths/order/CRC, allowed fixed-size uncompressed metadata, zlib stream length and row filter bytes. Palette/interlaced PNG, JPEG, SVG, APNG, compressed metadata and unknown chunks are not supported by this narrow path; use binary download. No URL input, resizing, re-encoding, or new decoder dependency.

Limits are the lower of 8 MiB and the effective Workdir binary byte limit, at most 8192 pixels in either dimension, 8,388,608 pixels total, 32 MiB of inflated scanline data and 4096 chunks. The validator does not reconstruct pixels or claim to verify arbitrary image profiles. Unsupported/mismatched formats return `UNSUPPORTED_IMAGE_FORMAT`, malformed supported PNG streams `INVALID_IMAGE`, image-specific resource excess `IMAGE_LIMIT_EXCEEDED`; existing binary authorization and raw-size errors remain unchanged. Do not log bytes or base64.

Actual multimodal Host rendering is not established by native MCP content tests; retain this as a separate acceptance gate.

## Explicitly excluded from v0.30.0

No move or rename operation is defined or registered. FS-01 is deferred because the reviewed POSIX rename primitives cannot atomically bind source-object identity to the source name at publication time, while a Windows-only handle-bound implementation would not establish the same three-platform contract. The existing no-move invariant remains unchanged. There is no copy/delete fallback.
