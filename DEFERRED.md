# DEFERRED — out-of-scope findings (2026-08-10)

Found while working the A–D scope. **Not acted on**, per instruction. Recorded
here only so they are not lost.

## 1. The running gateway does not contain the fix it was supposed to have (HIGH)

The gateway process (PID 93250 at time of writing) started **Tue Aug 4
20:53:08**. The fix commit is dated **Fri Aug 7 15:01:08**. The process is
therefore running code ~3 days older than the fix, which is why the 11:05 and
12:20 failures still produced the pre-fix behaviour: `agent/anthropic_adapter.py`
was patched on disk but never loaded into the live process.

This is the direct cause of the incident recurring after it was "fixed", and it
is exactly what item D (startup SHA logging) makes visible going forward.
Restarting the gateway resolves it. Noted here because the underlying issue —
*a long-lived gateway silently serving stale code with no operator signal* — is
broader than item D and deserves its own treatment (e.g. a periodic
deployed-SHA-vs-HEAD drift warning, not just a one-shot startup line).

## 2. Branch divergence: HEAD is not an ancestor of `main` (MEDIUM)

- `main` = `ebff34b8277d260dbff5c536ec9c107563320b33`
- working branch `fix/provider-error-classification` HEAD = `2deec3320013de8c9271f677680636f8bbc712ea`

Both commits carry the **same subject and the same author date**
("Fix empty text block injection and 4xx error classification", Fri Aug 7
15:01:08 2026 -0500) but have **different patch-ids**. They are sibling
reimplementations of the same change, not the same commit — the tree diff
between them touches exactly one file:
`tests/test_provider_error_classification_and_payload_validation.py`
(+23/-12).

So `ebff34b827` is **NOT** in the current HEAD's history (`git merge-base
--is-ancestor` returns false), and HEAD is **not** an ancestor of `main`. The
two lines need reconciling before either is merged, or the test-file delta will
resurface as a conflict. Not touched here (out of scope: no branch surgery).

## 3. `gateway.error.log` is 152 MB (LOW, but growing)

`~/.hermes/logs/gateway.error.log` was 159,845,776 bytes and still being
written. Its siblings (`errors.log`, `gateway.log`) rotate at ~2 MB and ~5 MB
respectively; this one appears to have no rotation policy. Not disk-usage
investigation — noticed only because it sat next to the log files read for
Phase 1 step 3. Worth a rotation config.

## 4. Stale docstring reference (TRIVIAL — fixed incidentally)

`_gateway_provider_error_reply`'s docstring referenced a function named
`_redact_gateway_error`, which **does not exist anywhere in the tree**. The
real function is `_redact_gateway_user_facing_secrets`. Corrected while
rewriting that docstring for item A, since leaving it would have propagated a
false reference into the new code.
