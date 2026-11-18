---
name: filtering-mbox-headers
description: "Filters out non-essential RFC 822 email headers (such as Received, DKIM-Signature, ARC-*, List-*, and X-*) from Unix mbox files, retaining only From, To, Subject, Date, Cc, and Message-ID alongside message bodies. Use when asked to filter, clean, or strip headers from an mbox file, or before reading, summarizing, or analyzing .mbox or mailing list archive files to avoid wasting context tokens on header bloat."
compatibility: "Requires python3 (standard library only)"
---

# Filtering Mbox Headers (`filtering-mbox-headers`)

Unix mbox files (especially mailing list archives from `lore.kernel.org`, `b4`,
`lei`, or mail clients) contain large blocks of routing, list, and cryptographic
headers (`Received`, `DKIM-Signature`, `ARC-*`, `X-Spam-*`, etc.) on every
message. Filtering out those headers before loading an mbox into context
drastically reduces token usage while preserving authorship, recipients,
timestamps, message IDs, and exact message bodies.

## Helper Script

Locate `scripts/filter_mbox_headers.py` inside this skill's base directory (the
directory containing this `SKILL.md` file, referred to below as `<skill_dir>`).

What the script preserves per message:
- The mbox `From ` envelope separator line
- RFC 822 headers (case-insensitive, including multi-line folded continuations):
  `From`, `To`, `Subject`, `Date`, `Cc`, and `Message-ID`
- The blank separator line and full message body byte-for-byte (operates on raw
  bytes so non-UTF-8 encodings or inline patches never fail to decode)

## Workflows

### 1. Pre-processing before reading/analyzing an mbox (Default)

When your task is to read, summarize, review, or extract information from an
`.mbox` file:

1. **Do not read the raw `.mbox` file directly into context first.**
2. Write a filtered copy to a temporary file (leaving the user's original
   `.mbox` untouched):
   ```bash
   TMP_MBOX=$(mktemp "${TMPDIR:-/tmp}/filtered-XXXXXX.mbox")
   python3 "<skill_dir>/scripts/filter_mbox_headers.py" /path/to/input.mbox "$TMP_MBOX"
   ```
3. Read and analyze `"$TMP_MBOX"` instead of the original file.
4. Remove `"$TMP_MBOX"` when finished if it is no longer needed.

### 2. Producing a filtered mbox file for the user

- **Write to a separate output file**:
  ```bash
  python3 "<skill_dir>/scripts/filter_mbox_headers.py" input.mbox output.mbox
  ```
- **Modify in-place** (only when the user explicitly asks to modify the original
  file):
  ```bash
  python3 "<skill_dir>/scripts/filter_mbox_headers.py" -i input.mbox
  ```
- **Stream via stdin/stdout**:
  ```bash
  python3 "<skill_dir>/scripts/filter_mbox_headers.py" < input.mbox > output.mbox
  ```

## Verification

After filtering an mbox file, verify integrity and token/byte savings before
proceeding:

```bash
# Confirm message count matches between original and filtered files
grep -c '^From ' input.mbox "$TMP_MBOX"

# Check byte size reduction
wc -c input.mbox "$TMP_MBOX"
```
